#!/usr/bin/env python3
"""
HtmlFormParser — rule-based contact form extractor.

Parses raw HTML and returns the same field-dict schema that Gemini used to
produce, so ContactFormAnalyzer can use both interchangeably.

Supported frameworks (auto-detected):
  - Divi (et_pb_contact_*)
  - Contact Form 7 (_wpcf7, your-*)
  - Gravity Forms (input_N_M, gform_*)
  - Generic HTML forms

Return schema (mirrors Gemini contact_analyze_form.txt output):
  {
    "found":       bool,
    "form_action": str | None,
    "form_method": str,          # "POST" | "GET"
    "has_captcha": bool,
    "captcha_type": str | None,
    "is_js_only":  bool,
    "fields": {
        "<name>": {
            "type":     str,   # "text"|"email"|"tel"|"textarea"|"checkbox"|"hidden"|"select"
            "purpose":  str,   # see PURPOSE_* constants
            "required": bool,
            "value":    str,   # only for hidden/checkbox
            "label":    str,   # human-readable label if found
            "original_id": str,  # for Divi: original_id extracted from field name
        }
    },
    "reason_if_not_found": str | None,
  }
"""

import logging
import re
from typing import Optional
from urllib.parse import urljoin

from bs4 import BeautifulSoup, Tag

logger = logging.getLogger(__name__)

# ─── Purpose constants ────────────────────────────────────────────────────────
P_NAME_FIRST = 'name_first'
P_NAME_LAST  = 'name_last'
P_NAME_FULL  = 'name_full'
P_EMAIL      = 'email'
P_PHONE      = 'phone'
P_MESSAGE    = 'message'
P_SUBJECT    = 'subject'
P_COMPANY    = 'company'
P_GDPR       = 'gdpr'
P_HIDDEN     = 'hidden'
P_HONEYPOT   = 'honeypot'
P_OTHER      = 'other'

# ─── Keyword sets for field classification ───────────────────────────────────

_NAME_FIRST_KW = {'vorname', 'firstname', 'first_name', 'first-name', 'fname',
                  'given', 'given_name', 'prenom', 'nombre'}
_NAME_LAST_KW  = {'nachname', 'lastname', 'last_name', 'last-name', 'lname',
                  'surname', 'family', 'family_name', 'nom', 'apellido'}
_NAME_ANY_KW   = {'name', 'fullname', 'full_name', 'full-name', 'your-name',
                  'contact_name', 'contactname'}
_EMAIL_KW      = {'email', 'e-mail', 'mail', 'your-email', 'emailaddress',
                  'email_address'}
_PHONE_KW      = {'phone', 'telefon', 'telefonnummer', 'tel', 'mobile',
                  'handy', 'your-phone', 'phonenumber', 'phone_number',
                  'mobilnummer', 'cellphone', 'fon'}
_COMPANY_KW    = {'firma', 'company', 'unternehmen', 'organisation',
                  'organization', 'your-company', 'companyname', 'betrieb'}
_MESSAGE_KW    = {'message', 'nachricht', 'your-message', 'msg', 'text',
                  'anliegen', 'bemerkung', 'kommentar', 'comment', 'body',
                  'content', 'details', 'description', 'betreff_nachricht'}
_SUBJECT_KW    = {'subject', 'betreff', 'your-subject', 'topic', 'thema',
                  'betreff_feld', 'titel'}
_GDPR_KW       = {'datenschutz', 'privacy', 'dsgvo', 'agb', 'terms',
                  'consent', 'accept', 'zustimm', 'einverstanden',
                  'ich_akzeptiere', 'policy', 'gdpr', 'legal', 'agree',
                  'einwilligung', 'datenschutzerklaerung'}
_HONEYPOT_KW   = {'url', 'website', 'hp', 'honeypot', 'bot_check',
                  'bot_trap', 'spam', 'fax', 'address2', 'confirm_email'}

