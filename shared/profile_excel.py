#!/usr/bin/env python3
"""Profile settings <-> Excel round-trip.

Exports the flat, tabular settings of every profile into one .xlsx sheet
(one row per profile, one column per field) and imports the filled file
back, merging values into each profile's profile.json.

Scope covers flat fields (sender, SMTP/IMAP, campaign subject/terminlink,
Gemini key, app title), full template texts, and asset columns — the goal
is that ONE file can carry a profile's complete content:

- ``email_1/2``, ``letter_1/2``, ``contact_max``, ``address`` — the template TEXT lives
  directly in the cell (multiline OK) and is exported with the current
  content, making the .xlsx a full text snapshot. A cell ending in ".txt"
  is treated as a filesystem path instead; its content is read (UTF-8,
  cp1252 fallback) and imported. (contact_short/medium/long are legacy.)
- ``signature_html`` — raw HTML directly in the cell (no file), written to
  signature.html; exported with the current signature.
- ``pdf_blank_1`` / ``pdf_blank_2`` — import-only filesystem path; the PDF
  is copied into the profile as the blank letterhead (exported empty).
- ``signature_img_1/2/3`` — import-only path to an image (png/jpg/gif/webp)
  attached as signature image slot 1–3 (HTML references ``cid:sig_img_<n>``);
  editing/removal happens in the app's signature editor (exported empty).

Path sources may be moved/deleted after the import — everything is copied.
Cell content longer than the Excel limit (32767) is exported empty rather
than truncated. Logo and visually-tuned PDF margins are NOT part of the
round-trip; legacy footer.txt is excluded on purpose.

Import rules:
- Rows are matched to profiles by the ``profile`` column (directory name).
  Unknown names are skipped by default; with ``create_missing=True`` they are
  created via ProfileManager.create_profile (seeded from bundled templates)
  before the row values are applied. Use list_unknown_profiles() to let the
  user confirm creation first.
- An empty cell means "keep the current value" — never "clear it".
- ``id``, ``pdf_margins`` and any key outside COLUMNS are never touched.

openpyxl is imported lazily so the app can start without it installed.
"""

import logging
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional

from shared.lead_mode import LEAD_MODES

logger = logging.getLogger(__name__)

SHEET_NAME = "Profiles"
INSTRUCTIONS_SHEET_NAME = "Anleitung"
PROFILE_KEY_COLUMN = "profile"

# Column kinds drive coercion + validation on import
_KIND_STR = "str"
_KIND_INT = "int"
_KIND_EMAIL = "email"
_KIND_EMAIL_LIST = "email_list"  # stored as list, edited as comma-separated
# Cell must hold one of a fixed set of values (ColumnSpec.choices). A value
# outside the set is an ERROR, not a silent normalisation: it would otherwise
# switch a profile into another mode without anyone noticing.
_KIND_CHOICE = "choice"
# Cell holds a filesystem path; the file is COPIED into the profile directory
# at import time (source can be moved/deleted afterwards). Exported as an
# empty cell — the stored copy has no meaningful external path to show.
_KIND_FILE = "file"
# Template text: the cell holds either the template CONTENT itself (pasted
# directly, newlines preserved) or — if it ends in ".txt" — a filesystem
# path whose content is read (UTF-8, Windows-1252 fallback) and written
# into the profile. Exported with the CURRENT content, so the .xlsx is a
# complete text snapshot of every profile.
_KIND_TEXT_FILE = "text_file"
# Cell holds raw HTML pasted directly into the cell (no file involved);
# written to the profile as-is. Exported with the current signature HTML.
_KIND_HTML_RAW = "html_raw"

# Hard Excel limit per cell; longer content is exported as an empty cell
# (empty = "keep current" on reimport, so nothing is ever truncated).
_EXCEL_CELL_LIMIT = 32767
# Path to an image copied into a fixed signature-image slot (sig_image_<n>);
# the HTML references it as cid:sig_img_<n>. Managed/removed afterwards in
# the app's signature editor. Exported as an empty cell.
_KIND_IMAGE_FILE = "image_file"

# Mirrors shared.signature_builder._IMG_SUBTYPES
_SIG_IMAGE_EXTS = (".png", ".jpg", ".jpeg", ".gif", ".webp")

# Computed, never stored: a column the export fills in and the import ignores
# entirely. The inverse of _KIND_FILE, which the import reads and the export
# leaves empty. Here the value does not live in profile.json at all - it is
# what Amazon SES currently says about that profile's sender - so writing it
# back would be writing a verdict into a settings file.
_KIND_READONLY = "readonly"


@dataclass(frozen=True)
class ColumnSpec:
    """One exportable/importable profile.json field.

    Attributes:
        key: Excel header (dot notation, e.g. ``smtp.host``).
        section: profile.json section name, or None for top-level keys.
        field: Key inside the section (or top-level key).
        kind: Coercion/validation kind (str / int / email / email_list).
        label_de: German header comment shown in the exported file.
        choices: Accepted values for ``_KIND_CHOICE`` columns. Anything else
            is reported as a cell error and the profile keeps its value.
    """

    key: str
    section: Optional[str]
    field: str
    kind: str
    label_de: str
    choices: tuple = ()


