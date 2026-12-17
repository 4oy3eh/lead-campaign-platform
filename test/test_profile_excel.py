#!/usr/bin/env python3
"""Unit tests for shared.profile_excel (pure logic, no Qt).

Run:
    python -m pytest test/test_profile_excel.py -v
"""

import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import pytest  # noqa: E402
from openpyxl import Workbook, load_workbook  # noqa: E402

from config_manager import ConfigManager  # noqa: E402 -- needs the sys.path insert above
from shared.profile_excel import (  # noqa: E402
    COLUMNS,
    INSTRUCTIONS_SHEET_NAME,
    PROFILE_KEY_COLUMN,
    SHEET_NAME,
    export_profiles_to_xlsx,
    import_profiles_from_xlsx,
    list_unknown_profiles,
)
from shared.profile_manager import ProfileManager, ProfileStore  # noqa: E402


class _StubTemplateLoader:
    """Minimal TemplateLoader stand-in for create_profile()."""

    def __init__(self, bundled_dir):
        self.bundled_dir = bundled_dir

    def reload(self, *args, **kwargs):
        pass


def _make_pm(tmp_path):
    """Real ProfileManager backed by a temp ProfileStore, no Qt/config needed.

    __init__ is bypassed because it needs config + template_loader; the
    methods under test (list/load/update) only use self._store. Stubs for
    config/template_loader are attached so create_profile() also works.
    """
    pm = ProfileManager.__new__(ProfileManager)
    pm._store = ProfileStore(tmp_path / "profiles")
    bundled = tmp_path / "bundled" / "default"
    bundled.mkdir(parents=True, exist_ok=True)
    (bundled / "email_1.txt").write_text("Hallo {firma}", encoding="utf-8")
    pm.template_loader = _StubTemplateLoader(tmp_path / "bundled")
    pm.config = ConfigManager(str(tmp_path / "config.json"))
    return pm


def _seed_profile(pm, name, **overrides):
    data = {
        "app_title": "Lead Campaign Platform",
        "sender": {"name": "Max", "email": "max@a.de", "phone": "0231",
                   "company": "A GmbH", "website": "a.de"},
        "smtp": {"host": "mail.a.de", "port": 587, "user": "mb@a.de",
                 "password": "secret", "from_email": "max@a.de",
                 "from_name": "Max A"},
        "campaign": {"email_subject": "Betreff", "terminlink": "https://cal"},
        "id": f"uuid-{name}",
        "pdf_margins": {"margin_left_mm": 18.5},
    }
    data.update(overrides)
    pm._store.write_json(name, data)
    return data


def test_export_roundtrip_headers_and_values(tmp_path):
    pm = _make_pm(tmp_path)
    _seed_profile(pm, "alpha")
    _seed_profile(pm, "beta")

    out = tmp_path / "profiles.xlsx"
    count = export_profiles_to_xlsx(pm, str(out))
    assert count == 2

    ws = load_workbook(str(out))[SHEET_NAME]
    headers = [c.value for c in ws[1]]
    assert headers[0] == PROFILE_KEY_COLUMN
    assert headers[1:] == [c.key for c in COLUMNS]

    rows = {r[0].value: r for r in ws.iter_rows(min_row=2)}
    assert set(rows) == {"alpha", "beta"}
    host_idx = headers.index("smtp.host")
    assert rows["alpha"][host_idx].value == "mail.a.de"


def _ses_index(verified_domain="a.de"):
    """An IdentityIndex covering one domain."""
    from shared import ses_identities as si

    row = {"IdentityName": verified_domain, "IdentityType": "DOMAIN",
           "VerificationStatus": "SUCCESS", "SendingEnabled": True}
    return si.IdentityIndex(rows=(row,), by_name={verified_domain: row},
                            region="us-west-2")


def test_the_ses_column_reports_in_words_not_glyphs(tmp_path):
    """The sheet is what gets forwarded to whoever does the DNS work, and a
    tick in a mail client is not something they can act on or search for."""
    pm = _make_pm(tmp_path)
    _seed_profile(pm, "ready")
    _seed_profile(pm, "notready", smtp={"host": "mail.b.de", "port": 587,
                                        "user": "mb@b.de", "password": "x",
                                        "from_email": "max@nowhere.de",
                                        "from_name": "Max B"})

    out = tmp_path / "with_ses.xlsx"
    export_profiles_to_xlsx(pm, str(out), ses_index=_ses_index())

    ws = load_workbook(str(out))[SHEET_NAME]
    headers = [c.value for c in ws[1]]
    col = headers.index("ses_status")
    rows = {r[0].value: r for r in ws.iter_rows(min_row=2)}

    assert rows["ready"][col].value == "verifiziert (a.de)"
    assert rows["notready"][col].value == "fehlt"


