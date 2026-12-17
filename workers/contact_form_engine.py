#!/usr/bin/env python3
"""
ContactFormEngine — plain Python class that owns all contact-form submission logic.

No QThread, no signals.  Stateless after construction (all attributes are
read-only) so a single instance can be called concurrently from multiple
daemon threads without locks.

Used by:
  - ContactFormSender (QThread batch worker) — wraps it for the main send loop
  - EmailWorker (QThread email sender) — calls it directly from per-company
    daemon threads, replacing the ContactFormSender.__new__ hack
"""

import json
import logging
import re
from typing import Callable, Dict, Optional, Tuple
from urllib.parse import urljoin

import requests
import urllib3
from shared.delivery_outcome import DeliveryUnknownError, may_have_arrived
from shared.org_key import same_site
from shared.person_name import gendered_salutation, is_usable_person_name
from workers.paragraph_check import refusal
from workers.template_engine import TemplateEngine
from workers.worker_base import WorkerBase

urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)

logger = logging.getLogger(__name__)

# Hidden field name patterns that contain time-sensitive tokens (nonce / CSRF).
_NONCE_PATTERNS = re.compile(
    r'(nonce|_wpnonce|csrf|token|authenticity_token|__RequestVerificationToken'
    r'|_wpcf7_unit_tag|et_pb_contactform_submit)',
    re.IGNORECASE,
)

MESSAGE_PRIORITIES = ['max']

#: Message of a submission that Stop ended before the click: nothing to record.
STOPPED = "Stopped before the form was submitted"
#: Message of a stored contact page on another site: it was not opened.
OFF_SITE = "Contact page is not on the firm's own website, form not submitted"


