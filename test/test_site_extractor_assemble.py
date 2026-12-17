#!/usr/bin/env python3
"""Unit tests for document assembly and junk detection.

Every junk case here is taken from a site that turned up in a random live
sample of the `companies` table, so a regression means a regression on real
production data. The headline case is the Fahrradhostel whose broken
CodeIgniter install emitted 1,304 words of PHP backtraces — the highest word
count in the whole sample, and entirely worthless.
"""
from __future__ import annotations

import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from enrichment.site_extractor.assemble import (  # noqa: E402
    assemble_document,
    condense_impressum,
    detect_junk,
    detect_language,
    judge_status,
    drop_boilerplate,
    render_text,
    segments,
    signal_score,
    text_units,
    unique_line_ratio,
)
from enrichment.site_extractor.models import (  # noqa: E402
    STATUS_EMPTY,
    STATUS_JUNK,
    STATUS_OK,
    ExtractConfig,
    PageStructure,
)

REAL_STRUCTURE = PageStructure(
    title="Brandts Elektrotechnik GmbH",
    meta_description="Elektroinstallation und Photovoltaik in Musterstadt.",
    jsonld_types=("Organization", "LocalBusiness"),
    headings=("Elektrotechnik für Gewerbe", "Unsere Schwerpunkte"),
    body_text="irrelevant here",
)
REAL_HOME_TEXT = (
    "Die Brandts Elektrotechnik GmbH plant und installiert seit 1982 "
    "elektrotechnische Anlagen für Gewerbebetriebe und private Bauherren im "
    "Ruhrgebiet. Schwerpunkte sind Photovoltaikanlagen, Ladeinfrastruktur für "
    "Elektrofahrzeuge und die Automatisierung von Gebäudetechnik nach KNX."
)


# ---------------------------------------------------------------------------
# render_text
# ---------------------------------------------------------------------------

def test_renders_one_labelled_line_per_field_in_a_fixed_order() -> None:
    text = render_text(
        title="T", meta="M", home="H", leistungen="L", ueber_uns="U",
        headings=("H1", "H2"),
    )

    assert text.splitlines() == [
        "TITLE: T", "META: M", "H1-H3: H1 | H2",
        "LEISTUNGEN: L", "UEBER: U", "HOME: H",
    ]


def test_empty_fields_are_omitted_rather_than_left_blank() -> None:
    """A label with nothing after it is a token spent on nothing."""
    text = render_text(
        title="T", meta="", home="", leistungen="L", ueber_uns="", headings=(),
    )

    assert text.splitlines() == ["TITLE: T", "LEISTUNGEN: L"]


def test_everything_empty_renders_nothing() -> None:
    assert render_text("", "", "", "", "", ()) == ""


def test_section_newlines_are_flattened_onto_one_line() -> None:
    """Raw newlines would make one section look like many to the line-based
    signal score and repetition detector."""
    text = render_text(
        title="T", meta="", home="", leistungen="Erste Zeile\n\nZweite Zeile",
        ueber_uns="", headings=(),
    )

    assert text.splitlines() == ["TITLE: T", "LEISTUNGEN: Erste Zeile / Zweite Zeile"]


def test_sections_are_capped() -> None:
    text = render_text(
        title="", meta="", home="", leistungen="w " * 500, ueber_uns="",
        headings=(), max_section_chars=50,
    )

    assert len(text) <= len("LEISTUNGEN: ") + 50


def test_identical_input_renders_identical_text() -> None:
    """Byte-stability is what makes content_hash a usable cache key."""
    args = dict(
        title="T", meta="M", home="H", leistungen="L", ueber_uns="U", headings=("H",),
    )

    assert render_text(**args) == render_text(**args)


# ---------------------------------------------------------------------------
# signal_score — the inverted-signal fix
# ---------------------------------------------------------------------------

def test_repeated_lines_are_counted_once() -> None:
    """A page that says one thing forty times has said one thing."""
    text = "\n".join(["LEISTUNGEN: Die Suche konnte nicht ausgeführt werden."] * 40)

    assert signal_score(text) == 7
    assert len(text.split()) == 280


def test_distinct_lines_all_count() -> None:
    text = "TITLE: eins zwei\nMETA: drei vier fünf"

    assert signal_score(text) == 7


def test_empty_text_scores_zero() -> None:
    assert signal_score("") == 0
    assert signal_score("   \n\n  ") == 0


def test_the_php_dump_scores_below_a_short_real_site() -> None:
    """The whole point: length must not outrank substance.

    On live data this exact shape produced 1,304 words — the highest count in
    the sample — while a legitimate short homepage produced 106.
    """
    php_dump = "\n".join([
        "LEISTUNGEN: A PHP Error was encountered Severity 8192 Message deprecated",
    ] * 60)
    real = render_text(
        title="Spenglerei Beispiel", meta="Spenglerei und Klempnerei",
        home=REAL_HOME_TEXT, leistungen="", ueber_uns="",
        headings=("Leistungen",),
    )

    assert signal_score(php_dump) < signal_score(real)


# ---------------------------------------------------------------------------
# unique_line_ratio
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("text,expected", [
    ("", 1.0),
    ("nur eine Zeile", 1.0),
    ("a\nb\nc\nd", 1.0),
    ("a\na\na\na", 0.25),
    ("a\nb\na\nb", 0.5),
])
def test_unique_line_ratio(text: str, expected: float) -> None:
    assert unique_line_ratio(text) == pytest.approx(expected)


# ---------------------------------------------------------------------------
# Boilerplate removal — C4's shape: drop the line, keep the document
#
# Measured over 1,803 cached and live documents: 124 of them (6.9 %) carry
# chrome, and removing it takes 0.61 % of the corpus's words. Every phrase in
# the list was checked against those documents first, because a marker that is
# chrome on one site is trade vocabulary on another.
# ---------------------------------------------------------------------------

def test_a_cookie_banner_is_dropped_and_the_business_kept() -> None:
    """The Sparkasse cookie text was the largest single block in the corpus.

    483 words on one document, repeated verbatim across five more savings
    banks. It says nothing about banking.
    """
    text = render_text(
        title="Sparkasse Beispielstadt",
        meta="Ihre Sparkasse in Beispielstadt",
        home=(
            "Wir, als Ihre Sparkasse, verwenden Cookies, die unbedingt "
            "erforderlich sind, um Ihnen unsere Website zur Verfuegung zu "
            "stellen.\n"
            "Baufinanzierung, Geldanlage, Wertpapiere und Vorsorge fuer "
            "Privatkunden und Firmenkunden."
        ),
        leistungen="", ueber_uns="", headings=("Cookie-Einstellungen", "Kredite"),
    )

    assert "Cookie" not in text
    assert "Baufinanzierung" in text
    assert "Kredite" in text