def test_the_ses_column_is_empty_when_ses_was_never_asked(tmp_path):
    """Export must never reach AWS — it runs on the GUI thread."""
    pm = _make_pm(tmp_path)
    _seed_profile(pm, "alpha")

    out = tmp_path / "no_ses.xlsx"
    export_profiles_to_xlsx(pm, str(out))

    ws = load_workbook(str(out))[SHEET_NAME]
    headers = [c.value for c in ws[1]]
    assert ws.cell(row=2, column=headers.index("ses_status") + 1).value in (None, "")


def test_the_ses_column_is_ignored_on_import(tmp_path):
    """It is a verdict, not a setting. Writing it back would put a computed
    value into profile.json, and a stale one at that."""
    pm = _make_pm(tmp_path)
    _seed_profile(pm, "alpha")

    out = tmp_path / "ses.xlsx"
    export_profiles_to_xlsx(pm, str(out), ses_index=_ses_index())

    wb = load_workbook(str(out))
    ws = wb[SHEET_NAME]
    headers = [c.value for c in ws[1]]
    # Someone edits the column by hand, as people do with spreadsheets.
    ws.cell(row=2, column=headers.index("ses_status") + 1, value="verifiziert")
    wb.save(str(out))

    report = import_profiles_from_xlsx(pm, str(out))

    assert report.errors == []
    assert "ses_status" not in pm.load_profile("alpha")
    assert "ses_status" not in pm.load_profile("alpha").get("smtp", {})


def test_import_updates_only_nonempty_cells(tmp_path):
    pm = _make_pm(tmp_path)
    _seed_profile(pm, "alpha")

    wb = Workbook()
    ws = wb.active
    ws.title = SHEET_NAME
    ws.append([PROFILE_KEY_COLUMN, "smtp.host", "smtp.password", "smtp.imap_port"])
    ws.append(["alpha", "mail.new.de", "", 993])
    path = tmp_path / "in.xlsx"
    wb.save(str(path))

    report = import_profiles_from_xlsx(pm, str(path))
    assert report.updated == ["alpha"]
    assert not report.errors

    stored = pm._store.read_json("alpha")
    assert stored["smtp"]["host"] == "mail.new.de"
    assert stored["smtp"]["password"] == "secret"  # empty cell untouched
    assert stored["smtp"]["imap_port"] == 993
    # Protected + unrelated keys survive
    assert stored["id"] == "uuid-alpha"
    assert stored["pdf_margins"] == {"margin_left_mm": 18.5}


def test_import_skips_unknown_and_reports(tmp_path):
    pm = _make_pm(tmp_path)
    _seed_profile(pm, "alpha")

    wb = Workbook()
    ws = wb.active
    ws.title = SHEET_NAME
    ws.append([PROFILE_KEY_COLUMN, "smtp.port"])
    ws.append(["ghost", 587])
    ws.append(["alpha", "not-a-number"])
    path = tmp_path / "in.xlsx"
    wb.save(str(path))

    report = import_profiles_from_xlsx(pm, str(path))
    assert report.skipped_unknown == ["ghost"]
    assert report.updated == []
    assert report.unchanged == ["alpha"]
    assert any("not-a-number" in e for e in report.errors)
    assert pm._store.read_json("alpha")["smtp"]["port"] == 587


def test_import_warns_on_duplicate_from_email(tmp_path):
    pm = _make_pm(tmp_path)
    _seed_profile(pm, "alpha")
    _seed_profile(pm, "beta")

    wb = Workbook()
    ws = wb.active
    ws.title = SHEET_NAME
    ws.append([PROFILE_KEY_COLUMN, "smtp.from_email"])
    ws.append(["alpha", "same@x.de"])
    ws.append(["beta", "same@x.de"])
    path = tmp_path / "in.xlsx"
    wb.save(str(path))

    report = import_profiles_from_xlsx(pm, str(path))
    assert sorted(report.updated) == ["alpha", "beta"]
    assert any("same@x.de" in w for w in report.warnings)


def test_import_aggregates_duplicate_from_email_into_one_warning(tmp_path):
    pm = _make_pm(tmp_path)
    for name in ("alpha", "beta", "gamma"):
        _seed_profile(pm, name)

    wb = Workbook()
    ws = wb.active
    ws.title = SHEET_NAME
    ws.append([PROFILE_KEY_COLUMN, "smtp.from_email"])
    ws.append(["alpha", "same@x.de"])
    ws.append(["beta", "same@x.de"])
    ws.append(["gamma", "same@x.de"])
    path = tmp_path / "in.xlsx"
    wb.save(str(path))

    report = import_profiles_from_xlsx(pm, str(path))
    dup_warnings = [w for w in report.warnings if "same@x.de" in w]
    assert len(dup_warnings) == 1
    assert "3 profiles" in dup_warnings[0]
    for name in ("alpha", "beta", "gamma"):
        assert name in dup_warnings[0]