COLUMNS: List[ColumnSpec] = [
    ColumnSpec("sender.name", "sender", "name", _KIND_STR, "Name der Kontaktperson"),
    ColumnSpec("sender.email", "sender", "email", _KIND_EMAIL, "E-Mail für Kontaktformulare"),
    ColumnSpec("sender.phone", "sender", "phone", _KIND_STR, "Telefonnummer"),
    ColumnSpec("sender.company", "sender", "company", _KIND_STR, "Firmenname"),
    ColumnSpec("sender.website", "sender", "website", _KIND_STR, "Webseite"),
    ColumnSpec("smtp.host", "smtp", "host", _KIND_STR, "SMTP-Server (Host)"),
    ColumnSpec("smtp.port", "smtp", "port", _KIND_INT, "SMTP-Port (587)"),
    ColumnSpec("smtp.imap_port", "smtp", "imap_port", _KIND_INT, "IMAP-Port (993)"),
    ColumnSpec("smtp.user", "smtp", "user", _KIND_STR, "Postfach-Login (= Mailbox-Adresse)"),
    ColumnSpec("smtp.password", "smtp", "password", _KIND_STR, "Postfach-Passwort"),
    ColumnSpec("smtp.from_email", "smtp", "from_email", _KIND_EMAIL, "Absenderadresse (pro Profil eindeutig!)"),
    ColumnSpec("smtp.from_name", "smtp", "from_name", _KIND_STR, "Absendername"),
    ColumnSpec("smtp.silent_bcc", "smtp", "silent_bcc", _KIND_EMAIL_LIST, "Stille BCC-Adressen (Komma-getrennt)"),
    ColumnSpec("smtp.imap_host", "smtp", "imap_host", _KIND_STR,
               "IMAP-Server des Antwort-Postfachs (leer = wie SMTP)"),
    ColumnSpec("smtp.imap_user", "smtp", "imap_user", _KIND_STR,
               "Login des Postfachs, in dem Antworten ankommen (leer = wie SMTP)"),
    ColumnSpec("smtp.imap_password", "smtp", "imap_password", _KIND_STR,
               "Passwort des Antwort-Postfachs (leer = wie SMTP)"),
    ColumnSpec("campaign.email_subject", "campaign", "email_subject", _KIND_STR, "E-Mail-Betreff"),
    ColumnSpec("campaign.terminlink", "campaign", "terminlink", _KIND_STR, "Terminlink (Calendly)"),
    ColumnSpec("campaign.lead_mode", "campaign", "lead_mode", _KIND_CHOICE,
               "Kampagnen-Modus: website = wie bisher (Webseite nötig, "
               "KI-Text und Kontaktformulare an) | email_only = reiner "
               "E-Mail-Versand (keine Webseite nötig, KEIN KI-Text, keine "
               "Kontaktformulare)",
               choices=LEAD_MODES),
    ColumnSpec("gemini_api_key", None, "gemini_api_key", _KIND_STR, "Gemini API-Schlüssel"),
    ColumnSpec("app_title", None, "app_title", _KIND_STR, "App-Fenstertitel"),
    ColumnSpec("pdf_blank_1", None, "pdf_blank_1", _KIND_FILE,
               "Pfad zur PDF-Blanko-Vorlage Seite 1 — Datei wird beim Import "
               "ins Profil KOPIERT (Quelle darf danach verschoben werden)"),
    ColumnSpec("pdf_blank_2", None, "pdf_blank_2", _KIND_FILE,
               "Pfad zur PDF-Blanko-Vorlage Seite 2+ — Datei wird beim Import "
               "ins Profil KOPIERT (Quelle darf danach verschoben werden)"),
    ColumnSpec("email_1", None, "email_1.txt", _KIND_TEXT_FILE,
               "E-Mail-Vorlage 1: Text DIREKT einfügen (Doppelklick in die "
               "Zelle, dann einfügen) ODER Pfad zu einer .txt-Datei"),
    ColumnSpec("email_2", None, "email_2.txt", _KIND_TEXT_FILE,
               "E-Mail-Vorlage 2: Text DIREKT einfügen (Doppelklick in die "
               "Zelle, dann einfügen) ODER Pfad zu einer .txt-Datei"),
    ColumnSpec("letter_1", None, "letter_1.txt", _KIND_TEXT_FILE,
               "Brief-Vorlage 1: Text DIREKT einfügen (Doppelklick in die "
               "Zelle, dann einfügen) ODER Pfad zu einer .txt-Datei"),
    ColumnSpec("letter_2", None, "letter_2.txt", _KIND_TEXT_FILE,
               "Brief-Vorlage 2: Text DIREKT einfügen (Doppelklick in die "
               "Zelle, dann einfügen) ODER Pfad zu einer .txt-Datei"),
    # Only contact_max is exposed — it is the only contact template the
    # generators use; contact_short/medium/long are legacy and unused.
    ColumnSpec("contact_max", None, "contact_max.txt", _KIND_TEXT_FILE,
               "Kontaktformular-Vorlage: Text DIREKT einfügen (Doppelklick "
               "in die Zelle, dann einfügen) ODER Pfad zu einer .txt-Datei"),
    ColumnSpec("address", None, "address.txt", _KIND_TEXT_FILE,
               "Adressblock (Empfängerzeilen im Brief): Text DIREKT einfügen "
               "(Doppelklick in die Zelle, dann einfügen) ODER Pfad zu einer "
               ".txt-Datei. Platzhalter sind optional — fester Text wie "
               "»Marketing Team« ist erlaubt"),
    ColumnSpec("signature_html", None, "signature.html", _KIND_HTML_RAW,
               "HTML-Signatur — rohen HTML-Code DIREKT in die Zelle einfügen "
               "(kein Dateipfad; Zeilenumbrüche nicht nötig)"),
    ColumnSpec("signature_img_1", None, "1", _KIND_IMAGE_FILE,
               "Pfad zu Signatur-Bild 1 (png/jpg/gif/webp) — im HTML als "
               "cid:sig_img_1 referenzieren; Ändern/Löschen im Signatur-Editor"),
    ColumnSpec("signature_img_2", None, "2", _KIND_IMAGE_FILE,
               "Pfad zu Signatur-Bild 2 (png/jpg/gif/webp) — im HTML als "
               "cid:sig_img_2 referenzieren; Ändern/Löschen im Signatur-Editor"),
    ColumnSpec("signature_img_3", None, "3", _KIND_IMAGE_FILE,
               "Pfad zu Signatur-Bild 3 (png/jpg/gif/webp) — im HTML als "
               "cid:sig_img_3 referenzieren; Ändern/Löschen im Signatur-Editor"),
    ColumnSpec("ses_status", None, "ses_status", _KIND_READONLY,
               "NUR LESEN — wird beim Import ignoriert. Was Amazon SES zu "
               "dieser Absenderadresse sagt: verifiziert, ausstehend, "
               "gesperrt, fehlt. Leer, wenn SES nicht abgefragt wurde"),
]