def test_a_javascript_notice_goes_but_the_pharmacy_stays() -> None:
    """stadt-apotheke.example was deleted for this one heading; it scored 440."""
    text = render_text(
        title="Stadt-Apotheke",
        meta="Ihre Stadt-Apotheke in Musterstadt",
        home="Beratung zu Allergie, Diabetes, Homoeopathie und Impfberatung.",
        leistungen="", ueber_uns="",
        headings=(
            "Sie haben kein Javascript aktiviert. Bitte aktivieren Sie "
            "Javascript und laden Sie die Seite neu.",
            "Willkommen in Ihrer Apotheke",
        ),
    )

    assert "Javascript" not in text
    assert "Impfberatung" in text
    assert "Willkommen in Ihrer Apotheke" in text


def test_the_bare_word_javascript_is_never_stripped() -> None:
    """C4 removes every line containing "javascript". We cannot.

    webagentur-beispiel.example: "Unsere tiefgreifenden Kenntnisse in PHP, MySQL,
    JavaScript, HTML5 und CSS" — those are the words that place a web agency
    in the taxonomy. The list is phrase-based for exactly this reason.
    """
    text = render_text(
        title="Beispieler Webdesign",
        meta="", home="",
        leistungen=(
            "Wir beherrschen unser Handwerk: Unsere tiefgreifenden Kenntnisse "
            "in PHP, MySQL, JavaScript, HTML5 und CSS gehen weit ueber das "
            "Uebliche hinaus."
        ),
        ueber_uns="", headings=(),
    )

    assert "JavaScript" in text
    assert "PHP, MySQL" in text


def test_security_check_wording_is_not_stripped_from_an_it_contractor() -> None:
    """wartung-beispiel.example writes "Sicherheitsprüfung" about its maintenance service.

    Only "Sicherheitsüberprüfung", the challenge-page heading, is chrome; the
    shorter word is a service and stays.
    """
    kept = drop_boilerplate([
        "Nach dem Initialprojekt beginnt die Wartung. Unsere IT-Experten "
        "uebernehmen die Sicherheitspruefung Ihrer Systeme.",
        "Sicherheitsüberprüfung",
    ])

    assert len(kept) == 1
    assert "IT-Experten" in kept[0]


def test_a_wall_with_nothing_behind_it_strips_to_nothing() -> None:
    """Six live sites served exactly this and no company text at all.

    Stripping leaves an empty document, which judge_status calls ``empty`` —
    the browser escalation that recovers such a page is decided by the crawler
    on the raw page, not on the assembled document.
    """
    text = render_text(
        title="Wird geladen...", meta="", home=(
            "JavaScript ist erforderlich. Bitte aktivieren Sie JavaScript in "
            "Ihrem Browser.\nSicherheitsüberprüfung\nEinen Moment bitte..."
        ),
        leistungen="", ueber_uns="", headings=("Sicherheitsüberprüfung",),
    )

    assert text == ""
    assert judge_status(text, signal_score(text), ExtractConfig()) == STATUS_EMPTY


def test_template_filler_is_dropped_without_losing_the_page() -> None:
    """C4 discards any document containing "lorem ipsum".

    That would take the Wyndham hotel with it — its sample security question
    reads "long question lorem ipsum dolor" inside a 1,910-word document. The
    filler line goes; the hotel stays.
    """
    text = render_text(
        title="Hotel", meta="", home="",
        leistungen=(
            "Lorem ipsum dolor sit amet, consectetur adipiscing elit.\n"
            "Komfortable Zimmer mit Fruehstuecksbuffet und Tagungsraeumen."
        ),
        ueber_uns="", headings=(),
    )

    assert "Lorem ipsum" not in text
    assert "Fruehstuecksbuffet" in text


# ---------------------------------------------------------------------------
# detect_junk — one case per live site that motivated it
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("text,reason", [
    ("TITLE: Diese Domain steht zum Verkauf", "parked"),
    ("META: This domain is for sale", "parked"),
    ("TITLE: Webseite im Aufbau", "parked"),
    ("TITLE: Attention Required! | Cloudflare", "blocked"),
    ("LEISTUNGEN: Bitte aktivieren Sie JavaScript, um fortzufahren", "blocked"),
    ("LEISTUNGEN: A PHP Error was encountered Severity 8192", "error_dump"),
    ("LEISTUNGEN: Backtrace: File /home/sites/web/index.php", "error_dump"),
    # One site shipped its whole homepage as a PHP notice rendered
    # with a space before the colon, and came out ok.
    ("HOME: Fatal error : Array and string offset access syntax with "
     "curly braces is no longer supported", "error_dump"),
    ("LEISTUNGEN: Traceback (most recent call last)", "error_dump"),
    ("H1-H3: {{ item.name }} | {{ item.kommuneName }}", "unrendered_template"),
    ("LEISTUNGEN: Willkommen ${company.name}", "unrendered_template"),
])
def test_detects_each_junk_shape(text: str, reason: str) -> None:
    assert detect_junk(text) == reason


def test_detects_a_consent_banner_standing_in_for_the_site() -> None:
    """A municipal site whose banner blocks the page: 144 lines of DSGVO text.

    Detected by density, not by a single phrase. Measured across live sites,
    the consent document hit 9 markers while eight genuine business pages hit
    zero, so the 3-marker threshold has a wide margin on both sides.
    """
    text = (
        "LEISTUNGEN: Im Folgenden wird die nach Art. 6 I 1 DSGVO geforderte "
        "Rechtsgrundlage dargestellt. / Die Aufbewahrungsfrist ist die "
        "Zeitspanne, in der personenbezogene Daten gespeichert werden. / "
        "Eine Einwilligung gilt nur fuer diesen Dienst."
    )

    assert detect_junk(text) == "consent_banner"


def test_a_thorough_impressum_is_not_a_consent_banner() -> None:
    """Regression from a live run: two real companies were being thrown out.

    A brewery with an excellent product description and a bakery with eighteen
    branches both hit three markers — because every thorough German Impressum
    says "Einwilligung" and "personenbezogene Daten". Presence was the wrong
    test; what separates a banner that replaced the page from a page that
    merely mentions privacy is how much of the document it occupies.
    """
    text = (
        "TITLE: Brauhaus Musterdorf\n"
        "HOME: Wir sind eine regionale inhabergefuehrte Brauerei mit grosser "
        "Tradition. / Musterdorfer Pils, Bock Dunkel und Doppelcaramel. / "
        "Lohnabfuellung fuer Partner im In- und Ausland. / Spezial- und "
        "Craftbiere sowie Bioprodukte in unserer zertifizierten Brauerei. / "
        "Glühmalz ist der einzige gebraute Gluehwein der Welt.\n"
        "IMPRESSUM: Brauhaus Musterdorf GmbH, HRB 12345. / Die Einwilligung "
        "zur Verarbeitung personenbezogener Daten koennen Sie widerrufen. / "
        "Unsere Datenschutzerklaerung finden Sie hier."
    )

    assert detect_junk(text) == ""