def test_import_silent_bcc_comma_list_and_email_validation(tmp_path):
    pm = _make_pm(tmp_path)
    _seed_profile(pm, "alpha")

    wb = Workbook()
    ws = wb.active
    ws.title = SHEET_NAME
    ws.append([PROFILE_KEY_COLUMN, "smtp.silent_bcc", "sender.email"])
    ws.append(["alpha", "a@x.de, b@x.de", "broken-email"])
    path = tmp_path / "in.xlsx"
    wb.save(str(path))

    report = import_profiles_from_xlsx(pm, str(path))
    stored = pm._store.read_json("alpha")
    assert stored["smtp"]["silent_bcc"] == ["a@x.de", "b@x.de"]
    assert stored["sender"]["email"] == "broken-email"  # imported, but warned
    assert any("broken-email" in w for w in report.warnings)


def test_import_missing_profile_column_fails_cleanly(tmp_path):
    pm = _make_pm(tmp_path)
    _seed_profile(pm, "alpha")

    wb = Workbook()
    ws = wb.active
    ws.title = SHEET_NAME
    ws.append(["smtp.host"])
    ws.append(["mail.x.de"])
    path = tmp_path / "in.xlsx"
    wb.save(str(path))

    report = import_profiles_from_xlsx(pm, str(path))
    assert report.updated == []
    assert any(PROFILE_KEY_COLUMN in e for e in report.errors)


def test_update_profile_fields_protects_id_and_margins(tmp_path):
    pm = _make_pm(tmp_path)
    _seed_profile(pm, "alpha")

    pm.update_profile_fields("alpha", {
        "id": "evil-uuid",
        "pdf_margins": {"margin_left_mm": 0},
        "smtp": {"host": "new.host"},
        "app_title": "New Title",
    })
    stored = pm._store.read_json("alpha")
    assert stored["id"] == "uuid-alpha"
    assert stored["pdf_margins"] == {"margin_left_mm": 18.5}
    assert stored["smtp"]["host"] == "new.host"
    assert stored["smtp"]["password"] == "secret"  # merge, not replace
    assert stored["app_title"] == "New Title"


def test_update_profile_fields_unknown_profile_raises(tmp_path):
    pm = _make_pm(tmp_path)
    with pytest.raises(ValueError):
        pm.update_profile_fields("ghost", {"app_title": "X"})


def test_list_unknown_profiles_dedupes_and_skips_known(tmp_path):
    pm = _make_pm(tmp_path)
    _seed_profile(pm, "alpha")

    wb = Workbook()
    ws = wb.active
    ws.title = SHEET_NAME
    ws.append([PROFILE_KEY_COLUMN, "smtp.host"])
    ws.append(["alpha", "mail.a.de"])
    ws.append(["newbie", "mail.n.de"])
    ws.append(["newbie", "mail.n2.de"])
    ws.append(["second", "mail.s.de"])
    path = tmp_path / "in.xlsx"
    wb.save(str(path))

    assert list_unknown_profiles(pm, str(path)) == ["newbie", "second"]


def test_import_creates_missing_profiles_when_enabled(tmp_path):
    pm = _make_pm(tmp_path)
    _seed_profile(pm, "alpha")

    wb = Workbook()
    ws = wb.active
    ws.title = SHEET_NAME
    ws.append([PROFILE_KEY_COLUMN, "smtp.host", "smtp.from_email", "sender.name"])
    ws.append(["newbie", "mail.n.de", "new@n.de", "Nora"])
    path = tmp_path / "in.xlsx"
    wb.save(str(path))

    report = import_profiles_from_xlsx(pm, str(path), create_missing=True)
    assert report.created == ["newbie"]
    assert "newbie" not in report.updated
    assert "newbie" not in report.unchanged
    assert not report.skipped_unknown
    assert not report.errors

    stored = pm._store.read_json("newbie")
    assert stored["smtp"]["host"] == "mail.n.de"
    assert stored["smtp"]["from_email"] == "new@n.de"
    assert stored["sender"]["name"] == "Nora"
    assert stored["id"]  # fresh UUID assigned on create
    # Templates seeded from bundled default
    assert (tmp_path / "profiles" / "newbie" / "email_1.txt").exists()


def test_import_without_flag_still_skips_unknown(tmp_path):
    pm = _make_pm(tmp_path)
    _seed_profile(pm, "alpha")

    wb = Workbook()
    ws = wb.active
    ws.title = SHEET_NAME
    ws.append([PROFILE_KEY_COLUMN, "smtp.host"])
    ws.append(["ghost", "mail.g.de"])
    path = tmp_path / "in.xlsx"
    wb.save(str(path))

    report = import_profiles_from_xlsx(pm, str(path))
    assert report.skipped_unknown == ["ghost"]
    assert report.created == []
    assert not pm._store.profile_exists("ghost")


