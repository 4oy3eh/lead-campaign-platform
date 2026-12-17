"""
Tests for HtmlFormParser on known HTML snippets (Divi, CF7, generic).
"""

import logging

from enrichment.html_form_parser import HtmlFormParser

logging.basicConfig(level=logging.INFO, format='%(levelname)s %(message)s')
logger = logging.getLogger(__name__)

parser = HtmlFormParser()


# ─── Unit test helpers ────────────────────────────────────────────────────────

def check(result: dict, expected_purposes: list[str]) -> None:
    """Assert the parser found a form carrying every expected field purpose.

    Args:
        result: The dict returned by ``HtmlFormParser.parse``.
        expected_purposes: Field purposes that must all be present.
    """
    assert result['found'], f"found=False, reason={result.get('reason_if_not_found')}"
    purposes = {v['purpose'] for v in result['fields'].values()}
    missing = [p for p in expected_purposes if p not in purposes]
    assert missing == [], f"missing purposes {missing}, got {sorted(purposes)}"


# ─── Unit tests ───────────────────────────────────────────────────────────────

def test_divi_form():
    html = """
    <form class="et_pb_contact_form clearfix" method="post" action="/kontakt/">
      <input type="hidden" name="_wpnonce-et-pb-contact-form-submitted-0" value="abc123">
      <input type="hidden" name="_wp_http_referer" value="/kontakt/">
      <input type="text" name="et_pb_contact_name_2_0" placeholder="Vorname" data-required_mark="required">
      <input type="text" name="et_pb_contact_company_0" placeholder="Nachname" data-required_mark="required">
      <input type="text" name="et_pb_contact_phone_0" placeholder="Telefonnummer">
      <input type="text" name="et_pb_contact_email_0" placeholder="Email" data-required_mark="required">
      <textarea name="et_pb_contact_message_0" placeholder="Ihre Nachricht" data-required_mark="required"></textarea>
      <p class="et_pb_contact_field" data-id="datenschutz" data-type="checkbox">
        <label for="et_pb_contact_datenschutz_0" class="et_pb_contact_form_label">Datenschutz</label>
        <input class="et_pb_checkbox_handle" type="hidden" name="et_pb_contact_datenschutz_0"
               data-required_mark="required" data-field_type="checkbox" data-original_id="datenschutz">
        <span class="et_pb_contact_field_options_wrapper">
          <span class="et_pb_contact_field_options_list">
            <span class="et_pb_contact_field_checkbox">
              <input type="checkbox" id="et_pb_contact_datenschutz_5_0" class="input" value="Ich akzeptiere die" data-id="-1">
              <label for="et_pb_contact_datenschutz_5_0">Ich akzeptiere die Datenschutzbestimmungen</label>
            </span>
          </span>
        </span>
      </p>
      <input type="hidden" name="et_pb_contactform_submit_0" value="et_contact_proccess">
      <button type="submit">Nachricht senden</button>
    </form>
    """
    result = parser.parse(html, 'https://example.de/kontakt/')
    check(result, ['name_first', 'email', 'message', 'gdpr'])
    # The field that is actually POSTed is the hidden et_pb_checkbox_handle; the
    # visible checkbox carries the consent text but has NO name, so it is never
    # submitted. The parser must copy that text onto the handle — verified
    # against live Divi 4.27 markup (angstzentrum24.de, valmon.de).
    gdpr_field = next(
        (f for f in result['fields'].values() if f['purpose'] == 'gdpr'), None
    )
    assert gdpr_field and gdpr_field.get('value') == 'Ich akzeptiere die', \
        f"GDPR value wrong: {gdpr_field}"


def test_cf7_form():
    html = """
    <form action="/kontakt/#wpcf7-f5-o1" method="post">
      <input type="hidden" name="_wpcf7" value="5">
      <input type="hidden" name="_wpcf7_version" value="5.8">
      <input type="hidden" name="_wpcf7_locale" value="de_DE">
      <input type="hidden" name="_wpcf7_unit_tag" value="wpcf7-f5-o1">
      <input type="hidden" name="_wpcf7_container_post" value="0">
      <input type="text" name="your-name" placeholder="Ihr Name" required>
      <input type="email" name="your-email" placeholder="Ihre E-Mail" required>
      <input type="tel" name="your-phone" placeholder="Telefon">
      <textarea name="your-message" placeholder="Nachricht" required></textarea>
      <input type="checkbox" name="datenschutz" value="on" required>
      <label for="datenschutz">Ich akzeptiere die Datenschutzerklärung</label>
      <input type="submit" value="Senden">
    </form>
    """
    result = parser.parse(html, 'https://example.de/kontakt/')
    check(result, ['name_full', 'email', 'phone', 'message', 'gdpr'])


def test_generic_form():
    html = """
    <form method="post" action="/contact-submit">
      <label for="fname">Vorname</label>
      <input type="text" id="fname" name="firstName" required>
      <label for="lname">Nachname</label>
      <input type="text" id="lname" name="lastName" required>
      <label for="email">E-Mail</label>
      <input type="email" id="email" name="email" required>
      <label for="company">Firma</label>
      <input type="text" id="company" name="company">
      <label for="msg">Ihre Nachricht</label>
      <textarea id="msg" name="message" required></textarea>
      <input type="text" name="url" style="display:none" tabindex="-1">
      <button type="submit">Absenden</button>
    </form>
    """
    result = parser.parse(html, 'https://example.de/contact/')
    check(result, ['name_first', 'name_last', 'email', 'company', 'message'])
    # Honeypot must be recognised
    hp = result['fields'].get('url', {})
    assert hp.get('purpose') == 'honeypot', f"honeypot 'url' not detected: {hp}"


def test_login_form_rejected():
    html = """
    <form method="post" action="/login">
      <input type="text" name="username">
      <input type="password" name="password">
      <button type="submit">Login</button>
    </form>
    """
    result = parser.parse(html, 'https://example.de/login')
    assert not result['found']


def test_newsletter_rejected():
    html = """
    <form method="post" action="/newsletter">
      <input type="email" name="email" placeholder="Ihre E-Mail">
      <button type="submit">Abonnieren</button>
    </form>
    """
    result = parser.parse(html, 'https://example.de/')
    assert not result['found']