MUSTERHEIM_BANNER = (
    "Diese Technologien ermoeglichen es uns, die Nutzung der Website zu "
    "analysieren. / Dies ist ein Webanalysedienst. / Google Ireland Limited / "
    "Diese Liste stellt die Zwecke der Datenerhebung dar. Eine Einwilligung "
    "gilt nur fuer die angegebenen Zwecke. / Bitte beachten Sie, dass bei "
    "Ihrer Einwilligung zu einem Dienst auch das Laden externer Medien sowie "
    "die Weitergabe personenbezogener Daten erlaubt wird. / Cookies "
    "akzeptieren / Pixel-Tag / Rechtsgrundlage nach Art. 6 DSGVO. / Die "
    "Aufbewahrungsfrist ist die Zeitspanne der Speicherung. / Zu diesem "
    "Dienst gehoeren die folgenden Datenschutzerklaerung-Angaben."
)


def test_a_banner_that_occupies_the_document_is_still_caught() -> None:
    """gemeinde-beispiel.example, the municipality the detector was built for.

    Its cookie dialog blocks the page, so the crawler reached the banner and
    nothing else: the same consent text came back as *both* the homepage and
    the services page, and only the navigation headings survived. That is what
    separates it from the six real companies whose privacy page merely landed
    in one section — measured over the cache, 0.226 of its units are consent
    text and 0.211 still are once the heaviest section is dropped, against
    0.138 for the worst false positive.
    """
    text = (
        "TITLE: Startseite\n"
        "H1-H3: Startseite: Stadt Musterheim | Seitenbereiche | Neuigkeiten "
        "| Veranstaltungen | Kontaktdaten | Rundwanderwege | Bauplaetze\n"
        f"LEISTUNGEN: {MUSTERHEIM_BANNER}\n"
        f"HOME: {MUSTERHEIM_BANNER}"
    )

    assert detect_junk(text) == "consent_banner"


def test_a_privacy_page_picked_up_as_the_homepage_is_not_a_banner() -> None:
    """elektro-beispiel.example, an electrical contractor in Musterstadt.

    Link discovery resolved its homepage to the Impressum/Datenschutz page, so
    consent vocabulary genuinely dominates the HOME section — five distinct
    markers over ten units. The rest of the document is a full trade listing,
    and the document scored 898 when it was being thrown away. Dropping the
    section that carries the privacy text leaves 0.093 consent share, well
    under the bar the municipality above clears at 0.211.
    """
    text = (
        "TITLE: Mustermanns Elektrotechnik GmbH | space for you\n"
        "H1-H3: hoechste praezision | elektroinstallation | netzwerktechnik "
        "| gebaeudesteuerung | b2b-dienstleistungen | klima- und "
        "heizungstechnik | lichtmomente | rueckzugsorte | entertainment "
        "| wir suchen elektroniker fuer energie- und gebaeudetechnik "
        "| kontakt | Impressum | Datenschutzerklaerung\n"
        "HOME: Impressum / Angaben gemaess Paragraph 5 DDG / Mustermanns "
        "Elektrotechnik GmbH / Obere Mustergasse 2 / 12345 Musterstadt / Vertreten "
        "durch den Geschaeftsfuehrer / Registergericht Amtsgericht Musterstadt / "
        "Datenschutzerklaerung / Verantwortlicher fuer die Datenverarbeitung "
        "im Sinne der Datenschutz-Grundverordnung DSGVO ist die Mustermanns "
        "Elektrotechnik GmbH. / Wir verarbeiten personenbezogene Daten "
        "ausschliesslich im Rahmen der geltenden gesetzlichen Bestimmungen. / "
        "Rechtsgrundlage der Verarbeitung ist Ihre Einwilligung. / Die "
        "Aufbewahrungsfrist richtet sich nach den gesetzlichen Fristen. / "
        "Erhebung und Speicherung beim Besuch der Website / Kontaktaufnahme "
        "per E-Mail, Telefon oder Kontaktformular / Google Fonts / Google "
        "Maps / Cookies / Empfaenger / Speicherdauer / Ihre Rechte / "
        "Widerspruchsrecht / SSL- bzw. TLS-Verschluesselung"
    )

    assert detect_junk(text) == ""


def test_a_guesthouses_privacy_page_is_not_a_banner() -> None:
    """gaestehaus-musterau.example, a pension on the island of Musterau, scored 798.

    Same shape as the contractor above and the reason the rule needed a third
    condition rather than a bigger number: at 0.245 its whole-document consent
    share is *higher* than the municipality's 0.226. Only the off-section
    share tells them apart, and this one is 0.000 — every consent unit sits in
    the single section that swallowed the privacy page.
    """
    text = (
        "TITLE: Pension Musterhof | Musterau\n"
        "META: Pension Musterhof auf der Insel Musterau im Mustersee. "
        "Geniessen Sie Ihren Urlaub in unseren modern ausgestatteten Zimmern.\n"
        "H1-H3: Ihr Zuhause fuer unterwegs | Unsere Pension | Ausstattung "
        "| Ihre Pension auf der Insel Musterau | Preise | Kontakt\n"
        "HOME: Verantwortliche Stelle im Sinne der Datenschutzgesetze, "
        "insbesondere der EU-Datenschutzgrundverordnung DSGVO / Ihre "
        "Betroffenenrechte / Auskunft ueber Ihre bei uns gespeicherten Daten "
        "/ Berichtigung unrichtiger personenbezogener Daten / Loeschung Ihrer "
        "bei uns gespeicherten Daten / Einschraenkung der Datenverarbeitung / "
        "Sofern Sie uns eine Einwilligung erteilt haben, koennen Sie diese "
        "jederzeit widerrufen. / Rechtsgrundlage der Verarbeitung / Die "
        "Aufbewahrungsfrist ergibt sich aus gesetzlichen Pflichten. / "
        "Datenschutzerklaerung / Beschwerde bei der Aufsichtsbehoerde"
    )

    assert detect_junk(text) == ""