def test_import_create_missing_rejects_invalid_folder_names(tmp_path):
    pm = _make_pm(tmp_path)
    _seed_profile(pm, "alpha")

    wb = Workbook()
    ws = wb.active
    ws.title = SHEET_NAME
    ws.append([PROFILE_KEY_COLUMN, "smtp.host"])
    ws.append(["bad/name", "mail.b.de"])
    ws.append(["also:bad", "mail.b.de"])
    path = tmp_path / "in.xlsx"
    wb.save(str(path))

    report = import_profiles_from_xlsx(pm, str(path), create_missing=True)
    assert report.created == []
    assert len(report.errors) == 2
    assert not pm._store.profile_exists("bad")


def test_import_copies_pdf_blanks_from_path(tmp_path):
    pm = _make_pm(tmp_path)
    _seed_profile(pm, "alpha")

    src1 = tmp_path / "letterhead p1.pdf"
    src2 = tmp_path / "letterhead p2.pdf"
    src1.write_bytes(b"%PDF-1.4 page1")
    src2.write_bytes(b"%PDF-1.4 page2")

    wb = Workbook()
    ws = wb.active
    ws.title = SHEET_NAME
    ws.append([PROFILE_KEY_COLUMN, "pdf_blank_1", "pdf_blank_2"])
    # Page-1 path quoted, as produced by Explorer's "Copy as path"
    ws.append(["alpha", f'"{src1}"', str(src2)])
    path = tmp_path / "in.xlsx"
    wb.save(str(path))

    report = import_profiles_from_xlsx(pm, str(path))
    assert report.updated == ["alpha"]
    assert not report.errors

    dest1 = tmp_path / "profiles" / "alpha" / "pdf_blank_1.pdf"
    dest2 = tmp_path / "profiles" / "alpha" / "pdf_blank_2.pdf"
    assert dest1.read_bytes() == b"%PDF-1.4 page1"
    assert dest2.read_bytes() == b"%PDF-1.4 page2"

    # The copy is independent of the source: deleting sources changes nothing
    src1.unlink()
    src2.unlink()
    assert dest1.exists() and dest2.exists()


def test_import_pdf_blank_bad_path_or_extension_is_reported(tmp_path):
    pm = _make_pm(tmp_path)
    _seed_profile(pm, "alpha")

    not_pdf = tmp_path / "logo.png"
    not_pdf.write_bytes(b"png")

    wb = Workbook()
    ws = wb.active
    ws.title = SHEET_NAME
    ws.append([PROFILE_KEY_COLUMN, "pdf_blank_1", "pdf_blank_2"])
    ws.append(["alpha", str(tmp_path / "missing.pdf"), str(not_pdf)])
    path = tmp_path / "in.xlsx"
    wb.save(str(path))

    report = import_profiles_from_xlsx(pm, str(path))
    assert report.unchanged == ["alpha"]
    assert len(report.errors) == 2
    assert any("file not found" in e for e in report.errors)
    assert any("not a .pdf" in e for e in report.errors)
    assert not (tmp_path / "profiles" / "alpha" / "pdf_blank_1.pdf").exists()
    assert not (tmp_path / "profiles" / "alpha" / "pdf_blank_2.pdf").exists()


def test_export_leaves_pdf_blank_columns_empty(tmp_path):
    pm = _make_pm(tmp_path)
    _seed_profile(pm, "alpha")
    # Even with a stored blank, the export cell stays empty (no source path)
    blank = tmp_path / "b.pdf"
    blank.write_bytes(b"%PDF")
    pm.save_blank_pdf("alpha", str(blank), 1)

    out = tmp_path / "p.xlsx"
    export_profiles_to_xlsx(pm, str(out))
    ws = load_workbook(str(out))[SHEET_NAME]
    headers = [c.value for c in ws[1]]
    assert "pdf_blank_1" in headers and "pdf_blank_2" in headers
    row = [c.value for c in ws[2]]
    assert row[headers.index("pdf_blank_1")] in (None, "")
    assert row[headers.index("pdf_blank_2")] in (None, "")