@dataclass
class ImportReport:
    """Outcome of an Excel import run.

    Attributes:
        updated: Profile names with at least one changed field.
        unchanged: Matched profile names where nothing differed.
        created: Profile names auto-created because of ``create_missing=True``.
        skipped_unknown: Row values in the profile column with no matching profile.
        warnings: Human-readable validation warnings (import still applied).
        errors: Per-cell coercion errors (those fields were skipped).
    """

    updated: List[str] = field(default_factory=list)
    unchanged: List[str] = field(default_factory=list)
    created: List[str] = field(default_factory=list)
    skipped_unknown: List[str] = field(default_factory=list)
    warnings: List[str] = field(default_factory=list)
    errors: List[str] = field(default_factory=list)


# =============================================================================
# EXPORT
# =============================================================================

# German how-to shown on the first sheet of every exported file. Each entry is
# (style, text); "" is a spacer row. Kept here so the wording lives next to the
# column specs it describes.
_INSTRUCTIONS: List[tuple] = [
    ("title", "Lead Campaign Platform – Profile importieren/exportieren"),
    ("", ""),
    ("body", "Diese Datei enthält alle Profile (Tabelle »Profiles«). "
             "Exportieren = aktueller Stand, Importieren = Änderungen zurück "
             "in die App."),
    ("body", "Beim Import werden Zeilen über die Spalte »profile« (Profilname) "
             "zugeordnet. Diesen Namen NICHT ändern."),
    ("", ""),
    ("heading", "Grundregeln"),
    ("body", "• Leere Zelle = Wert bleibt unverändert (nichts wird gelöscht)."),
    ("body", "• Ein neuer Profilname in Spalte »profile« legt beim Import ein "
             "neues Profil an (nach Rückfrage)."),
    ("body", "• Jede Absenderadresse (smtp.from_email) sollte pro Profil "
             "eindeutig sein."),
    ("", ""),
    ("heading", "Texte (email_1/2, letter_1/2, contact_max, address, "
                "signature_html)"),
    ("body", "• Text direkt in die Zelle schreiben. WICHTIG: zuerst Doppelklick "
             "in die Zelle (oder Taste F2), DANN einfügen (Strg+V)."),
    ("body", "• Zeilenumbruch innerhalb einer Zelle: Alt+Eingabe. Ein normales "
             "»Eingabe« springt nur in die nächste Zeile."),
    ("body", "• Wird der Text OHNE Doppelklick eingefügt, verteilt Excel die "
             "Zeilen nach unten und überschreibt andere Profile — nicht so "
             "machen."),
    ("body", "• Alternativ statt Text ein Dateipfad, der auf ».txt« endet: "
             "dann wird der Inhalt dieser Datei importiert."),
    ("body", "• signature_html: rohen HTML-Code direkt einfügen (z. B. aus "
             "ChatGPT). Einzeilig ist völlig in Ordnung."),
    ("", ""),
    ("heading", "Dateien (pdf_blank_1/2, signature_img_1/2/3)"),
    ("body", "• Diese Spalten sind beim Export IMMER leer — das ist kein "
             "Fehler und kein fehlender Link: bereits hochgeladene PDFs und "
             "Bilder liegen fest im Profil und bleiben erhalten."),
    ("body", "• Leer lassen = die vorhandene Datei bleibt unverändert. Nur "
             "dann einen Pfad eintragen, wenn eine Datei ERSETZT werden soll."),
    ("body", "• Hier den kompletten Dateipfad eintragen (im Explorer: "
             "Umschalt+Rechtsklick → »Als Pfad kopieren«). Anführungszeichen "
             "sind ok."),
    ("body", "• Die Datei wird beim Import ins Profil kopiert — die "
             "Quelldatei darf danach verschoben oder gelöscht werden."),
    ("body", "• pdf_blank_1 = Briefbogen Seite 1, pdf_blank_2 = Seite 2 ff."),
    ("body", "• signature_img_1/2/3 = Bilder für die Signatur. Im HTML als "
             "cid:sig_img_1, cid:sig_img_2, cid:sig_img_3 einbinden."),
    ("body", "• Bilder ändern/löschen/umsortieren: im Signatur-Editor der App "
             "(nicht in Excel)."),
    ("", ""),
    ("heading", "Antwort-Postfach (smtp.imap_host, smtp.imap_user, "
                "smtp.imap_password)"),
    ("body", "• smtp.user/smtp.password sind nur das Versandkonto (der "
             "»Postbote«). Antworten der Empfänger landen aber im Postfach der "
             "Absenderadresse (smtp.from_email) — dafür braucht die App eigene "
             "Zugangsdaten."),
    ("body", "• Ohne diese Zugangsdaten sendet die App für die Firma KEINE "
             "Follow-ups (sie kann nicht prüfen, wer schon geantwortet hat). "
             "Erste E-Mails und alles andere funktionieren weiter."),
    ("body", "• smtp.imap_user = Login des Postfachs von smtp.from_email "
             "(meist die Adresse selbst), smtp.imap_password = dessen Passwort."),
    ("body", "• smtp.imap_host darf leer bleiben — dann gilt smtp.host (passt, "
             "wenn Versand und Postfach beim selben Anbieter liegen)."),
    ("body", "• Werden Antworten per Weiterleitung in ein gemeinsames Postfach "
             "kopiert: dessen Login in smtp.imap_user eintragen."),
    ("body", "• Wie überall gilt: leere Zelle = Wert bleibt unverändert."),
    ("", ""),
    ("heading", "Export"),
    ("body", "• Textspalten enthalten beim Export den aktuellen Inhalt — diese "
             "Datei ist also eine vollständige, bearbeitbare Kopie aller Texte."),
    ("body", "• Datei-Spalten (PDF/Bilder) bleiben leer, siehe oben — die "
             "Dateien bleiben trotzdem erhalten."),
    ("body", "• Typischer Ablauf: Exportieren → nur E-Mail-Texte und "
             "SMTP-Daten ändern → Importieren. Profile, PDFs und Bilder "
             "bleiben dabei unangetastet; nichts muss neu angelegt werden."),
    ("", ""),
    ("heading", "Amazon SES (ses_status)"),
    ("body", "• Die Spalte ses_status wird NUR GESCHRIEBEN und beim Import "
             "vollständig ignoriert — sie ist kein Einstellungsfeld, sondern "
             "das, was Amazon SES im Moment des Exports zu dieser "
             "Absenderadresse sagt."),
    ("body", "• verifiziert = SES akzeptiert diese Adresse. ausstehend = die "
             "Identität ist angelegt, die DKIM-Einträge sind aber noch nicht "
             "übernommen. gesperrt = verifiziert, aber AWS hat den Versand "
             "dafür abgeschaltet. fehlt = weder die Adresse noch ihre Domain "
             "ist eine Identität in dieser Region."),
    ("body", "• Leer bedeutet: SES wurde nicht abgefragt. Im Profil-Manager "
             "auf »Von AWS aktualisieren« klicken und erneut exportieren."),
]