# ---------------------------------------------------------------------------
# Dominance: a marker has to characterise the document, not just appear in it
#
# Each case below is one of the twelve real companies an audit of all 1,815
# cached documents found the presence test was deleting. Measured over that
# cache, per heading-level unit, the marker share of a real company caught this
# way never exceeded 0.091 while genuine junk never fell below 0.200.
# ---------------------------------------------------------------------------

def test_a_pharmacy_is_not_a_bot_wall() -> None:
    """stadt-apotheke.example, a Stadt-Apotheke in Musterstadt, scored 440.

    Thrown out for one heading — "Sie haben kein Javascript aktiviert" — while
    the rest of the document was an unusually complete service catalogue. Its
    blockwall share is 0.010.
    """
    text = (
        "TITLE: Stadt-Apotheke\n"
        "META: Ihre Stadt-Apotheke. Musterweg 13, 12345 Musterstadt.\n"
        "H1-H3: Bitte aktivieren Sie Javascript und laden Sie die Seite neu. "
        "| Willkommen in Ihrer Apotheke | Aktuelles und Aktionen "
        "| Venenfachcenter | Gesundheitsnews | Unsere Serviceleistungen\n"
        "LEISTUNGEN: Beratung und Information / Arzneimittelfragen / Allergie "
        "/ Allgemeine Gesundheitsberatung / Asthma / Babypflege und "
        "-ernaehrung / Bluthochdruck / Cholesterin / Dermo-Kosmetik / "
        "Diabetes / Ernaehrung bei bestimmten Erkrankungen / "
        "Fernreise-Impfberatung / Hausmittel-Beratung / Heilpflanzen / "
        "Homoeopathie / Impfberatung / Inkontinenzberatung / Kinderwunsch"
    )

    assert detect_junk(text) == ""


# The Overture pilot (2026-10-11): five pages without a business reached the
# judge and were given a code. Texts shortened from the cached documents.

def test_a_german_browser_check_is_blocked() -> None:
    """shop-beispiel.example, score 28."""
    text = (
        "TITLE: Sicherheitspruefung\n"
        "H1-H3: Kurze Sicherheitsprüfung\n"
        "HOME: Wir prüfen kurz Ihren Browser, um die Website vor "
        "automatisierten Zugriffen zu schützen."
    )

    assert detect_junk(text) == "blocked"


def test_an_anubis_wall_is_blocked_despite_its_score() -> None:
    """kanzlei-beispiel.example scored 189 on Anubis's proof-of-work explanation.

    Above _MAX_JUNK_SCORE, so only the title saying it is the wall decides.
    """
    text = (
        "TITLE: Making sure you're not a bot!\n"
        "H1-H3: Making sure you're not a bot!\n"
        "HOME: Making sure you're not a bot! / Loading... / You are seeing "
        "this because the administrator of this website has set up Anubis to "
        "protect the server against the scourge of AI companies aggressively "
        "scraping websites. This can and does cause downtime for the "
        "websites, which makes their resources inaccessible for everyone. / "
        "Anubis is a compromise. Anubis uses a Proof-of-Work scheme in the "
        "vein of Hashcash, a proposed proof-of-work scheme for reducing email "
        "spam. The idea is that at individual scales the additional load is "
        "ignorable, but at mass scraper levels it adds up and makes scraping "
        "much more expensive. / Ultimately, this is a placeholder solution "
        "so that more time can be spent on fingerprinting and identifying "
        "headless browsers (EG: via how they do font rendering) so that the "
        "challenge proof of work page doesn't need to be presented to users "
        "that are much more likely to be legitimate. / Please note that "
        "Anubis requires the use of modern JavaScript features that plugins "
        "like JShelter will disable. Please disable JShelter or other such "
        "plugins for this domain."
    )

    assert signal_score(text) > 150
    assert detect_junk(text, signal_score(text)) == "blocked"


def test_an_expired_strato_contract_is_parked() -> None:
    """beratung-beispiel.example: STRATO's notice in eight languages, score 108."""
    text = (
        "TITLE: STRATO - Domain not available\n"
        "HOME: English / This website is currently not available. Please try "
        "again later. Thank you. / Deutsch / Diese Internetpräsenz ist zur "
        "Zeit nicht erreichbar. Besuchen Sie diese Seite zu einem späteren "
        "Zeitpunkt noch einmal. Vielen Dank. / Español / Esta página web no "
        "se encuentra disponible en estos momentos. / Nederlands / Deze "
        "pagina is op het moment niet bereikbaar."
    )

    assert detect_junk(text) == "parked"


def test_a_domain_parking_template_is_parked() -> None:
    """seminare-beispiel.example: the KV-GmbH template, score 125."""
    text = (
        "TITLE: seminare-beispiel.example - Weiterbildung, Fortbildung, Kurse, Workshops\n"
        "H1-H3: Domain seminare-beispiel.example kaufen? | Ähnliche Suchbegriffe für "
        "Seminarbeispiel | Produkte zum Begriff Seminarbeispiel:\n"
        "HOME: Domain seminare-beispiel.example kaufen? / Wir ziehen mit dem Projekt "
        "seminare-beispiel.example um. / Sind Sie am Kauf der Domain seminare-beispiel.example "
        "interessiert? / Ähnliche Suchbegriffe für Seminarbeispiel / Top-Angebote"
    )

    assert detect_junk(text) == "parked"


def test_a_firm_that_is_briefly_unreachable_by_phone_is_not_parked() -> None:
    """One sentence among real content must not delete the company."""
    text = (
        "TITLE: Müller Steuerberatung Musterstadt\n"
        "H1-H3: Steuerberatung | Lohnbuchhaltung | Jahresabschluss\n"
        "HOME: Wir beraten Unternehmen und Privatpersonen in allen "
        "steuerlichen Fragen. / Lohn- und Finanzbuchhaltung für "
        "Handwerksbetriebe. / Jahresabschlüsse und Steuererklärungen. / "
        "Unser Büro ist zur Zeit nicht erreichbar, bitte nutzen Sie das "
        "Kontaktformular. / Existenzgründungsberatung. / Erbschaftsteuer."
    )

    assert detect_junk(text, signal_score(text)) == ""


def test_a_redirect_to_a_domain_marketplace_is_junk() -> None:
    """schlafplatz-beispiel.example landed on a sales form scoring 549."""
    doc = assemble_document(
        website="schlafplatz-beispiel.example",
        final_url="https://ts.domainname.de/schlafplatz-beispiel.example",
        structure=REAL_STRUCTURE,
        home_text=REAL_HOME_TEXT,
        sections={},
    )

    assert doc.status == STATUS_JUNK