# Captcha detection patterns
_CAPTCHA_PATTERNS = {
    'recaptcha_v2':  [r'g-recaptcha', r'data-sitekey', r'grecaptcha'],
    'recaptcha_v3':  [r'grecaptcha\.execute', r'recaptcha/api\.js'],
    'hcaptcha':      [r'h-captcha', r'hcaptcha\.com'],
    'turnstile':     [r'cf-turnstile', r'challenges\.cloudflare\.com'],
    'friendly':      [r'frc-captcha', r'friendlycaptcha'],
}

# Divi field name pattern: et_pb_contact_<original_id>_<form_index>
_DIVI_FIELD_RE = re.compile(r'^et_pb_contact_(.+?)_(\d+)$')

# CF7 field name pattern: your-*, _wpcf7*
_CF7_RE = re.compile(r'^(your-|_wpcf7)')

# Gravity Forms: input_N or input_N_M, gform_*
_GRAVITY_RE = re.compile(r'^(input_\d|gform_)')


class HtmlFormParser:
    """Rule-based contact form extractor from raw HTML.

    Instantiate once; call parse() per page.
    """

    def parse(self, html: str, page_url: str) -> dict:
        """Parse *html* and return form metadata dict.

        Args:
            html:     Raw HTML string of the page.
            page_url: Absolute URL of the page (used to resolve relative action).

        Returns:
            Dict matching contact_analyze_form.txt output schema.
        """
        if not html:
            return self._not_found('Empty HTML')

        soup = BeautifulSoup(html, 'html.parser')

        # ── Captcha detection (page-level, before form search) ───────────────
        has_captcha, captcha_type = self._detect_captcha(html)

        # ── Find best contact form ────────────────────────────────────────────
        form = self._find_contact_form(soup)
        if form is None:
            # Check if JS-only
            if self._is_js_only(soup, html):
                return self._js_only_result()
            return self._not_found('No contact form found in static HTML')

        # ── Extract form metadata ─────────────────────────────────────────────
        action = form.get('action', '') or ''
        if action and not action.startswith('http'):
            action = urljoin(page_url, action)
        method = (form.get('method', 'post') or 'post').upper()

        # ── Build label map: id → label text ─────────────────────────────────
        label_map = self._build_label_map(form)

        # ── Extract fields ────────────────────────────────────────────────────
        fields = self._extract_fields(form, label_map, page_url)

        if not fields:
            return self._not_found('Form found but no usable fields extracted')

        # ── Validate: must have at least email/name + message ─────────────────
        purposes = {v['purpose'] for v in fields.values()}
        has_message = P_MESSAGE in purposes
        has_contact = bool(purposes & {P_EMAIL, P_NAME_FULL, P_NAME_FIRST})
        if not (has_message and has_contact):
            return self._not_found(
                f'Form lacks required fields (purposes found: {sorted(purposes)})'
            )

        logger.info(
            f"HtmlFormParser: found form at {page_url} — "
            f"{len(fields)} fields, action={action!r}"
        )
        return {
            'found':               True,
            'form_action':         action or None,
            'form_method':         method,
            'has_captcha':         has_captcha,
            'captcha_type':        captcha_type,
            'is_js_only':          False,
            'fields':              fields,
            'reason_if_not_found': None,
        }

    # =========================================================================
    # FORM SELECTION
    # =========================================================================

    def _find_contact_form(self, soup: BeautifulSoup) -> Optional[Tag]:
        """Return the best contact form <form> tag, or None."""
        forms = soup.find_all('form')
        if not forms:
            return None

        scored = [(self._score_form(f), f) for f in forms]
        scored.sort(key=lambda x: x[0], reverse=True)

        best_score, best_form = scored[0]
        if best_score <= 0:
            return None
        return best_form

    def _score_form(self, form: Tag) -> int:
        """Score a form: higher = more likely to be a contact form."""
        score = 0
        html_lower = str(form).lower()

        # Disqualifiers
        if form.find('input', {'type': 'password'}):
            return -100  # login form
        if form.find('input', {'type': 'search'}):
            score -= 20

        # Has textarea → strong signal for contact form
        if form.find('textarea'):
            score += 40

        # Framework detection
        if 'et_pb_contact' in html_lower:
            score += 30  # Divi
        if '_wpcf7' in html_lower:
            score += 30  # CF7
        if 'gform_' in html_lower:
            score += 30  # Gravity
        if 'ninja' in html_lower or 'nf-form' in html_lower:
            score += 20  # Ninja Forms

        # Action/class hints
        action = (form.get('action') or '').lower()
        cls    = ' '.join(form.get('class') or []).lower()
        for kw in ('kontakt', 'contact', 'anfrage', 'inquiry', 'message'):
            if kw in action or kw in cls:
                score += 15

        # Has email input
        if form.find('input', {'type': 'email'}) or \
           form.find('input', attrs={'name': re.compile(r'email', re.I)}):
            score += 20

        # Number of text inputs (more = more likely contact form vs newsletter)
        inputs = form.find_all('input', {'type': ['text', 'tel', 'email', '']})
        score += min(len(inputs), 5) * 5

        # Newsletter disqualifier: only one input + no textarea
        if len(inputs) <= 1 and not form.find('textarea'):
            score -= 30

        return score

    # =========================================================================
    # FIELD EXTRACTION
    # =========================================================================

    def _extract_fields(
        self, form: Tag, label_map: dict, page_url: str
    ) -> dict:
        """Extract all relevant fields from the form."""
        fields: dict = {}
        seen_names: set = set()

        # ── Divi: map et_pb_checkbox_handle value from visible checkbox ──────
        # Divi renders GDPR checkboxes as TWO elements:
        #   1. <input type="hidden" name="et_pb_contact_datenschutz_0"
        #             class="et_pb_checkbox_handle"> — this gets POSTed
        #   2. <input type="checkbox" id="et_pb_contact_datenschutz_5_0"
        #             value="Ich akzeptiere die"> — NO name, never POSTed
        # jQuery sets the hidden field's value when the visible checkbox is
        # clicked.  We pre-populate the hidden handle with the visible
        # checkbox's value so the form submitter can send the correct value.
        _cb_handle_value: dict[str, str] = {}
        for cb in form.find_all('input', {'type': 'checkbox'}):
            if not cb.get('name') and cb.get('id'):
                cb_id  = cb['id']
                cb_val = cb.get('value', '') or ''
                parent = cb.parent
                # Walk up to find the sibling hidden handle with et_pb_checkbox_handle class
                container = parent
                for _ in range(4):
                    if container is None:
                        break
                    handle = container.find('input', class_='et_pb_checkbox_handle')
                    if handle and handle.get('name'):
                        _cb_handle_value[handle['name']] = cb_val
                        logger.debug(
                            f"Divi checkbox handle: hidden name={handle['name']!r} "
                            f"← visible id={cb_id!r} value={cb_val!r}"
                        )
                        break
                    container = getattr(container, 'parent', None)
                # Do NOT synthesise a name — the hidden handle is the real field

        for el in form.find_all(['input', 'textarea', 'select']):
            name = el.get('name', '').strip()
            if not name or name in seen_names:
                continue
            seen_names.add(name)

            tag_type = el.name  # 'input', 'textarea', 'select'
            input_type = (el.get('type') or 'text').lower()

            # Skip submit/button/image/reset
            if input_type in ('submit', 'button', 'image', 'reset'):
                continue

            label_text = (
                label_map.get(el.get('id', '')) or
                label_map.get(name) or
                el.get('placeholder', '') or
                ''
            ).strip()

            required = bool(
                el.get('required') or
                el.get('data-required_mark') == 'required' or
                el.get('aria-required') == 'true'
            )

            value = el.get('value', '') or ''

            # Build the field info dict
            if input_type == 'hidden':
                # Divi et_pb_checkbox_handle: hidden field that receives the
                # checkbox value via jQuery — treat as gdpr, not as a plain
                # hidden token, so the sender fills it correctly.
                if 'et_pb_checkbox_handle' in (el.get('class') or []):
                    cb_val = _cb_handle_value.get(name, '') or '1'
                    fields[name] = {
                        'type':     'checkbox',
                        'purpose':  P_GDPR,
                        'required': el.get('data-required_mark') == 'required',
                        'value':    cb_val,
                        'label':    label_text,
                    }
                    m = _DIVI_FIELD_RE.match(name)
                    if m:
                        fields[name]['original_id'] = m.group(1)
                    logger.debug(
                        f"Divi checkbox handle {name!r} → purpose=gdpr value={cb_val!r}"
                    )
                    continue
                fields[name] = {
                    'type':     'hidden',
                    'purpose':  P_HIDDEN,
                    'required': False,
                    'value':    value,
                    'label':    label_text,
                }
                # Annotate Divi original_id for _build_divi_email_fields
                m = _DIVI_FIELD_RE.match(name)
                if m:
                    fields[name]['original_id'] = m.group(1)
                continue

            if tag_type == 'textarea':
                purpose = self._classify_purpose(
                    name, label_text, 'textarea', input_type, form
                )
                fields[name] = {
                    'type':     'textarea',
                    'purpose':  purpose,
                    'required': required,
                    'label':    label_text,
                }
                continue

            if tag_type == 'select':
                purpose = self._classify_purpose(
                    name, label_text, 'select', input_type, form
                )
                fields[name] = {
                    'type':     'select',
                    'purpose':  purpose,
                    'required': required,
                    'label':    label_text,
                }
                continue

            # input (text/email/tel/checkbox/radio/...)
            if input_type == 'checkbox':
                purpose = self._classify_checkbox(name, label_text, el)
                entry = {
                    'type':     'checkbox',
                    'purpose':  purpose,
                    'required': required,
                    'label':    label_text,
                }
                if value:
                    entry['value'] = value
                fields[name] = entry
                m = _DIVI_FIELD_RE.match(name)
                if m:
                    fields[name]['original_id'] = m.group(1)
                continue

            if input_type == 'radio':
                # Skip radio — rarely in basic contact forms, complex to handle
                continue

            # Regular text/email/tel/number/url input
            purpose = self._classify_purpose(
                name, label_text, 'input', input_type, form
            )
            entry: dict = {
                'type':     input_type if input_type in ('email', 'tel') else 'text',
                'purpose':  purpose,
                'required': required,
                'label':    label_text,
            }
            # Honeypot fields keep their value="" always
            if purpose == P_HONEYPOT:
                entry['value'] = ''
            m = _DIVI_FIELD_RE.match(name)
            if m:
                entry['original_id'] = m.group(1)
            fields[name] = entry

        return fields

    # =========================================================================
    # PURPOSE CLASSIFICATION
    # =========================================================================

    def _classify_purpose(
        self,
        name: str,
        label: str,
        tag: str,
        input_type: str,
        form: Tag,
    ) -> str:
        """Classify field purpose from name + label + type."""
        n = name.lower()
        lb = label.lower()
        combined = n + ' ' + lb

        # Email by type
        if input_type == 'email':
            return P_EMAIL

        # Textarea → message (default for textareas)
        if tag == 'textarea':
            for kw in _SUBJECT_KW:
                if kw in combined:
                    return P_SUBJECT
            return P_MESSAGE

        # Honeypot: hidden-via-style or known trap names
        if self._is_honeypot(n, form):
            return P_HONEYPOT

        # Keyword matching — order matters: specific before general
        for kw in _EMAIL_KW:
            if kw in combined:
                return P_EMAIL
        for kw in _PHONE_KW:
            if kw in combined:
                return P_PHONE
        for kw in _COMPANY_KW:
            if kw in combined:
                return P_COMPANY
        for kw in _SUBJECT_KW:
            if kw in combined:
                return P_SUBJECT
        for kw in _MESSAGE_KW:
            if kw in combined:
                return P_MESSAGE
        for kw in _NAME_FIRST_KW:
            if kw in combined:
                return P_NAME_FIRST
        for kw in _NAME_LAST_KW:
            if kw in combined:
                return P_NAME_LAST
        for kw in _NAME_ANY_KW:
            if kw in combined:
                return P_NAME_FULL

        # Divi-specific: infer from original_id
        m = _DIVI_FIELD_RE.match(name)
        if m:
            oid = m.group(1).lower()
            return self._classify_divi_original_id(oid)

        # CF7 your-* fields
        if name.startswith('your-'):
            suffix = name[5:]
            return self._classify_purpose(suffix, label, tag, input_type, form)

        return P_OTHER

    def _classify_divi_original_id(self, oid: str) -> str:
        """Map Divi original_id to purpose."""
        if 'email' in oid:
            return P_EMAIL
        if 'phone' in oid or 'tel' in oid:
            return P_PHONE
        if 'message' in oid or 'nachricht' in oid or 'msg' in oid:
            return P_MESSAGE
        if 'company' in oid or 'firma' in oid:
            return P_COMPANY
        if 'name_2' in oid or 'vorname' in oid or 'firstname' in oid:
            return P_NAME_FIRST
        if 'name_1' in oid or 'nachname' in oid or 'lastname' in oid:
            return P_NAME_LAST
        if 'name' in oid:
            return P_NAME_FULL
        if 'subject' in oid or 'betreff' in oid:
            return P_SUBJECT
        return P_OTHER

    def _classify_checkbox(self, name: str, label: str, el: Tag) -> str:
        """Classify a checkbox as gdpr, honeypot, or other."""
        combined = (name + ' ' + label).lower()
        for kw in _GDPR_KW:
            if kw in combined:
                return P_GDPR
        # Check parent container text
        parent = el.find_parent('p') or el.find_parent('div')
        if parent:
            parent_text = parent.get_text(' ', strip=True).lower()
            for kw in _GDPR_KW:
                if kw in parent_text:
                    return P_GDPR
        return P_OTHER

    # =========================================================================
    # HONEYPOT DETECTION
    # =========================================================================

    def _is_honeypot(self, name_lower: str, form: Tag) -> bool:
        """Return True if this field looks like a honeypot trap."""
        for kw in _HONEYPOT_KW:
            if kw == name_lower:
                return True
        return False

    # =========================================================================
    # LABEL MAP
    # =========================================================================

    def _build_label_map(self, form: Tag) -> dict:
        """Return {id_or_name: label_text} for all <label> elements in form."""
        label_map: dict = {}
        for label in form.find_all('label'):
            for_attr = label.get('for', '').strip()
            text = label.get_text(' ', strip=True)
            if for_attr and text:
                label_map[for_attr] = text
        return label_map

    # =========================================================================
    # CAPTCHA DETECTION
    # =========================================================================

    def _detect_captcha(self, html: str) -> tuple[bool, Optional[str]]:
        """Scan page HTML for captcha markers."""
        for captcha_type, patterns in _CAPTCHA_PATTERNS.items():
            for pat in patterns:
                if re.search(pat, html, re.IGNORECASE):
                    logger.debug(f"Captcha detected: {captcha_type}")
                    return True, captcha_type
        return False, None

    # =========================================================================
    # JS-ONLY DETECTION
    # =========================================================================

    def _is_js_only(self, soup: BeautifulSoup, html: str) -> bool:
        """Return True if there are no static forms but JS suggests a dynamic form."""
        if soup.find('form'):
            return False
        js_hints = [
            r'contact.{0,20}form', r'ContactForm', r'contactRoot',
            r'contact-root', r'contact-widget', r'wpforms',
            r'ninja.{0,10}form', r'forminator',
        ]
        for hint in js_hints:
            if re.search(hint, html, re.IGNORECASE):
                return True
        return False

    # =========================================================================
    # RESULT BUILDERS
    # =========================================================================

    def _not_found(self, reason: str) -> dict:
        logger.debug(f"HtmlFormParser: not found — {reason}")
        return {
            'found':               False,
            'form_action':         None,
            'form_method':         'POST',
            'has_captcha':         False,
            'captcha_type':        None,
            'is_js_only':          False,
            'fields':              {},
            'reason_if_not_found': reason,
        }

    def _js_only_result(self) -> dict:
        return {
            'found':               False,
            'form_action':         None,
            'form_method':         'POST',
            'has_captcha':         False,
            'captcha_type':        None,
            'is_js_only':          True,
            'fields':              {},
            'reason_if_not_found': 'No static form — JS-rendered form suspected',
        }