def _write_instruction_sheet(wb: Any) -> None:
    """Add the German how-to sheet to *wb* (created as the last sheet)."""
    from openpyxl.styles import Alignment, Font

    ws = wb.create_sheet(INSTRUCTIONS_SHEET_NAME)
    ws.sheet_view.showGridLines = False
    ws.column_dimensions["A"].width = 100

    title_font = Font(bold=True, size=15)
    heading_font = Font(bold=True, size=12)
    wrap = Alignment(wrap_text=True, vertical="top")

    for row_idx, (style, text) in enumerate(_INSTRUCTIONS, start=1):
        cell = ws.cell(row=row_idx, column=1, value=text)
        cell.alignment = wrap
        if style == "title":
            cell.font = title_font
        elif style == "heading":
            cell.font = heading_font


def export_profiles_to_xlsx(profile_manager: Any, path: str,
                            ses_index: Any = None) -> int:
    """Write one row per profile with all COLUMNS fields to *path*.

    Args:
        profile_manager: ProfileManager instance.
        path: Destination .xlsx file path.
        ses_index: An optional ``shared.ses_identities.IdentityIndex``, used to
            fill the read-only ``ses_status`` column. ``None`` leaves that
            column empty, which is what every caller that has not looked SES up
            should pass — this function must never make a network call of its
            own, because it runs on the GUI thread.

    Returns:
        Number of exported profiles.
    """
    from openpyxl import Workbook
    from openpyxl.comments import Comment
    from openpyxl.styles import Alignment, Font
    from openpyxl.utils import get_column_letter

    wb = Workbook()
    ws = wb.active
    ws.title = SHEET_NAME

    # German how-to sheet, placed FIRST so it is what opens by default.
    # The import looks the data sheet up by name, so the order is safe.
    _write_instruction_sheet(wb)
    wb.move_sheet(INSTRUCTIONS_SHEET_NAME, offset=-len(wb.sheetnames) + 1)
    wb.active = wb.sheetnames.index(INSTRUCTIONS_SHEET_NAME)

    bold = Font(bold=True)
    headers = [PROFILE_KEY_COLUMN] + [c.key for c in COLUMNS]
    for col_idx, header in enumerate(headers, start=1):
        cell = ws.cell(row=1, column=col_idx, value=header)
        cell.font = bold
    ws.cell(row=1, column=1).comment = Comment(
        "Profilname — NICHT ändern (Zuordnungsschlüssel)", "Lead Campaign Platform"
    )
    for col_idx, spec in enumerate(COLUMNS, start=2):
        ws.cell(row=1, column=col_idx).comment = Comment(spec.label_de, "Lead Campaign Platform")

    wrap_top = Alignment(wrap_text=True, vertical="top")
    names = profile_manager.list_profiles()
    for row_idx, name in enumerate(names, start=2):
        data = profile_manager.load_profile(name)
        raw_json = data if isinstance(data, dict) else {}
        ws.cell(row=row_idx, column=1, value=name)
        for col_idx, spec in enumerate(COLUMNS, start=2):
            value = _export_value(profile_manager, name, raw_json, spec,
                                  ses_index)
            cell = ws.cell(row=row_idx, column=col_idx, value=value)
            if spec.kind != _KIND_INT:
                # Text format so Excel keeps leading zeros (phone numbers)
                # and never reinterprets values.
                cell.number_format = "@"
            if spec.kind in (_KIND_TEXT_FILE, _KIND_HTML_RAW):
                cell.alignment = wrap_top

    # Fixed-value columns get a dropdown, so the mode is picked rather than
    # typed — a misspelling is rejected on import and would cost a round trip.
    from openpyxl.worksheet.datavalidation import DataValidation

    last_row = max(len(names) + 1, 2)
    for col_idx, spec in enumerate(COLUMNS, start=2):
        if spec.kind != _KIND_CHOICE or not spec.choices:
            continue
        letter = get_column_letter(col_idx)
        rule = DataValidation(
            type="list",
            formula1='"' + ",".join(spec.choices) + '"',
            allow_blank=True,
            showErrorMessage=True,
        )
        rule.errorTitle = "Ungueltiger Wert"
        rule.error = "Bitte einen Wert aus der Liste waehlen."
        ws.add_data_validation(rule)
        rule.add(f"{letter}2:{letter}{last_row}")

    # Cosmetics: freeze header + profile column, sensible column widths
    ws.freeze_panes = "B2"
    ws.column_dimensions["A"].width = 32
    for col_idx in range(2, len(headers) + 1):
        ws.column_dimensions[get_column_letter(col_idx)].width = 26

    wb.save(path)
    logger.info(f"Exported {len(names)} profiles to {path}")
    return len(names)