def test_a_marketplace_name_inside_another_host_is_not_a_redirect() -> None:
    from enrichment.site_extractor.assemble import parked_by_redirect

    assert parked_by_redirect("https://sedo.com/search?q=x")
    assert parked_by_redirect("https://ts.domainname.de/x.de")
    assert not parked_by_redirect("https://www.mydomainname.de/")
    assert not parked_by_redirect("https://brandts-elektro.example/")
    assert not parked_by_redirect("")


def test_a_doener_shop_is_not_a_bot_wall() -> None:
    """eckgrill.example: a JavaScript notice above a real menu and Impressum."""
    text = (
        "TITLE: ECK GRILL - Kebap & Pizza and more\n"
        "H1-H3: ECK GRILL | Kebap & Pizza and more | Speisekarte 2024\n"
        "HOME: JAVASCRIPT IS DISABLED. Please enable JavaScript on your "
        "browser to best view this site. / ECK GRILL / Kebap & Pizza and "
        "more / Startseite / Hier finden Sie uns / Speisekarte 2024 / "
        "Angaben gemaess Paragraph 5 TMG / Eck Grill Kebap & Pizza / "
        "Max Muster / Musterstr. 18 / 12345 Musterdorf / Telefon 01234 567 89"
    )

    assert detect_junk(text) == ""


def test_a_cinema_listing_coming_soon_films_is_not_parked() -> None:
    """kino-beispiel.example, a Kulturpalast cinema, scored 240.

    "Coming Soon" is a listing heading here, not a placeholder for a site that
    does not exist yet. Parked share 0.051.
    """
    text = (
        "TITLE: Lumen Kulturpalast\n"
        "META: Der Lumen Kulturpalast bietet ein CrossOver Kinoprogramm an und "
        "zeigt Familien-, Kinder- und Unterhaltungskino sowie Arthouse und "
        "Programmkinofilme. Ebenso veranstalten wir Konzerte, Kabarett, "
        "Lesungen und Reisevortraege.\n"
        "H1-H3: Highlights | Specials | Premieres | Did you know?\n"
        "HOME: Home / Program / Specials / Deals / Gift Cards / News / Info / "
        "In Cinema / Coming Soon / Highlights / Muster Poetry Slam / Special "
        "Event / To the screenings / Newsletter / Zur Anmeldung"
    )

    assert detect_junk(text) == ""


def test_an_ems_studio_chain_with_one_new_location_is_not_parked() -> None:
    """ems-studio.example/standorte/, an EMS studio chain, scored 820.

    One of its locations was listed as "coming soon"; the other units describe
    the training in detail. Parked share 0.030.
    """
    text = (
        "TITLE: Standorte Archiv - tenless\n"
        "H1-H3: EMS Training in der Naehe | tenless Probetraining\n"
        "HOME: Muster-Region / coming soon / Finde dein EMS Studio in der "
        "Naehe und starte dein effektives Training fuer Fitness, Muskelaufbau, "
        "Abnehmen und Gesundheit. / Beim EMS Training werden alle grossen "
        "Muskelgruppen gleichzeitig aktiviert. / Dein EMS Personal Training "
        "wird individuell auf dein Fitnesslevel abgestimmt. / Unsere Trainer "
        "begleiten dich bei jeder Einheit. / EMS Training staerkt gezielt "
        "deine Muskulatur und unterstuetzt deine Rueckengesundheit."
    )

    assert detect_junk(text) == ""


def test_a_bot_wall_with_nothing_behind_it_is_still_blocked() -> None:
    """The other side of the same threshold: six live sites looked like this.

    Marker share 0.200 and a signal score of 20 — a document with nothing in
    it but the challenge page.
    """
    text = (
        "TITLE: Wird geladen...\n"
        "H1-H3: Sicherheitsprüfung\n"
        "HOME: JavaScript ist erforderlich. Bitte aktivieren Sie JavaScript "
        "in Ihrem Browser. / Sicherheitspruefung / Einen Moment bitte..."
    )

    assert detect_junk(text) == "blocked"


def test_a_high_score_is_evidence_against_a_bot_wall() -> None:
    """A parked domain or a bot wall is a page with nothing else on it.

    Every genuine parked/blocked document in the cache scored 107 or less. A
    document that clears the share test but carries a whole site's worth of
    words is not a wall, whatever phrase it happens to contain.
    """
    wall = "Bitte aktivieren Sie JavaScript um fortzufahren"
    real = " / ".join(
        f"Wir fertigen Bauteil {n} aus Edelstahl nach Zeichnung "
        f"und liefern es montagefertig aus" for n in range(30)
    )
    text = f"TITLE: Dreherei\nH1-H3: {wall} | {wall}\nHOME: {real}"

    assert signal_score(text) > 150
    assert detect_junk(text) == ""


def test_an_error_dump_is_judged_without_a_score_ceiling() -> None:
    """Volume is this family's failure mode, so it cannot be evidence against.

    The Fahrradhostel the detector was written for shipped 1,304 words of PHP
    backtraces; ranked by length it would have led the classification queue.
    """
    text = "\n".join(
        f"LEISTUNGEN: A PHP Error was encountered in file number {n}"
        for n in range(40)
    )

    assert signal_score(text) > 150
    assert detect_junk(text) == "error_dump"


def test_a_hotel_with_one_leaked_template_expression_is_not_junk() -> None:
    """hotelkette.example Vienna House Bad Musterbrunn, the worst false positive.

    A 1,910-word document deleted for a single ``${ratingCount}`` inside one
    heading. Placeholder share 0.007.
    """
    text = (
        "TITLE: Vienna House Easy by Wyndham Bad Musterbrunn | Hotels DE 12345\n"
        "H1-H3: Vienna House Easy by Wyndham Bad Musterbrunn | Vorhandene "
        "Hotelausstattung | Erholung in Bad Musterbrunn | Ruhiges, zentrales "
        "Hotel nahe Muster Therme und Kurhaus | Ausgewaehlte Zimmer und "
        "Preise | ZIMMER UND SUITEN | Fotos | Berichte und Auszeichnungen "
        "| Guest Reviews(${ratingCount} Rezensionen) | Einrichtungen\n"
        "HOME: Von Firmenermaessigungen bis zu spannenden zeitlich begrenzten "
        "Angeboten brauchen Sie nicht mehr nach den besten Reiseangeboten der "
        "Saison zu suchen. / Tailored business solutions, dedicated support "
        "and sought-after locations help fuel your success. / With thousands "
        "of hotels across 20+ brands ranging from value to upscale."
    )

    assert detect_junk(text) == ""