class ContactFormEngine:
    """Submission logic for a single contact-form send.

    All instance attributes are set in __init__ and never mutated afterwards,
    so concurrent calls from multiple threads are safe.

    Attributes:
        sender:         Sender identity (name, email, phone, company).
        form_subject:   Subject line for the contact form.
        timeout:        HTTP / browser navigation timeout in seconds.
        campaign_dates: Dict with letter_1_date and letter_2_date.
        db:             DB manager (PostgreSQL).
        profile_name:   Profile UUID for per-profile DB routing.
    """

    def __init__(
        self,
        sender: Dict,
        form_subject: str,
        timeout: int,
        terminlink: str,
        campaign_dates: Dict,
        db,
        profile_name: Optional[str],
    ) -> None:
        self.sender = sender
        self.form_subject = form_subject
        self.timeout = timeout
        self._terminlink = terminlink
        self.campaign_dates = campaign_dates
        self.db = db
        self.profile_name = profile_name

    # =========================================================================
    # PUBLIC API
    # =========================================================================

    def prepare_template_variables(self, company: dict) -> None:
        """Populate anrede_short, dates, and terminlink on *company* in-place.

        A stored AI paragraph the content check refuses is dropped, as if
        none had been stored (:meth:`_drop_refused_paragraph`).
        """
        self._drop_refused_paragraph(company)
        if not company.get('anrede_short'):
            ceo_gender    = company.get('ceo_gender') or company.get('anrede') or ''
            ceo_last_name = (
                company.get('ceo_last_name')
                or company.get('nachname')
                or (company.get('ceo_name', '').split()[-1] if company.get('ceo_name') else '')
            )
            # Judged on the full name, like every other salutation builder.
            if not is_usable_person_name(company.get('ceo_name') or ceo_last_name):
                ceo_last_name = ''
            # Neutral when the gender is unknown rather than "Herr" — the same
            # rule every other salutation builder follows (shared/person_name).
            if gendered_salutation(ceo_gender) and ceo_last_name:
                company['anrede_short'] = f"{ceo_gender.strip()} {ceo_last_name}"
            else:
                firma = company.get('name') or company.get('firma') or ''
                company['anrede_short'] = f"Team {firma}" if firma else "Damen und Herren"

        if not company.get('datum_schreiben_1'):
            date1 = self.campaign_dates.get('letter_1_date')
            if date1:
                company['datum_schreiben_1'] = date1

        if not company.get('datum_schreiben_2'):
            date2 = self.campaign_dates.get('letter_2_date')
            if date2:
                company['datum_schreiben_2'] = date2

        if not company.get('terminlink'):
            company['terminlink'] = self._terminlink

    @staticmethod
    def _drop_refused_paragraph(company: dict) -> None:
        """Empty ``ki_url_text`` when the content check refuses it; log the reason only.

        The form campaign takes the paragraph stored with the firm's mail,
        which may have been written before the check existed.
        """
        paragraph = company.get('ki_url_text')
        if not paragraph:
            return
        refused = refusal(str(paragraph), [company.get('website') or ''])
        if refused is not None:
            name = company.get('name') or company.get('firma') or '?'
            logger.warning(f"⚠️ {name} (ID: {company.get('company_id')}): stored AI text "
                           f"refused ({refused.value}), form sent without it")
            company['ki_url_text'] = ''

    def submit_form(
        self, company: dict, is_stopped: Callable[[], bool]
    ) -> Tuple[bool, str]:
        """Submit the contact form via Playwright (falls back to requests on error).

        Args:
            company: The firm, with its form data and the message templates.
            is_stopped: Asked before the page is opened and right before the click.

        Returns:
            (success, message) tuple — success=True even for inconclusive
            outcomes so that we avoid double-submission via the requests path.
            A failure whose message satisfies ``may_have_arrived()`` must not
            be submitted again either. The message is ``STOPPED`` when Stop
            came before the click, ``OFF_SITE`` for a stored contact page
            that is not on the firm's own site (:meth:`_on_own_site`).
        """
        if is_stopped():
            return False, STOPPED
        if not self._on_own_site(company):
            return False, OFF_SITE
        return self._submit_form_playwright(company, is_stopped)

    @staticmethod
    def _on_own_site(company: dict) -> bool:
        """True when the contact page to be opened is on the firm's own site.

        The page was picked by the AI from the firm's homepage, and a row
        stored before that answer was checked may name a stranger's form.
        The firm's ``website`` and, when known, its ``final_url`` after
        redirects count as its own.
        """
        page = company.get('contact_page_url')
        if not page or same_site(page, company.get('website'), company.get('final_url')):
            return True
        name = company.get('name') or company.get('firma') or '?'
        logger.warning(f"⚠️ {name} (ID: {company.get('company_id')}): {OFF_SITE}")
        return False

    def mark_sent(self, company: dict) -> None:
        """Persist a successful form submission to the DB.

        Stats tracking (counters) is the caller's responsibility.
        """
        self._record_delivery(company, 'sent')

    def mark_failed(self, company: dict, error: str) -> None:
        """Persist a failed form submission to the DB.

        Stats tracking (counters) is the caller's responsibility.
        """
        if may_have_arrived(error):
            self._record_delivery(company, 'failed', error)
        else:
            self._write_result(company, 'failed', error)

    def _record_delivery(self, company: dict, status: str, error: Optional[str] = None) -> None:
        """Record a form that arrived, or may have: without its row it is offered again."""
        WorkerBase.record_delivery(
            self.db, lambda: self._write_result(company, status, error), journal_entry={
                'channel': 'form',
                'company_id': company['company_id'],
                'profile_name': self.profile_name,
                'outcome': error or status,
            })

    def _write_result(self, company: dict, status: str, error: Optional[str]) -> None:
        self.db.forms.mark_form_result_atomic(
            company['company_id'], status, error_message=error, profile_name=self.profile_name,
        )

    # =========================================================================
    # FORM SUBMISSION — Playwright (primary)
    # =========================================================================

    def _submit_form_playwright(
        self, company: dict, is_stopped: Callable[[], bool]
    ) -> Tuple[bool, str]:
        """Fill and submit the contact form using a real browser.

        Uses form_fields from the DB to locate inputs by their ``name`` attribute,
        fills visible fields, ticks checkboxes, then clicks the submit button.
        Waits for navigation or network idle after submit.
        """
        try:
            from playwright.sync_api import sync_playwright, TimeoutError as PWTimeout
        except ImportError:
            return False, (
                "Playwright not installed. Run: pip install playwright"
            )

        from shared.playwright_setup import german_stealth, is_chromium_installed
        if not is_chromium_installed():
            return False, (
                "Chromium browser not found. "
                "Go to Settings → Browser Setup and click 'Install Chromium'."
            )

        engine      = TemplateEngine()
        form_fields = company.get('form_fields') or {}
        if not form_fields:
            return False, "No form_fields data"

        contact_page = company.get('contact_page_url') or company.get('website', '')
        if not contact_page:
            return False, "No contact page URL"
        if not contact_page.startswith('http'):
            contact_page = 'https://' + contact_page

        # Render message — use first available version
        rendered     = ''
        used_version = ''
        for version in MESSAGE_PRIORITIES:
            tmpl = company.get(f'contact_{version}', '')
            if not tmpl:
                continue
            try:
                rendered = engine.render(tmpl, company)
            except Exception as e:
                logger.warning(f"Template render failed ({version}): {e}")
                rendered = tmpl
            if rendered:
                used_version = version
                break

        if not rendered:
            return False, "No rendered message"

        full_name  = self.sender.get('name') or ''
        name_parts = full_name.split()
        first_name = name_parts[0] if name_parts else full_name
        last_name  = name_parts[-1] if len(name_parts) > 1 else ''

        # If no separate last-name field exists, name_first carries the full name
        _purposes         = {fi.get('purpose') for fi in form_fields.values()}
        _name_first_value = first_name if 'name_last' in _purposes else full_name

        purpose_values = {
            'name_full':  full_name,
            'name':       full_name,
            'name_first': _name_first_value,
            'name_last':  last_name,
            'email':      self.sender.get('email', ''),
            'phone':      self.sender.get('phone', ''),
            'company':    self.sender.get('company', ''),
            'subject':    self.form_subject,
            'message':    rendered,
        }

        logger.info(
            f"🎭 Playwright submitting {company.get('name') or company.get('firma', '?')} "
            f"→ {contact_page}"
        )

        clicked = False
        try:
            with sync_playwright() as p:
                browser = p.chromium.launch(
                    headless=False,
                    args=[
                        '--disable-blink-features=AutomationControlled',
                        '--no-sandbox',
                        '--disable-dev-shm-usage',
                        '--window-size=1280,900',
                        '--window-position=-32000,-32000',  # off-screen, invisible to user
                    ],
                )
                context = browser.new_context(
                    locale='de-DE',
                    viewport={'width': 1280, 'height': 900},
                    user_agent=(
                        'Mozilla/5.0 (Windows NT 10.0; Win64; x64) '
                        'AppleWebKit/537.36 (KHTML, like Gecko) '
                        'Chrome/131.0.0.0 Safari/537.36'
                    ),
                )
                # The same stealth as the form analyser, so both see the same page.
                stealth = german_stealth()
                if stealth is not None:
                    stealth.apply_stealth_sync(context)
                page = context.new_page()

                try:
                    page.goto(contact_page, timeout=self.timeout * 1000, wait_until='networkidle')
                except PWTimeout:
                    page.goto(contact_page, timeout=self.timeout * 1000, wait_until='domcontentloaded')

                try:
                    page.wait_for_selector('form', timeout=5000)
                except PWTimeout:
                    browser.close()
                    return False, "No <form> found on page after load"

                # Dismiss cookie consent banners — they can overlap the submit button
                _cookie_sel = (
                    'button[id*="accept"], button[id*="cookie"], button[id*="consent"], '
                    'button[class*="accept"], button[class*="cookie-accept"], '
                    'button[class*="cmplz"], a[id*="accept"], '
                    '.cookie-notice-container button, #cookie-law-info-bar button, '
                    '.cc-btn.cc-allow, .cc-accept, #wt-cli-accept-all-btn, '
                    '[data-cookiefirst-action="accept"], .cli-plugin-main-button'
                )
                try:
                    btn = page.locator(_cookie_sel).first
                    btn.click(timeout=2000)
                    page.wait_for_load_state('networkidle', timeout=3000)
                    logger.info("   Dismissed cookie consent banner")
                except PWTimeout:
                    pass

                body_before = page.evaluate(
                    "() => document.body.innerText.toLowerCase().trim()"
                )

                filled  = []
                skipped = []

                for field_name, field_info in form_fields.items():
                    field_type = field_info.get('type', '')
                    purpose    = field_info.get('purpose', 'other')

                    # Hidden and honeypot — browser handles hidden, honeypot stays empty
                    if field_type == 'hidden' or purpose == 'honeypot':
                        continue

                    xpath_selector = (
                        f'xpath=//input[@name="{field_name}"]'
                        f'|//textarea[@name="{field_name}"]'
                        f'|//select[@name="{field_name}"]'
                    )

                    if field_type == 'checkbox' or purpose == 'gdpr':
                        try:
                            _ticked = self._tick_checkbox(page, field_name, field_info)
                            if _ticked:
                                filled.append(f"{field_name}(checkbox)")
                            else:
                                skipped.append(field_name)
                        except Exception as e:
                            logger.warning(f"   checkbox '{field_name}' failed: {e}")
                            skipped.append(field_name)
                        continue

                    value = purpose_values.get(purpose)
                    if value is None:
                        skipped.append(f"{field_name}(purpose={purpose})")
                        continue

                    try:
                        el  = page.locator(xpath_selector).first
                        tag = el.evaluate('el => el.tagName.toLowerCase()', timeout=5000)
                        if tag == 'select':
                            el.select_option(label=value, timeout=3000)
                        else:
                            el.fill(value, timeout=3000)
                        filled.append(field_name)
                    except Exception as e:
                        logger.warning(f"   fill '{field_name}' failed: {e}")
                        skipped.append(field_name)

                logger.info(f"   Filled {len(filled)} fields: {filled}")
                if skipped:
                    logger.info(f"   Skipped: {skipped}")

                submit_sel = (
                    'button[type="submit"], input[type="submit"], '
                    'button:has-text("Senden"), button:has-text("Send"), '
                    'button:has-text("Absenden"), button:has-text("Nachricht senden")'
                )
                if is_stopped():
                    browser.close()
                    return False, STOPPED
                clicked = True
                try:
                    with page.expect_navigation(timeout=10000, wait_until='networkidle'):
                        page.locator(submit_sel).first.click(timeout=5000)
                except PWTimeout:
                    # AJAX form — no full navigation; wait for network idle
                    try:
                        page.wait_for_load_state('networkidle', timeout=8000)
                    except PWTimeout:
                        pass

                _thank_words = [
                    # DE
                    'danke', 'vielen dank', 'erfolgreich', 'gesendet',
                    'eingegangen', 'erhalten', 'ihre nachricht',
                    # EN
                    'thank you', 'your message', 'successfully', 'received',
                    'we will', "we'll", 'get back',
                    # FR
                    'merci', 'envoyé', 'reçu', 'nous vous',
                    # NL
                    'bedankt', 'ontvangen', 'verstuurd',
                    # PL
                    'dziękujemy', 'wysłano', 'otrzymaliśmy',
                    # ES / IT / PT
                    'gracias', 'grazie', 'obrigado', 'enviado', 'recibido',
                ]
                try:
                    page.wait_for_function(
                        """([words, before]) => {
                            const dm = document.querySelector('.et-pb-contact-message');
                            if (dm && (dm.innerText || '').trim().length > 5) return true;
                            const de = document.querySelector('.et_pb_contact_error_text');
                            if (de && de.offsetParent !== null) return true;
                            const cf = document.querySelector('.wpcf7-response-output');
                            if (cf && cf.offsetParent !== null && (cf.innerText || '').trim().length > 2) return true;
                            const body = document.body.innerText.toLowerCase().trim();
                            if (body !== before && words.some(w => body.includes(w))) return true;
                            return false;
                        }""",
                        arg=[_thank_words, body_before],
                        timeout=7000,
                    )
                except PWTimeout:
                    pass

                url_after  = page.url
                body_after = page.evaluate(
                    "() => document.body.innerText.toLowerCase().trim()"
                )

                success_result = page.evaluate("""() => {
                    const dm = document.querySelector('.et-pb-contact-message');
                    if (dm && (dm.innerText || '').trim().length > 5)
                        return {ok: true,  reason: 'divi_msg',   text: dm.innerText.trim().substring(0,120)};
                    const de = document.querySelector('.et_pb_contact_error_text');
                    if (de && de.offsetParent !== null)
                        return {ok: false, reason: 'divi_error', text: de.innerText.trim().substring(0,120)};
                    const cf = document.querySelector('.wpcf7-response-output');
                    if (cf && cf.offsetParent !== null) {
                        const cls = cf.className || '';
                        const txt = cf.innerText.trim().substring(0,120);
                        if (cls.includes('sent') || cls.includes('mail-sent'))
                            return {ok: true,  reason: 'cf7_sent',  text: txt};
                        if (cls.includes('fail') || cls.includes('invalid') || cls.includes('error'))
                            return {ok: false, reason: 'cf7_fail',  text: txt};
                        return {ok: true, reason: 'cf7_response', text: txt};
                    }
                    return {ok: null, reason: 'unknown'};
                }""")

                logger.info(f"   DOM check: {success_result}  url_after={url_after!r}")
                browser.close()

                if success_result.get('ok') is True:
                    return True, f"OK ({used_version}, Playwright, {success_result.get('reason')})"

                if success_result.get('ok') is False:
                    return False, (
                        f"Submit error: {success_result.get('reason')} "
                        f"— {success_result.get('text', '')}"
                    )

                # URL changed → redirect to thank-you page
                if url_after != contact_page:
                    return True, f"OK ({used_version}, Playwright, redirect)"

                # New thank-you text appeared that was not present before submit
                if body_after != body_before:
                    for word in _thank_words:
                        if word in body_after and word not in body_before:
                            return True, f"OK ({used_version}, Playwright, new_text:{word})"

                # Inconclusive: form was filled + submit clicked + network idle.
                # No explicit error detected — treat as sent to avoid double-submission.
                return True, f"OK ({used_version}, Playwright, assumed-sent)"

        except Exception as e:
            if clicked:
                logger.error(f"Browser error after the submit click on {contact_page}: {e}")
                return False, str(DeliveryUnknownError(e))
            err_str = str(e).lower()
            # Detect antivirus quarantine / missing executable — give actionable message.
            if any(kw in err_str for kw in (
                "executable doesn't exist",
                "executable does not exist",
                "failed to launch",
                "no such file",
                "access is denied",
                "permission denied",
                "cannot find the file",
            )):
                msg = (
                    "Chromium konnte nicht gestartet werden — möglicherweise durch "
                    "Antivirus blockiert.\n"
                    "Lösung: Chromium-Ordner in der Antivirus-Ausnahmeliste hinzufügen:\n"
                    "%LOCALAPPDATA%\\ms-playwright\\"
                )
                logger.error(f"Chromium launch blocked (likely AV): {e}")
                return False, msg
            logger.error(
                f"Playwright submit error for "
                f"{company.get('name') or company.get('firma', '?')}: {e}"
            )
            return False, f"Playwright error: {e}"

    # =========================================================================
    # HELPERS — CHECKBOX CLICKING
    # =========================================================================

    def _tick_checkbox(self, page, field_name: str, field_info: dict) -> bool:
        """Tick a checkbox using multiple strategies, returns True if succeeded.

        Divi and many WP themes hide the real <input type=checkbox> behind a
        CSS-styled overlay — the input is in the DOM (attached) but has
        pointer-events:none / opacity:0, so Playwright's check() times out.
        We therefore try JS-force first (most reliable) and only fall back to
        Playwright's native check() for standard visible checkboxes.

        Strategy order:
          0. Divi et_pb_checkbox_handle: set value on hidden field directly +
             click the visible checkbox so jQuery's change handler fires
          1. JS force-check by @name — sets .checked=true + fires change event
          2. JS force-check by @id  — Divi often only exposes the id attribute
          3. label[for=id] click    — sometimes the label IS visible and clickable
          4. Playwright check() by @name with force=True — for non-hidden inputs
        """
        cb_value = field_info.get('value') or '1'

        # Strategy 0: Divi et_pb_checkbox_handle pattern
        try:
            result = page.evaluate(
                """([name, val]) => {
                    const handle = document.querySelector('input[name="' + name + '"]');
                    if (handle && handle.classList.contains('et_pb_checkbox_handle')) {
                        handle.value = val;
                        handle.dispatchEvent(new Event('change', {bubbles: true}));
                        const container = handle.closest('.et_pb_contact_field');
                        if (container) {
                            const visibleCb = container.querySelector('input[type="checkbox"]');
                            if (visibleCb && !visibleCb.checked) {
                                visibleCb.checked = true;
                                visibleCb.dispatchEvent(new Event('change', {bubbles: true}));
                                visibleCb.dispatchEvent(new Event('click',  {bubbles: true}));
                            }
                        }
                        return true;
                    }
                    return false;
                }""",
                [field_name, cb_value],
            )
            if result:
                logger.debug(
                    f"   _tick_checkbox: Divi handle strategy for '{field_name}' value={cb_value!r}"
                )
                return True
        except Exception:
            pass

        # Strategy 1 & 2: JS setChecked — works regardless of visibility
        try:
            checked = page.evaluate(
                """(name) => {
                    const el = document.querySelector(
                        'input[name="' + name + '"], input[id="' + name + '"]'
                    );
                    if (!el) return false;
                    if (!el.checked) {
                        el.checked = true;
                        el.dispatchEvent(new Event('change', {bubbles: true}));
                        el.dispatchEvent(new Event('input',  {bubbles: true}));
                        el.dispatchEvent(new Event('click',  {bubbles: true}));
                    }
                    return el.checked;
                }""",
                field_name,
            )
            if checked:
                logger.debug(f"   _tick_checkbox: JS strategy succeeded for '{field_name}'")
                return True
        except Exception:
            pass

        # Strategy 3: click label[for=field_name]
        try:
            label = page.locator(f'label[for="{field_name}"]').first
            label.click(timeout=3000, force=True)
            is_now = page.evaluate(
                f'() => !!'
                f'document.querySelector(\'input[name="{field_name}"], input[id="{field_name}"]\')?.checked'
            )
            if is_now:
                return True
        except Exception:
            pass

        # Strategy 4: Playwright force check (visible standard checkboxes)
        try:
            cb = page.locator(f'xpath=//input[@name="{field_name}"]').first
            cb.wait_for(timeout=2000, state='attached')
            cb.check(timeout=3000, force=True)
            return True
        except Exception:
            pass

        logger.warning(f"   _tick_checkbox: all strategies failed for '{field_name}'")
        return False

    # =========================================================================
    # FORM SUBMISSION — requests (fallback)
    # =========================================================================

    def _submit_form_requests(self, company: dict) -> Tuple[bool, str]:
        """Try MESSAGE_PRIORITIES versions longest → shortest via HTTP POST.

        Uses a requests.Session so cookies from the GET nonce-refresh are
        automatically included in the POST.  Falls back to a shorter version
        on HTTP 413/431 (payload too large).
        """
        engine = TemplateEngine()

        form_fields = company.get('form_fields') or {}
        if not form_fields:
            return False, "No form_fields data"

        url = self._get_form_url(company)
        if not url:
            return False, "No form URL"

        contact_page = company.get('contact_page_url') or url
        headers      = self._get_headers(company, contact_page)

        session = requests.Session()
        session.headers.update(headers)

        verify = True
        try:
            session.get(contact_page, timeout=self.timeout, verify=True, allow_redirects=True)
        except requests.exceptions.SSLError:
            logger.warning(f"SSL error on GET {contact_page} — switching to verify=False")
            verify = False
            try:
                session.get(contact_page, timeout=self.timeout, verify=False, allow_redirects=True)
            except requests.RequestException as e:
                logger.warning(f"GET prefetch failed for {contact_page}: {e}")
        except requests.RequestException as e:
            logger.warning(f"GET prefetch failed for {contact_page}: {e}")

        form_fields = self._refresh_nonces(session, contact_page, form_fields, verify)

        for version in MESSAGE_PRIORITIES:
            template = company.get(f'contact_{version}', '')
            if not template:
                continue

            try:
                rendered = engine.render(template, company)
            except Exception as e:
                logger.warning(f"Template render failed ({version}): {e}")
                rendered = template

            if not rendered:
                continue

            form_data = self._build_form_data(form_fields, rendered)

            logger.info(f"📤 Attempt {version} ({len(rendered)} chars) → {url}")
            logger.info(f"   POST URL: {url}  Referer: {contact_page}")

            try:
                resp = session.post(
                    url,
                    data=form_data,
                    timeout=self.timeout,
                    verify=verify,
                    allow_redirects=True,
                )
                logger.info(f"   HTTP {resp.status_code} ← {resp.url}")

                if resp.status_code in (413, 431):
                    logger.warning(f"HTTP {resp.status_code} for {version}, trying shorter…")
                    continue

                if resp.status_code >= 300:
                    return False, f"HTTP {resp.status_code}"

                body_lower = resp.text.lower()

                failure_markers = [
                    'et_pb_contact_error_text',
                    'wpcf7-not-valid',
                    'wpcf7-validation-errors',
                    'gform_validation_errors',
                    'erforderlichen felder',
                    'validation_failed',
                    'mail_failed',
                ]
                success_markers = [
                    'wpcf7-mail-sent-ok',
                    'gform_confirmation_message',
                    'et-pb-contact-message"><p',
                    'danke für ihre nachricht',
                    'vielen dank für ihre nachricht',
                    'ihre nachricht wurde gesendet',
                    'ihre anfrage wurde',
                    'thank you for your message',
                    'thank you for contacting',
                    'we will get back',
                    'message has been sent',
                    'successfully sent',
                    'merci', 'bedankt', 'dziękujemy',
                ]

                hit_failure = any(m in body_lower for m in failure_markers)
                hit_success = any(m in body_lower for m in success_markers)
                logger.info(
                    f"   body check: hit_success={hit_success} hit_failure={hit_failure}"
                )

                if hit_failure:
                    logger.warning(f"   Server rejected form for {version}")
                    return False, "Server rejected form (failure marker in response)"

                if hit_success:
                    return True, f"OK ({version}, HTTP {resp.status_code})"

                logger.info("   No definitive marker — accepting HTTP 200 as success")
                return True, f"OK ({version}, HTTP {resp.status_code}, no-marker)"

            except requests.RequestException as e:
                return False, f"Network: {e}"

        return False, "All message versions failed"

    def _refresh_nonces(
        self,
        session: requests.Session,
        page_url: str,
        form_fields: dict,
        verify: bool,
    ) -> dict:
        """Re-fetch time-sensitive hidden field values (nonces/CSRF tokens) from the live page."""
        try:
            resp = session.get(page_url, timeout=self.timeout, verify=verify, allow_redirects=True)
            html = resp.text
        except requests.RequestException as e:
            logger.warning(f"Nonce refresh GET failed for {page_url}: {e}")
            return form_fields

        hidden_inputs: dict[str, str] = {}
        for m in re.finditer(r'<input[^>]+type=["\']hidden["\'][^>]*>', html, re.IGNORECASE):
            tag     = m.group(0)
            name_m  = re.search(r'name=["\']([^"\']+)["\']',  tag, re.IGNORECASE)
            value_m = re.search(r'value=["\']([^"\']*)["\']', tag, re.IGNORECASE)
            if name_m:
                hidden_inputs[name_m.group(1)] = value_m.group(1) if value_m else ''

        if not hidden_inputs:
            return form_fields

        refreshed = dict(form_fields)
        updated   = []

        for field_name, field_info in refreshed.items():
            if field_info.get('type') != 'hidden':
                continue
            if field_name in hidden_inputs:
                old_val = field_info.get('value', '')
                new_val = hidden_inputs[field_name]
                if old_val != new_val:
                    refreshed[field_name] = {**field_info, 'value': new_val}
                    updated.append(field_name)
                continue
            if _NONCE_PATTERNS.search(field_name):
                logger.warning(
                    f"Nonce field '{field_name}' not found in live HTML of {page_url}"
                )

        if updated:
            logger.info(f"🔄 Refreshed {len(updated)} hidden field(s): {updated}")

        return refreshed

    # =========================================================================
    # HELPERS — FORM DATA BUILDING
    # =========================================================================

    def _build_form_data(self, form_fields: dict, message: str) -> dict:
        """Map sender data onto form fields using the purpose key set by the analyzer."""
        full_name  = self.sender.get('name') or ''
        name_parts = full_name.split()
        first_name = name_parts[0] if name_parts else full_name
        last_name  = name_parts[-1] if len(name_parts) > 1 else full_name

        _purposes         = {fi.get('purpose') for fi in form_fields.values()}
        _name_first_value = first_name if 'name_last' in _purposes else full_name

        form_data: dict = {}
        skipped_other   = []

        for field_name, field_info in form_fields.items():
            field_type = field_info.get('type', '')
            purpose    = field_info.get('purpose', 'other')

            if purpose == 'honeypot':
                form_data[field_name] = ''
                logger.debug(f"   honeypot field '{field_name}' → empty")
                continue

            if field_type == 'hidden':
                value = field_info.get('value')
                if value is not None:
                    form_data[field_name] = str(value)
                else:
                    logger.warning(f"   hidden field '{field_name}' has no value — skipped")
                continue

            if purpose == 'message':
                form_data[field_name] = message
            elif purpose in ('name_full', 'name'):
                form_data[field_name] = full_name
            elif purpose == 'name_first':
                form_data[field_name] = _name_first_value
            elif purpose == 'name_last':
                form_data[field_name] = last_name
            elif purpose == 'email':
                val = self.sender.get('email', '')
                form_data[field_name] = val
                if not val:
                    logger.warning(
                        f"   email field '{field_name}': sender.email is EMPTY — check config!"
                    )
            elif purpose == 'phone':
                form_data[field_name] = self.sender.get('phone', '')
            elif purpose == 'company':
                form_data[field_name] = self.sender.get('company', '')
            elif purpose == 'subject':
                form_data[field_name] = self.form_subject
            elif purpose == 'gdpr':
                html_value = field_info.get('value')
                gdpr_value = str(html_value) if html_value else '1'
                form_data[field_name] = gdpr_value
                logger.info(
                    f"   ✅ gdpr/checkbox '{field_name}' → {gdpr_value!r} "
                    f"(required={field_info.get('required')})"
                )
            else:
                skipped_other.append(f"{field_name}(type={field_type})")

        if skipped_other:
            logger.info(f"   ⚠️ Skipped 'other' fields (not sent): {skipped_other}")

        divi_fields = self._build_divi_email_fields(form_fields)
        if divi_fields is not None:
            form_data[divi_fields[0]] = divi_fields[1]
            form_data.setdefault('token', '')
            logger.info(f"   ✅ Injected {divi_fields[0]} ({len(divi_fields[1])} chars)")

        return form_data

    def _build_divi_email_fields(self, form_fields: dict) -> Optional[Tuple[str, str]]:
        """Build Divi's et_pb_contact_email_fields_N field if this looks like a Divi form.

        Returns:
            (field_name, json_value) tuple, or None if not a Divi form.
        """
        divi_pattern = re.compile(r'^et_pb_contact_.+_(\d+)$')
        form_indices = set()
        for fname in form_fields:
            m = divi_pattern.match(fname)
            if m:
                form_indices.add(int(m.group(1)))

        if not form_indices:
            return None

        form_index = min(form_indices)

        purpose_to_field_type = {
            'email':      'email',
            'message':    'text',
            'gdpr':       'checkbox',
            'name_full':  'input',
            'name':       'input',
            'name_first': 'input',
            'name_last':  'input',
            'phone':      'input',
            'company':    'input',
            'subject':    'input',
        }

        email_fields = []
        for fname, finfo in form_fields.items():
            if finfo.get('type') == 'hidden':
                continue
            purpose     = finfo.get('purpose', 'other')
            original_id = finfo.get('original_id') or re.sub(
                r'_\d+$', '', fname
            ).replace('et_pb_contact_', '')
            field_type = purpose_to_field_type.get(purpose, finfo.get('type', 'input'))
            required   = 'required' if finfo.get('required') else 'not_required'
            label      = finfo.get('label') or fname
            email_fields.append({
                'field_id':      fname,
                'original_id':   original_id,
                'required_mark': required,
                'field_type':    field_type,
                'field_label':   label,
            })

        key = f'et_pb_contact_email_fields_{form_index}'
        return key, json.dumps(email_fields)

    def _get_form_url(self, company: dict) -> Optional[str]:
        """Build the absolute form submission URL from contact_page_url + form_action."""
        action       = company.get('form_action', '') or ''
        contact_page = company.get('contact_page_url', '') or ''
        website      = company.get('website', '') or ''

        base = contact_page or website
        if not base:
            return None
        if not base.startswith('http'):
            base = 'https://' + base

        if action:
            if action.startswith('http'):
                return action
            return urljoin(base, action)

        return base

    def _get_headers(self, company: dict, referer: Optional[str] = None) -> dict:
        """Return browser-like HTTP headers."""
        website = company.get('website', '')
        if website and not website.startswith('http'):
            website = 'https://' + website
        return {
            'User-Agent': (
                'Mozilla/5.0 (Windows NT 10.0; Win64; x64) '
                'AppleWebKit/537.36 (KHTML, like Gecko) '
                'Chrome/120.0.0.0 Safari/537.36'
            ),
            'Accept':          'text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8',
            'Accept-Language': 'de-DE,de;q=0.9,en;q=0.8',
            'Origin':          website,
            'Referer':         referer or website,
            'X-Requested-With': 'XMLHttpRequest',
        }