def _export_value(profile_manager: Any, name: str, profile_data: dict,
                  spec: ColumnSpec, ses_index: Any = None) -> str:
    """Return the cell value to export for *spec* of profile *name*.

    Template and signature columns export their full current content (the
    .xlsx doubles as a complete text snapshot); anything over the Excel
    cell limit is exported empty instead of truncated (empty = keep).
    File columns stay empty by design: the pipeline is one-way (external
    file -> permanent copy in the profile), so the internal storage path is
    not a value the user could meaningfully re-supply. Empty = keep, so an
    attached PDF or image survives any number of export/import rounds.
    """
    if spec.kind == _KIND_READONLY:
        return _ses_status_text(profile_data, ses_index)
    if spec.kind == _KIND_TEXT_FILE:
        value = profile_manager.get_template_text(name, spec.field)
    elif spec.kind == _KIND_HTML_RAW:
        value = profile_manager.get_signature(name)
    else:
        return _read_field(profile_data, spec)
    return value if len(value) <= _EXCEL_CELL_LIMIT else ""


def _ses_status_text(profile_data: dict, ses_index: Any) -> str:
    """Render one profile's SES verdict for the spreadsheet.

    Plain words rather than the dialog's glyphs: this sheet is what gets
    forwarded to whoever does the DNS work, and a ✗ in a mail client is not
    something they can act on or search for.

    Args:
        profile_data: The profile's JSON.
        ses_index: An IdentityIndex, or None.

    Returns:
        A short status word, or ``''`` when SES was never asked.
    """
    if ses_index is None:
        return ""
    from shared import ses_identities

    address = ((profile_data.get("smtp") or {}).get("from_email") or "")
    status, identity = ses_index.resolve(address)
    labels = {
        ses_identities.STATUS_VERIFIED: "verifiziert",
        ses_identities.STATUS_PENDING: "ausstehend",
        ses_identities.STATUS_DISABLED: "gesperrt",
        ses_identities.STATUS_ABSENT: "fehlt",
        ses_identities.STATUS_NO_SENDER: "keine Absenderadresse",
    }
    label = labels.get(status, "")
    return f"{label} ({identity})" if label and identity else label


def _stored_signature_image(profile_manager: Any, name: str,
                            spec: ColumnSpec) -> Optional[Path]:
    """Return the path of the signature image in *spec*'s slot, or None."""
    index = int(spec.field)
    for info in profile_manager.list_signature_images(name):
        if info.get("index") == index:
            return info.get("path")
    return None


def _is_same_file(a: Any, b: Any) -> bool:
    """Return True if both paths point at the same existing file.

    Guards a cell that points at the profile's own stored copy: without it,
    copying an asset onto itself would raise (PDF blanks) or destroy the
    file outright (signature images are deleted before the copy).
    """
    if a is None or b is None:
        return False  # nothing stored yet
    try:
        return Path(a).samefile(Path(b))
    except OSError:
        return False  # missing on either side -> not the same file