def test_a_gym_with_two_unrendered_widgets_is_not_junk() -> None:
    """fitnesskette.example/clubs/beispielhausen, an EGYM centre, scored 1,240.

    Its live occupancy widget and one carousel title never rendered. That is
    two units in ninety-eight — placeholder share 0.020 — while the club's
    opening hours, tariffs, training areas and location are all present.
    """
    text = (
        "TITLE: Fitnessstudio Beispielhausen | Fitness First\n"
        "META: Dein Fitness First Club in Beispielhausen ist offizielles EGYM "
        "Trainings- und Gesundheitszentrum.\n"
        "H1-H3: Beispielhausen | Highlights des Clubs | {{ title }} | Waehle deinen "
        "Tarif | DEINE TRAINING-AREAS | BOOTY ZONE | EGYM | RECOVERY "
        "| PERFORMANCE | FUNCTIONAL | UEBERZEUGE DICH BEI EINEM PROBETRAINING\n"
        "HOME: Montag 6:00 - 23:00 / Samstag 9:00 - 20:00 / Live "
        "Club-Auslastung Aktuelle Auslastung {{ currentOcuppancy }} / Am "
        "Musterweg 27, 12345 Beispielhausen / Training in ueber 200 Studios / "
        "Jederzeit bis zu 12 Wochen kostenlose Vertragspause moeglich / "
        "Melde dich fuer ein exklusives Probetraining an und teste alle "
        "Trainings- und Wellness-Angebote kostenlos."
    )

    assert detect_junk(text) == ""


def test_a_bakery_shop_with_mustache_tags_is_not_junk() -> None:
    """baeckerei-konditorei.example, a village bakery and confectioner, scored 448.

    The closest false positive to the placeholder threshold at 0.133, against
    0.200 for the one document that is genuinely template markup. Its webshop
    navigation names the whole product range.
    """
    tags = " / ".join(["{{#title}}", "{{.}}", "{{/title}}", "{{#content}}",
                       "{{/content}}", "{{#showButtons}}", "{{/showButtons}}",
                       "{{items.src}}"])
    text = (
        "TITLE: KORN & KRUME - Musterdorf\n"
        "META: Spezialitaeten aus Urgetreide - Kramerladen, Backstube, "
        "Konditorei, Cafe - Nudeln, Brot, Backmischungen, Mehle in Bio "
        "Qualitaet aus Bayern\n"
        f"HOME: {tags} / zum Runterloan / Sprache auswaehlen / Deutsch / "
        "English / Login / E-Mail / Passwort / kostenloser Versand ab 50 Euro "
        "/ innerhalb Deutschlands / Ihr Warenkorb / 0,00 EUR / Sie haben noch "
        "keine Artikel in Ihrem Warenkorb. / NUDELN / NUDELN anzeigen / "
        "Spirelli / Bandnudeln / Spezial-Nudeln / Vorteils-Pack / BROT "
        "BACKERL / BROT BACKERL anzeigen / Einkorn-Brot / Emmer-Brot / "
        "Kamut-Brot / Ur-Dinkel-Brot / Waldstauden-Roggen-Brot / Mehlfreie "
        "Brote / MEHLE / MEHLE anzeigen / Einkorn-Mehl / Emmer-Mehl / "
        "Dinkel-Mehl / Waldstauden-Mehl / Roggen-Mehl / PACKERL / PACKERL "
        "anzeigen / Urkorn Mix-Pak / Backmischungen / Kramerladen / "
        "Backstube / Konditorei / Cafe Muster / Zum Korb / Korb-Beck / "
        "Baeckerei Muster / Urgetreide Baeckerei / Urkorn Baeckerei / "
        "Bio-Zertifizierung durch OekoP Zertifizierungs GmbH / DE-OEKO-037 / "
        "Max Beispiel und Erika Muster GbR / Marktplatz 1 / "
        "12345 Musterdorf / Umsatzsteuer-ID gemaess Paragraph 27a UStG"
    )

    assert detect_junk(text) == ""


def test_a_navigation_eaten_by_a_template_is_still_junk() -> None:
    """tischlerei-nord.example: the domain is hijacked and serves gambling spam.

    Eleven distinct template expressions stand where the navigation should be
    — placeholder share 0.204, the only document in 1,815 above 0.133. Note
    that per *segment* the same document measures 0.036, because render_text
    joins all headings onto one line; this is the case text_units exists for.
    """
    leaked = " | ".join([
        "{{upgrade.title}}", "{{offerFinance.title}}", "{{galaxyForever.title}}",
        "{{tradeIn.title}}", "{{assuredBuyBack.title}}",
        "{{newAssuredBuyBack.title}}", "{{warranty.title}}",
        "{{warrantyVd.title}}", "{{delivery.headline}}",
        "{{tariffOption.headline}}", "{{embedAddon.title}}",
    ])
    text = (
        "TITLE: KANGTOTO : Situs JACKPOT Slot88 Resmi\n"
        f"H1-H3: Dapatkan gratis hadiah | Sound devices | {leaked} "
        "| Pilih warna Anda | Jenis bezel | Dealer stock quantity\n"
        "HOME: KANGTOTO menghadirkan halaman SLOT88 dengan konsep yang "
        "ringan, responsif, dan mudah dinavigasi."
    )

    assert detect_junk(text) == "unrendered_template"


def test_a_passing_mention_of_datenschutz_is_not_a_consent_banner() -> None:
    text = (
        "TITLE: Brandts Elektrotechnik GmbH\n"
        "LEISTUNGEN: Photovoltaik und Ladeinfrastruktur. "
        "Unsere Datenschutzerklaerung finden Sie im Menue."
    )

    assert detect_junk(text) == ""


def test_repetition_alone_is_not_a_junk_verdict() -> None:
    """Measured over 1,000 live sites, that verdict only cost us real companies.

    It rejected 26 documents, every one a real business — a yacht harbour, a
    car dealership, three pharmacies, a hotel — with a median signal score of
    768, and caught nothing the marker detectors missed. Their unique-segment
    ratios sat at 0.54 where genuine junk sits at 0.13-0.20. Repetition is
    handled by the score instead: signal_score counts a repeated segment once,
    so such a page ranks low without being thrown away.
    """
    text = "\n".join(
        ["LEISTUNGEN: Die Suche konnte nicht ausgeführt werden."] * 8
    )

    assert detect_junk(text) == ""
    assert signal_score(text) == 7


def test_text_units_splits_the_heading_line() -> None:
    """Dominance is measured per heading, not per rendered line.

    render_text joins every heading onto one ``H1-H3`` line, so a document
    whose navigation was entirely eaten by an unrendered template would
    otherwise measure as one damaged unit out of however many sections it has.
    """
    text = "TITLE: Musikschule\nH1-H3: Startseite | Angebote | Kontakt"

    assert text_units(text) == [
        "TITLE: Musikschule", "H1-H3: Startseite", "Angebote", "Kontakt",
    ]
    assert len(segments(text)) == 2