def test_import_template_txt_and_raw_signature(tmp_path):
    pm = _make_pm(tmp_path)
    _seed_profile(pm, "alpha")

    tpl = tmp_path / "mail one.txt"
    tpl.write_text("Sehr geehrte Damen, Grüße {firma}", encoding="utf-8")

    wb = Workbook()
    ws = wb.active
    ws.title = SHEET_NAME
    ws.append([PROFILE_KEY_COLUMN, "email_1", "signature_html"])
    ws.append(["alpha", f'"{tpl}"', "<p>Mit freundlichen Grüßen<br><b>Max</b></p>"])
    path = tmp_path / "in.xlsx"
    wb.save(str(path))

    report = import_profiles_from_xlsx(pm, str(path))
    assert report.updated == ["alpha"]
    assert not report.errors

    stored_tpl = (tmp_path / "profiles" / "alpha" / "email_1.txt")
    assert stored_tpl.read_text("utf-8") == "Sehr geehrte Damen, Grüße {firma}"
    sig = (tmp_path / "profiles" / "alpha" / "signature.html")
    assert sig.read_text("utf-8") == "<p>Mit freundlichen Grüßen<br><b>Max</b></p>"

    # Reimporting identical content is a no-op → unchanged
    report2 = import_profiles_from_xlsx(pm, str(path))
    assert report2.unchanged == ["alpha"]
    assert report2.updated == []


def test_import_template_txt_cp1252_fallback_warns(tmp_path):
    pm = _make_pm(tmp_path)
    _seed_profile(pm, "alpha")

    tpl = tmp_path / "letter.txt"
    tpl.write_bytes("Schöne Grüße".encode("cp1252"))  # not valid UTF-8

    wb = Workbook()
    ws = wb.active
    ws.title = SHEET_NAME
    ws.append([PROFILE_KEY_COLUMN, "letter_1"])
    ws.append(["alpha", str(tpl)])
    path = tmp_path / "in.xlsx"
    wb.save(str(path))

    report = import_profiles_from_xlsx(pm, str(path))
    assert report.updated == ["alpha"]
    assert any("Windows-1252" in w for w in report.warnings)
    stored = (tmp_path / "profiles" / "alpha" / "letter_1.txt").read_text("utf-8")
    assert stored == "Schöne Grüße"


def test_import_template_rejects_wrong_extension_and_missing(tmp_path):
    pm = _make_pm(tmp_path)
    _seed_profile(pm, "alpha")

    docx = tmp_path / "mail.docx"
    docx.write_bytes(b"zip")

    wb = Workbook()
    ws = wb.active
    ws.title = SHEET_NAME
    ws.append([PROFILE_KEY_COLUMN, "email_1", "contact_max"])
    ws.append(["alpha", str(docx), str(tmp_path / "nope.txt")])
    path = tmp_path / "in.xlsx"
    wb.save(str(path))

    report = import_profiles_from_xlsx(pm, str(path))
    assert report.unchanged == ["alpha"]
    assert len(report.errors) == 2
    assert any("looks like a file path" in e for e in report.errors)
    assert any("file not found" in e for e in report.errors)
    assert not (tmp_path / "profiles" / "alpha" / "email_1.txt").exists()


def test_import_template_content_directly_in_cell(tmp_path):
    pm = _make_pm(tmp_path)
    _seed_profile(pm, "alpha")

    body = "Sehr geehrte Damen und Herren,\n\nGrüße aus {firma}.\n\nMfG"
    wb = Workbook()
    ws = wb.active
    ws.title = SHEET_NAME
    ws.append([PROFILE_KEY_COLUMN, "letter_1"])
    ws.append(["alpha", body])
    path = tmp_path / "in.xlsx"
    wb.save(str(path))

    report = import_profiles_from_xlsx(pm, str(path))
    assert report.updated == ["alpha"]
    assert not report.errors
    stored = (tmp_path / "profiles" / "alpha" / "letter_1.txt").read_text("utf-8")
    assert stored == body

    # Reimport of the identical file → unchanged
    report2 = import_profiles_from_xlsx(pm, str(path))
    assert report2.unchanged == ["alpha"]


def test_export_adds_instruction_sheet_first_without_breaking_import(tmp_path):
    pm = _make_pm(tmp_path)
    _seed_profile(pm, "alpha")

    out = tmp_path / "p.xlsx"
    export_profiles_to_xlsx(pm, str(out))

    wb = load_workbook(str(out))
    # Instructions sheet exists and is first (what opens by default)
    assert wb.sheetnames[0] == INSTRUCTIONS_SHEET_NAME
    assert SHEET_NAME in wb.sheetnames
    assert wb[INSTRUCTIONS_SHEET_NAME]["A1"].value.startswith("Lead Campaign Platform")

    # Import still finds the data sheet by name despite the reordering
    report = import_profiles_from_xlsx(pm, str(out))
    assert report.unchanged == ["alpha"]
    assert not report.errors