def _read_field(profile_data: dict, spec: ColumnSpec) -> str:
    """Return the current value of *spec* from loaded profile data, as text."""
    if spec.kind in (_KIND_FILE, _KIND_TEXT_FILE, _KIND_HTML_RAW, _KIND_IMAGE_FILE):
        # Asset/template columns are resolved by _export_value; this path is
        # only hit by import comparisons, which those kinds never reach.
        return ""
    if spec.section:
        value = (profile_data.get(spec.section) or {}).get(spec.field, "")
    else:
        value = profile_data.get(spec.field, "")
    if value is None:
        return ""
    if spec.kind == _KIND_EMAIL_LIST:
        if isinstance(value, list):
            return ", ".join(str(v) for v in value)
        return str(value)
    return str(value)


# =============================================================================
# IMPORT
# =============================================================================

def list_unknown_profiles(profile_manager: Any, path: str) -> List[str]:
    """Return profile-column values in *path* that match no existing profile.

    Used by the UI to ask the user for confirmation before importing with
    ``create_missing=True``. Returns an empty list if the file has no valid
    header (the subsequent import reports that error properly).

    Args:
        profile_manager: ProfileManager instance.
        path: Source .xlsx file path.

    Returns:
        Unknown profile names in file order, deduplicated.
    """
    from openpyxl import load_workbook

    wb = load_workbook(path, read_only=True, data_only=True)
    ws = wb[SHEET_NAME] if SHEET_NAME in wb.sheetnames else wb.active

    rows = ws.iter_rows(values_only=True)
    try:
        header_row = next(rows)
    except StopIteration:
        return []
    col_map = _map_columns(header_row, ImportReport())
    if col_map is None:
        return []

    idx = col_map[PROFILE_KEY_COLUMN]
    known = set(profile_manager.list_profiles())
    unknown: List[str] = []
    for row in rows:
        name = _cell_text(row[idx]) if idx < len(row) else ""
        if name and name not in known and name not in unknown:
            unknown.append(name)
    return unknown


def import_profiles_from_xlsx(
    profile_manager: Any, path: str, create_missing: bool = False
) -> ImportReport:
    """Read *path* and merge non-empty cells into matching profiles.

    Args:
        profile_manager: ProfileManager instance.
        path: Source .xlsx file path.
        create_missing: If True, rows with unknown profile names create the
            profile (seeded from bundled templates) instead of being skipped.

    Returns:
        ImportReport describing what was updated, created, skipped, or invalid.
    """
    from openpyxl import load_workbook

    report = ImportReport()
    wb = load_workbook(path, read_only=True, data_only=True)
    ws = wb[SHEET_NAME] if SHEET_NAME in wb.sheetnames else wb.active

    rows = ws.iter_rows(values_only=True)
    try:
        header_row = next(rows)
    except StopIteration:
        report.errors.append("Empty file — no header row found.")
        return report

    col_map = _map_columns(header_row, report)
    if col_map is None:
        return report

    known = set(profile_manager.list_profiles())
    from_email_users: Dict[str, List[str]] = {}  # from_email -> profiles using it

    for row_num, row in enumerate(rows, start=2):
        name = _cell_text(row[col_map[PROFILE_KEY_COLUMN]]) if col_map[PROFILE_KEY_COLUMN] < len(row) else ""
        if not name:
            continue
        if name not in known:
            if not create_missing:
                report.skipped_unknown.append(name)
                continue
            problem = _invalid_profile_name(name)
            if problem:
                report.errors.append(
                    f"Row {row_num}: cannot create profile '{name}': {problem}"
                )
                continue
            try:
                profile_manager.create_profile(name)
            except Exception as exc:
                report.errors.append(
                    f"Row {row_num}: could not create profile '{name}': {exc}"
                )
                continue
            known.add(name)
            report.created.append(name)

        current = profile_manager.load_profile(name)
        updates: Dict[str, Any] = {}
        files_copied = False
        for spec in COLUMNS:
            idx = col_map.get(spec.key)
            if idx is None or idx >= len(row):
                continue
            # Computed column: the sheet reports it, the profile never
            # stores it. Skipped before the emptiness check so a filled-in
            # cell cannot be written back as a setting either.
            if spec.kind == _KIND_READONLY:
                continue
            raw = row[idx]
            if raw is None or str(raw).strip() == "":
                continue  # empty cell -> keep current value
            if spec.kind == _KIND_FILE:
                if _copy_blank_pdf(profile_manager, name, spec, raw, row_num, report):
                    files_copied = True
                continue
            if spec.kind == _KIND_TEXT_FILE:
                if _import_template_text(
                    profile_manager, name, spec, raw, row_num, report
                ):
                    files_copied = True
                continue
            if spec.kind == _KIND_HTML_RAW:
                html = str(raw)
                if html.strip() and html != profile_manager.get_signature(name):
                    profile_manager.save_signature(name, html)
                    files_copied = True
                continue
            if spec.kind == _KIND_IMAGE_FILE:
                if _import_signature_image(
                    profile_manager, name, spec, raw, row_num, report
                ):
                    files_copied = True
                continue
            try:
                value = _coerce(raw, spec)
            except ValueError as exc:
                report.errors.append(f"Row {row_num} ({name}), {spec.key}: {exc}")
                continue
            _validate(name, spec, value, report)
            if _read_field(current, spec) != _read_field(
                _as_profile_shape(spec, value), spec
            ):
                _write_update(updates, spec, value)

        from_email = _effective_from_email(current, updates)
        if from_email:
            users = from_email_users.setdefault(from_email, [])
            if name not in users:
                users.append(name)

        imap_warning = _reply_mailbox_password_warning(current, updates)
        if imap_warning:
            report.warnings.append(f"{name}: {imap_warning}")

        if updates:
            profile_manager.update_profile_fields(name, updates)
        if updates or files_copied:
            if name not in report.created and name not in report.updated:
                report.updated.append(name)
        elif name not in report.created:
            report.unchanged.append(name)

    for from_email, users in from_email_users.items():
        if len(users) > 1:
            report.warnings.append(
                f"smtp.from_email '{from_email}' is used by {len(users)} profiles "
                f"({', '.join(users)}) — reply attribution may be ambiguous."
            )

    logger.info(
        f"Profile import: {len(report.updated)} updated, "
        f"{len(report.created)} created, "
        f"{len(report.unchanged)} unchanged, "
        f"{len(report.skipped_unknown)} unknown, "
        f"{len(report.errors)} errors"
    )
    return report