def test_a_real_document_is_not_junk() -> None:
    text = render_text(
        title="Brandts Elektrotechnik GmbH", meta="Photovoltaik in Musterstadt",
        home=REAL_HOME_TEXT,
        leistungen="", ueber_uns="Meisterbetrieb seit 1982",
        headings=("Elektrotechnik für Gewerbe",),
    )

    assert detect_junk(text) == ""


# ---------------------------------------------------------------------------
# hijacked — a domain taken over and serving gambling spam
#
# Left alone while it was one site in 1,815. It is now six, found across two
# independent samples, so the vocabulary is measurable: of 1,803 documents,
# four carry three or more distinct gambling terms and every one of them is a
# hijacked domain, while the two that carry exactly one are a hairdresser and
# a lasertag arena booking a "Slot". Nothing sits at two.
# ---------------------------------------------------------------------------

def test_a_hijacked_domain_serving_slot_spam_is_junk() -> None:
    """tischlerei-nord.example: Indonesian gambling spam under a German name."""
    text = (
        "TITLE: KANGTOTO : Situs JACKPOT Slot88 Resmi dengan Akses Slot Gacor\n"
        "HOME: KANGTOTO menghadirkan halaman SLOT88 dengan konsep yang ringan."
    )

    assert detect_junk(text) == "hijacked"


def test_a_hijacked_domain_writing_fluent_german_is_still_junk() -> None:
    """metallbau-sued.example now serves a casino affiliate page, in German.

    Two of the six hijacked domains read as native German, which is why the
    document's language is recorded but never used as a verdict.
    """
    text = (
        "TITLE: Top Casino Ohne OASIS 2026 - Serioese Anbieter\n"
        "META: Die besten Online Casinos im Check: Slots, Jackpots und "
        "Freispiele fuer deutsche Spieler."
    )

    assert detect_junk(text) == "hijacked"
    assert detect_language(text) == "de"


@pytest.mark.parametrize("text", [
    "TITLE: locken creation | Friseur in Musterstadt\n"
    "HOME: Buche deinen Slot online und komm entspannt vorbei.",
    "TITLE: Nova Lasertag Beispielstadt\n"
    "HOME: Freizeitsport, VR Escape Room und Games. Slot reservieren.",
])
def test_booking_a_slot_is_not_gambling(text: str) -> None:
    """The only two single-term matches in 1,803 documents, both real.

    Matching is bounded on the left for the same reason: "Terminslot" and
    "Zeitslot" were matching before, at a tax adviser and a district council.
    """
    assert detect_junk(text) == ""


def test_compound_words_ending_in_slot_do_not_match() -> None:
    text = (
        "TITLE: Steuerberater Manner\n"
        "HOME: Vereinbaren Sie einen Terminslot. Wir halten einen Zeitslot "
        "fuer Sie frei."
    )

    assert detect_junk(text) == ""


# ---------------------------------------------------------------------------
# detect_language — recorded, never used to judge
# ---------------------------------------------------------------------------

def test_the_language_is_recorded_for_the_consumer() -> None:
    """A WZ classifier handed Dutch text should know before it assigns a code."""
    german = "TITLE: Baeckerei Mueller\nHOME: Wir backen taeglich frisches Brot."

    assert detect_language(german) == "de"
    assert detect_language("") == ""


def test_a_foreign_language_is_not_a_junk_verdict() -> None:
    """motorherberg-beispiel.example is a Dutch motorcycle hostel on a .de domain, and real.

    Measured over 1,803 documents, 30 read as neither German nor English and
    almost all are genuine: this one, a French hotel, a Spanish jeweller, a
    Turkish parts maker, and a dozen misreadings of documents too short to
    classify — a two-word title came out Danish. Rejecting on language would
    have cost all of those and still missed the two hijacked domains above.
    """
    text = (
        "TITLE: Motorherberg de haven | Voor motorrijders en vrienden\n"
        "HOME: Reserveer een kamer in onze motorherberg vlak over de grens."
    )

    assert detect_language(text) != "de"
    assert detect_junk(text) == ""


# ---------------------------------------------------------------------------
# judge_status
# ---------------------------------------------------------------------------

def test_junk_is_judged_before_the_size_threshold() -> None:
    """Length is how junk presents itself, so the threshold must not run first.

    This document clears the word threshold comfortably and is still garbage.
    """
    text = "\n".join([
        f"LEISTUNGEN: A PHP Error was encountered in file number {n}" for n in range(40)
    ])
    config = ExtractConfig()

    assert signal_score(text) > config.signal_threshold_words
    assert judge_status(text, signal_score(text), config) == STATUS_JUNK


def test_empty_text_is_empty_not_junk() -> None:
    assert judge_status("", 0, ExtractConfig()) == STATUS_EMPTY


@pytest.mark.parametrize("text", [
    "TITLE: Plesk Obsidian 18.0.79",
    "TITLE: Redirecting...",
    "TITLE: Herzlich Willkommen!",
    "HOME: int(783280)",
    "TITLE: www.lieferando.de",
])
def test_text_that_carries_nothing_is_empty(text: str) -> None:
    """The whole sub-threshold population of the cache, verbatim.

    Every document in 1,815 scoring under the threshold is one of these: a
    control-panel version string, a redirect notice, a bare greeting, a PHP
    debug value or a delivery portal's domain. None of them places a company
    anywhere.
    """
    assert judge_status(text, signal_score(text), ExtractConfig()) == STATUS_EMPTY


@pytest.mark.parametrize("text", [
    "TITLE: Tanzschule Beispiel - Tanzkurse",
    "TITLE: Küchen Galerie Muster\nHOME: allmilmö;Musterstadt",
    "TITLE: vonM. Fashion Shoes & Bags",
    "TITLE: Ferienwohnung Niederrhein\nHOME: Ferienwohnung Niederrhein",
    "TITLE: Weinversand von Jacques’ Wein-Depot – Wein online bestellen",
    "TITLE: Probe CNC Drehtechnik – Präzisions-Drehteile nach Zeichnung",
    "TITLE: Café Beispiel | Café Musterstadt",
])
def test_a_title_that_names_a_trade_is_kept(text: str) -> None:
    """A title alone carries an industry code, and the old threshold ate 38.

    These are the thinnest survivors of the cache, from 5 words up. The
    threshold was 40, set when the only evidence was 30 sites and nothing had
    landed between 2 and 148; the cache fills that range with real companies —
    a dance school, a kitchen showroom, a shoe shop, a holiday flat, a wine
    merchant, a CNC turning shop, a café — that a word count cannot tell apart
    from the version strings above.
    """
    assert judge_status(text, signal_score(text), ExtractConfig()) == STATUS_OK