def test_export_import_full_text_roundtrip_is_noop(tmp_path):
    pm = _make_pm(tmp_path)
    _seed_profile(pm, "alpha")
    pm.save_template_text("alpha", "email_1.txt", "Hallo {firma},\nZeile 2")
    pm.save_signature("alpha", "<p>Sig — Grüße</p>")

    out = tmp_path / "p.xlsx"
    export_profiles_to_xlsx(pm, str(out))
    report = import_profiles_from_xlsx(pm, str(out))
    assert report.unchanged == ["alpha"]
    assert not report.errors


def test_import_signature_images_into_fixed_slots(tmp_path, monkeypatch):
    import shared.signature_builder as sb
    monkeypatch.setattr(sb, "get_app_data_dir", lambda: tmp_path)

    pm = _make_pm(tmp_path)
    _seed_profile(pm, "alpha")

    img1 = tmp_path / "logo firm.png"
    img3 = tmp_path / "banner.jpg"
    img1.write_bytes(b"\x89PNG fake")
    img3.write_bytes(b"\xff\xd8 fake jpg")

    wb = Workbook()
    ws = wb.active
    ws.title = SHEET_NAME
    ws.append([PROFILE_KEY_COLUMN, "signature_img_1", "signature_img_3"])
    ws.append(["alpha", f'"{img1}"', str(img3)])
    path = tmp_path / "in.xlsx"
    wb.save(str(path))

    report = import_profiles_from_xlsx(pm, str(path))
    assert report.updated == ["alpha"]
    assert not report.errors

    profile_dir = tmp_path / "profiles" / "alpha"
    assert (profile_dir / "sig_image_1.png").read_bytes() == b"\x89PNG fake"
    assert (profile_dir / "sig_image_3.jpg").read_bytes() == b"\xff\xd8 fake jpg"
    assert not (profile_dir / "sig_image_2.png").exists()

    # Replacing slot 1 with a different extension removes the old file
    new1 = tmp_path / "new.webp"
    new1.write_bytes(b"webp")
    ws.cell(row=2, column=2, value=str(new1))
    wb.save(str(path))
    report2 = import_profiles_from_xlsx(pm, str(path))
    assert report2.updated == ["alpha"]
    assert (profile_dir / "sig_image_1.webp").exists()
    assert not (profile_dir / "sig_image_1.png").exists()


def test_import_signature_image_bad_ext_or_missing(tmp_path, monkeypatch):
    import shared.signature_builder as sb
    monkeypatch.setattr(sb, "get_app_data_dir", lambda: tmp_path)

    pm = _make_pm(tmp_path)
    _seed_profile(pm, "alpha")

    pdf = tmp_path / "doc.pdf"
    pdf.write_bytes(b"%PDF")

    wb = Workbook()
    ws = wb.active
    ws.title = SHEET_NAME
    ws.append([PROFILE_KEY_COLUMN, "signature_img_1", "signature_img_2"])
    ws.append(["alpha", str(pdf), str(tmp_path / "nope.png")])
    path = tmp_path / "in.xlsx"
    wb.save(str(path))

    report = import_profiles_from_xlsx(pm, str(path))
    assert report.unchanged == ["alpha"]
    assert len(report.errors) == 2
    assert any("not a supported image" in e for e in report.errors)
    assert any("file not found" in e for e in report.errors)


def test_import_pointing_at_own_stored_copy_is_a_safe_noop(tmp_path, monkeypatch):
    """A cell aimed at the profile's own copy must not destroy the asset.

    save_blank_pdf copies onto itself (raises) and save_image deletes the
    slot before copying (would lose the file), so both are guarded.
    """
    import shared.signature_builder as sb
    monkeypatch.setattr(sb, "get_app_data_dir", lambda: tmp_path)

    pm = _make_pm(tmp_path)
    _seed_profile(pm, "alpha")

    src_pdf = tmp_path / "blank.pdf"
    src_pdf.write_bytes(b"%PDF payload")
    src_img = tmp_path / "logo.png"
    src_img.write_bytes(b"\x89PNG payload")
    pm.save_blank_pdf("alpha", str(src_pdf), 1)
    pm.save_signature_image("alpha", str(src_img), index=1)

    stored_pdf = tmp_path / "profiles" / "alpha" / "pdf_blank_1.pdf"
    stored_img = tmp_path / "profiles" / "alpha" / "sig_image_1.png"
    assert stored_pdf.exists() and stored_img.exists()

    wb = Workbook()
    ws = wb.active
    ws.title = SHEET_NAME
    ws.append([PROFILE_KEY_COLUMN, "pdf_blank_1", "signature_img_1"])
    ws.append(["alpha", str(stored_pdf), str(stored_img)])
    path = tmp_path / "in.xlsx"
    wb.save(str(path))

    report = import_profiles_from_xlsx(pm, str(path))
    assert not report.errors
    assert report.unchanged == ["alpha"]
    # Both assets survive intact
    assert stored_pdf.read_bytes() == b"%PDF payload"
    assert stored_img.read_bytes() == b"\x89PNG payload"