# Single-line cell that looks like an absolute file path with an extension
# (C:\…, \\server\…, /home/…). Used to catch e.g. a .docx path pasted into a
# template column, which must not silently become the template text.
_PATHLIKE_RE = re.compile(r"^(?:[A-Za-z]:[\\/]|\\\\|/)[^\n]{0,300}\.[A-Za-z0-9]{1,5}$")

# Characters Windows/macOS forbid in directory names (profiles are folders).
_INVALID_NAME_CHARS = re.compile(r'[<>:"/\\|?*\x00-\x1f]')


def _invalid_profile_name(name: str) -> Optional[str]:
    """Return a reason why *name* cannot be a profile directory, or None if OK."""
    if _INVALID_NAME_CHARS.search(name):
        return 'contains a character not allowed in folder names (<>:"/\\|?*)'
    if name.endswith(".") or name != name.strip():
        return "must not start/end with a space or end with a dot"
    if len(name) > 80:
        return "longer than 80 characters"
    return None


def _map_columns(header_row: tuple, report: ImportReport) -> Optional[Dict[str, int]]:
    """Map header names to column indexes; None if the key column is missing."""
    col_map: Dict[str, int] = {}
    for idx, value in enumerate(header_row):
        if value is None:
            continue
        col_map[str(value).strip()] = idx
    if PROFILE_KEY_COLUMN not in col_map:
        report.errors.append(
            f"Column '{PROFILE_KEY_COLUMN}' not found in header row — wrong file?"
        )
        return None
    return col_map


def _cell_text(value: Any) -> str:
    """Normalize any cell value to a stripped string."""
    if value is None:
        return ""
    if isinstance(value, float) and value.is_integer():
        value = int(value)
    return str(value).strip()


def _coerce(raw: Any, spec: ColumnSpec) -> Any:
    """Convert a raw cell value to the profile.json type for *spec*.

    Raises:
        ValueError: If the value cannot be represented in the target type.
    """
    text = _cell_text(raw)
    if spec.kind == _KIND_INT:
        try:
            port = int(text)
        except ValueError:
            raise ValueError(f"'{text}' is not a number")
        if not 1 <= port <= 65535:
            raise ValueError(f"port {port} out of range 1-65535")
        return port
    if spec.kind == _KIND_EMAIL_LIST:
        return [a.strip() for a in text.split(",") if a.strip()]
    if spec.kind == _KIND_CHOICE:
        value = text.strip().lower()
        if value not in spec.choices:
            raise ValueError(
                f"'{text}' is not one of: {', '.join(spec.choices)}"
            )
        return value
    return text


def _copy_blank_pdf(
    profile_manager: Any,
    name: str,
    spec: ColumnSpec,
    raw: Any,
    row_num: int,
    report: ImportReport,
) -> bool:
    """Copy the PDF at the cell's path into the profile as a blank template.

    The path cell may be wrapped in quotes (Explorer's "Copy as path").
    The file is copied immediately, so the source may be moved or deleted
    after the import.

    Returns:
        True if the file was copied, False if the cell was rejected.
    """
    src = _cell_text(raw).strip('"').strip()
    page_num = 1 if spec.field.endswith("_1") else 2
    src_path = Path(src)
    if src_path.suffix.lower() != ".pdf":
        report.errors.append(
            f"Row {row_num} ({name}), {spec.key}: '{src}' is not a .pdf file"
        )
        return False
    if not src_path.is_file():
        report.errors.append(
            f"Row {row_num} ({name}), {spec.key}: file not found: {src}"
        )
        return False
    if _is_same_file(src_path, profile_manager.get_blank_pdf_path(name, page_num)):
        return False  # already this exact file — copying it onto itself would fail
    try:
        profile_manager.save_blank_pdf(name, str(src_path), page_num)
    except Exception as exc:
        report.errors.append(
            f"Row {row_num} ({name}), {spec.key}: could not copy '{src}': {exc}"
        )
        return False
    return True