def test_a_substantial_clean_document_is_ok() -> None:
    text = render_text(
        title="Brandts Elektrotechnik GmbH", meta="Photovoltaik in Musterstadt",
        home=REAL_HOME_TEXT, leistungen="", ueber_uns="",
        headings=("Elektrotechnik für Gewerbe",),
    )

    assert judge_status(text, signal_score(text), ExtractConfig()) == STATUS_OK


# ---------------------------------------------------------------------------
# condense_impressum
# ---------------------------------------------------------------------------

def test_condense_keeps_the_facts_and_drops_the_boilerplate() -> None:
    impressum = (
        "Angaben gemäß § 5 TMG. Brandts Elektrotechnik GmbH, Musterweg 4, "
        "12345 Musterstadt. "
        + "Diese Datenschutzerklärung klärt Sie über die Verarbeitung auf. " * 40
        + "Handelsregister: HRB 12345, Registergericht Musterstadt. "
        + "Weitere unverbindliche Hinweise zur Nutzung dieser Website. " * 40
    )

    condensed = condense_impressum(impressum)

    assert "Brandts Elektrotechnik GmbH" in condensed
    assert "HRB 12345" in condensed
    assert len(condensed) < len(impressum) / 2


def test_condense_keeps_the_head_where_the_company_name_lives() -> None:
    """The provider line opens the page, ahead of every keyword."""
    impressum = "Anbieter: Tischlerei Mustermann e.K. " + "Blindtext. " * 200 + "HRB 999"

    assert "Tischlerei Mustermann" in condense_impressum(impressum)


def test_condense_truncates_a_page_without_anchors() -> None:
    text = "Nur belangloser Fließtext ohne jede Angabe. " * 100

    condensed = condense_impressum(text, max_chars=200)

    assert len(condensed) == 200


@pytest.mark.parametrize("text", ["", "Kurz und knapp."])
def test_condense_passes_short_text_through(text: str) -> None:
    assert condense_impressum(text) == text


# ---------------------------------------------------------------------------
# assemble_document
# ---------------------------------------------------------------------------

def test_assembles_a_complete_document() -> None:
    doc = assemble_document(
        website="brandts-elektro.example",
        final_url="https://www.brandts-elektro.example/",
        structure=REAL_STRUCTURE,
        home_text=REAL_HOME_TEXT,
        sections={
            "impressum": "Brandts Elektrotechnik GmbH, HRB 12345 Musterstadt",
            "leistungen": REAL_HOME_TEXT,
            "ueber_uns": "Meisterbetrieb seit 1982.",
        },
        pages_used=("https://www.brandts-elektro.example/", "…/impressum.html"),
    )

    assert doc.status == STATUS_OK
    assert doc.website == "brandts-elektro.example"
    assert doc.jsonld_types == ("Organization", "LocalBusiness")
    assert "LEISTUNGEN: " in doc.assembled_text
    assert doc.signal_score > 0
    assert len(doc.content_hash) == 64


def test_the_homepage_is_embedded_by_default() -> None:
    """Measured: 62 % of its vocabulary appears nowhere else in the document.

    Dropping it saves 670 tokens — about $21 across the whole corpus — and
    costs the words that name the trade, so the default is to keep it.
    """
    doc = assemble_document(
        website="x.de", final_url="https://x.de/", structure=REAL_STRUCTURE,
        home_text=REAL_HOME_TEXT,
        sections={"leistungen": "Kursbuchung erfolgt ueber einen Drittanbieter."},
    )

    assert "HOME: " in doc.assembled_text
    assert "Photovoltaikanlagen" in doc.assembled_text


def test_the_homepage_can_be_dropped_when_the_caller_asks() -> None:
    """Worth turning on only when a small embedding window makes truncation
    the bigger loss."""
    config = ExtractConfig(drop_home_when_covered=True)
    doc = assemble_document(
        website="x.de", final_url="https://x.de/", structure=REAL_STRUCTURE,
        home_text=REAL_HOME_TEXT,
        sections={"leistungen": "Kursbuchung erfolgt ueber einen Drittanbieter."},
        config=config,
    )

    assert "HOME: " not in doc.assembled_text
    assert "Photovoltaikanlagen" in doc.home


def test_the_homepage_stays_when_nothing_else_covers_the_site() -> None:
    """It is the only section present on every single site."""
    doc = assemble_document(
        website="x.de", final_url="https://x.de/", structure=REAL_STRUCTURE,
        home_text=REAL_HOME_TEXT, sections={},
    )

    assert "HOME: " in doc.assembled_text
    assert "Photovoltaikanlagen" in doc.assembled_text


def test_an_unchanged_site_hashes_the_same() -> None:
    kwargs = dict(
        website="x.de", final_url="https://x.de/", structure=REAL_STRUCTURE,
        home_text=REAL_HOME_TEXT, sections={"ueber_uns": "Seit 1982."},
    )

    first = assemble_document(**kwargs).content_hash
    assert first == assemble_document(**kwargs).content_hash


def test_a_changed_site_hashes_differently() -> None:
    first = assemble_document(
        website="x.de", final_url="https://x.de/", structure=REAL_STRUCTURE,
        home_text=REAL_HOME_TEXT, sections={},
    )
    second = assemble_document(
        website="x.de", final_url="https://x.de/", structure=REAL_STRUCTURE,
        home_text=REAL_HOME_TEXT + " Neu: Wärmepumpen.", sections={},
    )

    assert first.content_hash != second.content_hash


def test_a_junk_site_is_assembled_but_marked() -> None:
    """The document is still stored — knowing a site is junk is worth caching."""
    doc = assemble_document(
        website="fahrradhostel.example", final_url="https://fahrradhostel.example/",
        structure=PageStructure(title="Fahrradhostel"),
        home_text="\n".join(["A PHP Error was encountered Severity 8192"] * 60),
        sections={},
    )

    assert doc.status == STATUS_JUNK
    assert doc.assembled_text
    assert doc.content_hash


def test_a_dead_site_assembles_to_an_empty_document() -> None:
    doc = assemble_document(
        website="x.de", final_url="", structure=PageStructure(),
        home_text="", sections={},
    )

    assert doc.status == STATUS_EMPTY
    assert doc.assembled_text == ""
    assert doc.signal_score == 0