def test_export_writes_text_content_but_not_binary_columns(tmp_path):
    pm = _make_pm(tmp_path)
    _seed_profile(pm, "alpha")
    pm.save_template_text("alpha", "email_1.txt", "Hallo {firma},\nZeile 2")
    pm.save_signature("alpha", "<p>Sig</p>")
    blank = tmp_path / "b.pdf"
    blank.write_bytes(b"%PDF")
    pm.save_blank_pdf("alpha", str(blank), 1)

    out = tmp_path / "p.xlsx"
    export_profiles_to_xlsx(pm, str(out))
    ws = load_workbook(str(out))[SHEET_NAME]
    headers = [c.value for c in ws[1]]
    row = [c.value for c in ws[2]]

    # Template/signature content is exported (full text snapshot)
    assert row[headers.index("email_1")] == "Hallo {firma},\nZeile 2"
    assert row[headers.index("signature_html")] == "<p>Sig</p>"
    # Never-imported template stays empty
    assert row[headers.index("letter_2")] in (None, "")
    # Binary asset columns stay empty even when files exist in the profile
    for col in ("pdf_blank_1", "pdf_blank_2",
                "signature_img_1", "signature_img_2", "signature_img_3"):
        assert row[headers.index(col)] in (None, "")


def test_export_skips_content_over_excel_cell_limit(tmp_path):
    pm = _make_pm(tmp_path)
    _seed_profile(pm, "alpha")
    pm.save_template_text("alpha", "email_1.txt", "x" * 40000)

    out = tmp_path / "p.xlsx"
    export_profiles_to_xlsx(pm, str(out))
    ws = load_workbook(str(out))[SHEET_NAME]
    headers = [c.value for c in ws[1]]
    row = [c.value for c in ws[2]]
    assert row[headers.index("email_1")] in (None, "")  # empty = keep, not truncated


def test_export_is_utf8_safe_and_json_stays_valid(tmp_path):
    """Umlauts survive the full export→import cycle."""
    pm = _make_pm(tmp_path)
    _seed_profile(pm, "umlaut", campaign={"email_subject": "Grüße für Müller",
                                          "terminlink": ""})

    out = tmp_path / "p.xlsx"
    export_profiles_to_xlsx(pm, str(out))

    wb = load_workbook(str(out))
    ws = wb[SHEET_NAME]
    headers = [c.value for c in ws[1]]
    subj_idx = headers.index("campaign.email_subject") + 1
    ws.cell(row=2, column=subj_idx, value="Schöne Grüße")
    wb.save(str(out))

    report = import_profiles_from_xlsx(pm, str(out))
    assert report.updated == ["umlaut"]
    raw = (tmp_path / "profiles" / "umlaut" / "profile.json").read_text("utf-8")
    assert json.loads(raw)["campaign"]["email_subject"] == "Schöne Grüße"


# =============================================================================
# campaign.lead_mode — a fixed-choice column
# =============================================================================


def test_lead_mode_round_trips(tmp_path):
    pm = _make_pm(tmp_path)
    _seed_profile(pm, "alpha")

    wb = Workbook()
    ws = wb.active
    ws.title = SHEET_NAME
    ws.append([PROFILE_KEY_COLUMN, "campaign.lead_mode"])
    ws.append(["alpha", "email_only"])
    path = tmp_path / "in.xlsx"
    wb.save(str(path))

    report = import_profiles_from_xlsx(pm, str(path))
    assert report.updated == ["alpha"]
    assert not report.errors
    assert pm._store.read_json("alpha")["campaign"]["lead_mode"] == "email_only"


def test_an_unknown_lead_mode_is_reported_and_the_profile_keeps_its_own(tmp_path):
    # A silent fallback here would switch a firm's whole campaign behaviour on
    # a typo, so the cell is an error and the stored value stays put.
    pm = _make_pm(tmp_path)
    _seed_profile(pm, "alpha", campaign={"lead_mode": "email_only"})

    wb = Workbook()
    ws = wb.active
    ws.title = SHEET_NAME
    ws.append([PROFILE_KEY_COLUMN, "campaign.lead_mode"])
    ws.append(["alpha", "E-Mail only"])
    path = tmp_path / "in.xlsx"
    wb.save(str(path))

    report = import_profiles_from_xlsx(pm, str(path))
    assert any("lead_mode" in e for e in report.errors), report.errors
    assert pm._store.read_json("alpha")["campaign"]["lead_mode"] == "email_only"