def _import_template_text(
    profile_manager: Any,
    name: str,
    spec: ColumnSpec,
    raw: Any,
    row_num: int,
    report: ImportReport,
) -> bool:
    """Store the cell's template text (or the .txt file it points to).

    A cell ending in ".txt" is treated as a filesystem path whose content is
    read (UTF-8 with BOM tolerance, Windows-1252 fallback with a warning) —
    the source may be moved after the import. Any other non-empty cell IS
    the template content itself (multiline, pasted directly into the cell).
    Unchanged content is not rewritten.

    Returns:
        True if the template was written, False if rejected or unchanged.
    """
    candidate = _cell_text(raw).strip('"').strip()
    if candidate.lower().endswith(".txt"):
        src_path = Path(candidate)
        if not src_path.is_file():
            report.errors.append(
                f"Row {row_num} ({name}), {spec.key}: file not found: {candidate}"
            )
            return False
        try:
            content = src_path.read_text(encoding="utf-8-sig")
        except UnicodeDecodeError:
            content = src_path.read_text(encoding="cp1252")
            report.warnings.append(
                f"{name}: {spec.key} '{candidate}' is not UTF-8 — read as "
                f"Windows-1252 (check umlauts after import)."
            )
        except Exception as exc:
            report.errors.append(
                f"Row {row_num} ({name}), {spec.key}: could not read "
                f"'{candidate}': {exc}"
            )
            return False
    else:
        if _PATHLIKE_RE.match(candidate):
            report.errors.append(
                f"Row {row_num} ({name}), {spec.key}: '{candidate}' looks like "
                f"a file path — only .txt files can be imported here; paste "
                f"the template text itself instead"
            )
            return False
        # The cell itself is the template text (newlines preserved).
        content = str(raw)
    if content == profile_manager.get_template_text(name, spec.field):
        return False
    profile_manager.save_template_text(name, spec.field, content)
    return True


def _import_signature_image(
    profile_manager: Any,
    name: str,
    spec: ColumnSpec,
    raw: Any,
    row_num: int,
    report: ImportReport,
) -> bool:
    """Copy the image at the cell's path into a fixed signature-image slot.

    The slot number comes from the column (signature_img_1 → slot 1), so the
    HTML can reliably reference ``cid:sig_img_1``…``cid:sig_img_3``. Replacing
    happens in place; removing or reordering images is done in the app's
    signature editor.

    Returns:
        True if the image was attached, False if the cell was rejected.
    """
    src = _cell_text(raw).strip('"').strip()
    src_path = Path(src)
    if src_path.suffix.lower() not in _SIG_IMAGE_EXTS:
        report.errors.append(
            f"Row {row_num} ({name}), {spec.key}: '{src}' is not a supported "
            f"image ({', '.join(_SIG_IMAGE_EXTS)})"
        )
        return False
    if not src_path.is_file():
        report.errors.append(
            f"Row {row_num} ({name}), {spec.key}: file not found: {src}"
        )
        return False
    if _is_same_file(src_path, _stored_signature_image(profile_manager, name, spec)):
        # Already this exact file. save_image deletes the slot before copying,
        # so passing its own path would destroy the image.
        return False
    try:
        profile_manager.save_signature_image(name, str(src_path), index=int(spec.field))
    except Exception as exc:
        report.errors.append(
            f"Row {row_num} ({name}), {spec.key}: could not attach '{src}': {exc}"
        )
        return False
    return True


def _validate(name: str, spec: ColumnSpec, value: Any, report: ImportReport) -> None:
    """Append soft validation warnings (value is still imported)."""
    if spec.kind == _KIND_EMAIL and "@" not in str(value):
        report.warnings.append(f"{name}: {spec.key} '{value}' has no '@'.")
    if spec.kind == _KIND_EMAIL_LIST:
        for addr in value:
            if "@" not in addr:
                report.warnings.append(f"{name}: {spec.key} entry '{addr}' has no '@'.")


def _as_profile_shape(spec: ColumnSpec, value: Any) -> dict:
    """Wrap a single value in profile.json shape so _read_field can compare it."""
    if spec.section:
        return {spec.section: {spec.field: value}}
    return {spec.field: value}


def _write_update(updates: Dict[str, Any], spec: ColumnSpec, value: Any) -> None:
    """Place *value* into the nested *updates* dict at the spec's position."""
    if spec.section:
        updates.setdefault(spec.section, {})[spec.field] = value
    else:
        updates[spec.field] = value


def _reply_mailbox_password_warning(current: dict, updates: Dict[str, Any]) -> str:
    """Warn when a row names a reply mailbox but no password for it.

    Only rows that set one of the ``smtp.imap_*`` cells are judged. A reply
    mailbox login other than the SMTP login, with no IMAP password stored,
    would be tried with the SMTP password — almost never the right one, so
    the followup's reply check would fail at send time.
    """
    pending = updates.get("smtp") or {}
    if not any(key.startswith("imap_") for key in pending):
        return ""
    smtp = {**(current.get("smtp") or {}), **pending}
    imap_user = str(smtp.get("imap_user") or "").strip().lower()
    smtp_user = str(smtp.get("user") or smtp.get("username") or "").strip().lower()
    if imap_user and imap_user != smtp_user and not smtp.get("imap_password"):
        return (
            f"smtp.imap_user '{smtp.get('imap_user')}' has no smtp.imap_password — "
            f"the SMTP password would be tried instead."
        )
    return ""


def _effective_from_email(current: dict, updates: Dict[str, Any]) -> str:
    """Return the from_email a profile will have after applying *updates*."""
    pending = (updates.get("smtp") or {}).get("from_email")
    if pending:
        return str(pending).lower().strip()
    return str((current.get("smtp") or {}).get("from_email") or "").lower().strip()