def test_an_empty_lead_mode_cell_keeps_the_current_value(tmp_path):
    pm = _make_pm(tmp_path)
    _seed_profile(pm, "alpha", campaign={"lead_mode": "email_only"})

    wb = Workbook()
    ws = wb.active
    ws.title = SHEET_NAME
    ws.append([PROFILE_KEY_COLUMN, "campaign.lead_mode"])
    ws.append(["alpha", ""])
    path = tmp_path / "in.xlsx"
    wb.save(str(path))

    import_profiles_from_xlsx(pm, str(path))
    assert pm._store.read_json("alpha")["campaign"]["lead_mode"] == "email_only"


# ---------------------------------------------------------------------------
# Reply mailbox (smtp.imap_*) — optional columns, per profile
# ---------------------------------------------------------------------------

_REPLY_KEYS = ("smtp.imap_host", "smtp.imap_user", "smtp.imap_password")


def _import_rows(tmp_path, pm, headers, *rows):
    wb = Workbook()
    ws = wb.active
    ws.title = SHEET_NAME
    ws.append([PROFILE_KEY_COLUMN, *headers])
    for row in rows:
        ws.append(list(row))
    path = tmp_path / "reply.xlsx"
    wb.save(str(path))
    return import_profiles_from_xlsx(pm, str(path))


def test_export_has_empty_reply_columns_and_explains_them(tmp_path):
    pm = _make_pm(tmp_path)
    _seed_profile(pm, "alpha")  # written before the setting existed
    out = tmp_path / "p.xlsx"
    export_profiles_to_xlsx(pm, str(out))
    wb = load_workbook(str(out))
    ws = wb[SHEET_NAME]
    headers = [c.value for c in ws[1]]
    row = [c.value for c in ws[2]]
    for key in _REPLY_KEYS:
        assert key in headers
        assert row[headers.index(key)] in (None, "")
    how_to = " ".join(str(c.value or "") for c in wb[INSTRUCTIONS_SHEET_NAME]["A"])
    assert "Antwort-Postfach" in how_to


def test_import_sets_reply_mailbox_and_empty_cells_keep_it(tmp_path):
    pm = _make_pm(tmp_path)
    _seed_profile(pm, "alpha")
    report = _import_rows(tmp_path, pm, ["smtp.imap_user", "smtp.imap_password"],
                          ["alpha", "max@a.de", "pw-max"])
    assert report.updated == ["alpha"] and not report.errors and not report.warnings
    smtp = pm._store.read_json("alpha")["smtp"]
    assert (smtp["imap_user"], smtp["imap_password"]) == ("max@a.de", "pw-max")
    assert (smtp["user"], smtp["password"]) == ("mb@a.de", "secret")  # postman untouched

    _import_rows(tmp_path, pm, ["smtp.imap_user", "smtp.imap_password", "smtp.from_name"],
                 ["alpha", "", "", "Max B"])
    smtp = pm._store.read_json("alpha")["smtp"]
    assert (smtp["imap_user"], smtp["imap_password"]) == ("max@a.de", "pw-max")
    assert smtp["from_name"] == "Max B"


def test_old_file_without_reply_columns_imports_unchanged(tmp_path):
    pm = _make_pm(tmp_path)
    _seed_profile(pm, "alpha")
    report = _import_rows(tmp_path, pm, ["smtp.host"], ["alpha", "mail.new.de"])
    assert not report.errors and not report.warnings
    smtp = pm._store.read_json("alpha")["smtp"]
    assert smtp["host"] == "mail.new.de" and "imap_user" not in smtp


def test_reply_login_without_password_warns(tmp_path):
    pm = _make_pm(tmp_path)
    _seed_profile(pm, "alpha")
    report = _import_rows(tmp_path, pm, ["smtp.imap_user"], ["alpha", "max@a.de"])
    assert any("imap_password" in w for w in report.warnings)


def test_imported_reply_mailbox_reaches_the_scan(tmp_path):
    """The bulk way to point ONE firm at its own reply mailbox.

    It used to be checked through the followup gate, which refused any profile
    without these columns; that gate is gone (the sending account's mailbox is
    where the forwarded aliases arrive), so what matters is that the imported
    values are what a scan would actually log in with.
    """
    from shared.reply_mailbox import resolve_for_profile

    pm = _make_pm(tmp_path)
    _seed_profile(pm, "alpha")  # postman mb@a.de, From max@a.de

    inherited = resolve_for_profile(pm.load_profile("alpha"))
    assert inherited.user == "mb@a.de", "no override yet: the postman's own mailbox"

    _import_rows(tmp_path, pm, ["smtp.imap_user", "smtp.imap_password"],
                 ["alpha", "max@a.de", "pw-max"])

    profile = pm.load_profile("alpha")
    smtp = profile["smtp"]
    assert (smtp["imap_user"], smtp["imap_password"]) == ("max@a.de", "pw-max")
    overridden = resolve_for_profile(profile)
    assert (overridden.user, overridden.password) == ("max@a.de", "pw-max")
