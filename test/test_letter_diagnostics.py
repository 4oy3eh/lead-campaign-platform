#!/usr/bin/env python3
"""Tests for letter defect reporting and the refusal to send a broken letter.

The rule under test: a letter whose recipient would receive something wrong is
never handed back to the sender. Every stage records into one report and
``generate_pdf_letters`` raises rather than returning a defective attachment.
"""

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from workers.letter_diagnostics import (  # noqa: E402
    LetterDefect,
    LetterReport,
    Severity,
    new_report,
)
from workers.address_block import AddressField, MM, fit_address_lines  # noqa: E402

FIELD = AddressField(
    width=80 * MM, line_height=14.4, reserved_height=137.54,
    font="Helvetica", font_size=12, max_name_lines=2,
)


# =============================================================================
# LetterReport
# =============================================================================


def test_a_fresh_report_is_ok():
    assert LetterReport().ok


def test_an_error_blocks_but_a_warning_does_not():
    report = LetterReport()
    report.warn("w", "degraded")
    assert report.ok
    report.error("e", "broken")
    assert not report.ok
    assert [i.code for i in report.blocking] == ["e"]
    assert [i.code for i in report.warnings] == ["w"]


def test_info_is_neither():
    report = LetterReport()
    report.info("i", "noted")
    assert report.ok
    assert report.warnings == []


def test_identical_findings_are_recorded_once():
    # Both letters of a pair share one report and hit the same faults.
    report = LetterReport()
    for _ in range(3):
        report.error("blank_1_missing", "no letterhead", "profile X")
    assert len(report.issues) == 1


def test_findings_differing_in_detail_are_both_kept():
    report = LetterReport()
    report.error("x", "same message", "first")
    report.error("x", "same message", "second")
    assert len(report.issues) == 2


def test_summary_names_the_fault_and_the_company():
    report = LetterReport(company="Muster GmbH")
    report.error("blank_1_missing", "no letterhead", "upload it")
    text = report.summary()
    assert "Muster GmbH" in text
    assert "no letterhead" in text
    assert "upload it" in text


def test_summary_is_empty_when_nothing_blocks():
    report = LetterReport(company="Muster GmbH")
    report.warn("w", "degraded")
    assert report.summary() == ""


def test_summary_caps_the_list_but_says_how_many_more():
    report = LetterReport()
    for i in range(7):
        report.error(f"code_{i}", f"fault {i}")
    text = report.summary(limit=2)
    assert "and 5 more" in text


def test_has_finds_a_code_at_any_severity():
    report = LetterReport()
    report.warn("address_line_shortened", "cut")
    assert report.has("address_line_shortened")
    assert not report.has("nope")


def test_new_report_is_labelled_with_the_company():
    assert new_report({"firma": "Muster GmbH"}).company == "Muster GmbH"
    assert new_report(None).company == ""


def test_severity_order_is_meaningful():
    assert Severity.INFO < Severity.WARNING < Severity.ERROR


def test_letter_defect_carries_the_report_and_reads_well():
    report = LetterReport(company="Muster GmbH")
    report.error("body_empty", "the letter body is empty")
    exc = LetterDefect(report)
    assert exc.report is report
    assert "Muster GmbH" in str(exc)
    assert "body is empty" in str(exc)


# =============================================================================
# address_block reports into it
# =============================================================================


def test_dropping_address_lines_is_blocking():
    # Losing a line loses part of the postal address — undeliverable.
    report = LetterReport()
    fit_address_lines([f"Zeile {i}" for i in range(40)], FIELD, report)
    assert report.has("address_lines_dropped")
    assert not report.ok


def test_a_normal_block_reports_nothing():
    report = LetterReport()
    fit_address_lines(
        ["Muster GmbH", "Herr Max Mustermann", "Hauptstr. 1", "44137 Dortmund"],
        FIELD, report,
    )
    assert report.issues == []


def test_a_wrapped_name_is_information_not_a_fault():
    report = LetterReport()
    fit_address_lines(
        ["Gütegemeinschaft für Blitzschutzsysteme e.V.", "44137 Dortmund"],
        FIELD, report,
    )
    assert report.ok
    assert report.has("address_line_wrapped")


def test_a_name_that_had_to_be_cut_is_a_warning():
    report = LetterReport()
    monster = " ".join(["Bundesfachverband"] * 12)
    fit_address_lines([monster], FIELD, report)
    assert report.ok, "a shortened name is degraded, not undeliverable"
    assert report.has("address_line_shortened")


def test_fit_address_lines_still_works_without_a_report():
    assert fit_address_lines(["Muster GmbH"], FIELD) == ["Muster GmbH"]


# =============================================================================
# End to end: the gate refuses to hand back a broken letter
# =============================================================================

_COMPANY = {
    "firma": "Muster GmbH", "ceo_gender": "Herr", "ceo_name": "Max Mustermann",
    "strasse": "Hauptstr. 1", "plz": "44137", "ort": "Dortmund",
    "letter_1_body": "Sehr geehrter Herr Mustermann,\n\nKurz.\n\nGruss",
    "letter_2_body": "Sehr geehrter Herr Mustermann,\n\nKurz.\n\nGruss",
}


def _write_blank(path: Path, header: str) -> None:
    """Write a one-page A4 letterhead whose address field is empty.

    Args:
        path: Destination PDF path.
        header: Text drawn in the top-right corner, clear of the address field.
    """
    from reportlab.lib.pagesizes import A4
    from reportlab.pdfgen import canvas as _canvas

    doc = _canvas.Canvas(str(path), pagesize=A4)
    if header:
        doc.setFont("Helvetica", 9)
        doc.drawRightString(A4[0] - 40, A4[1] - 40, header)
    doc.showPage()
    doc.save()


@pytest.fixture
def profile(tmp_path, monkeypatch):
    """A throwaway profile directory with a letterhead and an address template."""
    app_dir = tmp_path
    profiles = app_dir / "profiles" / "testprofile"
    profiles.mkdir(parents=True)
    (profiles / "address.txt").write_text(
        "{firma}\n{ceo_gender} {ceo_name}\n{strasse}\n{plz} {ort}", encoding="utf-8"
    )
    # Build a clean letterhead rather than copying a real one: a blank that
    # already carries text where the recipient block goes is itself a defect
    # (see test_a_letterhead_with_its_own_address_is_refused).
    _write_blank(profiles / "pdf_blank_1.pdf", "Musterfirma GmbH")
    _write_blank(profiles / "pdf_blank_2.pdf", "")

    # PDFConfig imports get_app_data_dir lazily, so the patch goes where it
    # is defined; no raising=False, a stale target must fail loudly.
    monkeypatch.setattr("shared.paths.get_app_data_dir", lambda: app_dir)
    return profiles


def _generate(profile, out_dir, **overrides):
    from workers.pdf_generator import generate_pdf_letters

    data = {**_COMPANY, **overrides}
    report = new_report(data)
    paths = generate_pdf_letters(
        data, str(out_dir), profile_name="testprofile", report=report
    )
    return paths, report


def test_a_healthy_letter_is_returned(profile, tmp_path):
    paths, report = _generate(profile, tmp_path / "out")
    assert len(paths) == 2
    assert report.ok


def test_a_letter_with_no_letterhead_is_refused(profile, tmp_path):
    (profile / "pdf_blank_1.pdf").unlink()
    with pytest.raises(LetterDefect) as excinfo:
        _generate(profile, tmp_path / "out")
    assert excinfo.value.report.has("blank_1_missing")
    assert "letterhead" in str(excinfo.value)


def test_an_empty_body_is_refused(profile, tmp_path):
    with pytest.raises(LetterDefect) as excinfo:
        _generate(profile, tmp_path / "out", letter_1_body="", letter_2_body="")
    assert excinfo.value.report.has("body_empty")


def test_a_template_naming_a_field_that_does_not_exist_is_refused(profile, tmp_path):
    # The engine renders the unknown field to nothing, so the line would just
    # vanish from every posted address — silent until someone reads a letter.
    (profile / "address.txt").write_text(
        "{firma}\n{nonexistent_field}\n{plz} {ort}", encoding="utf-8"
    )
    with pytest.raises(LetterDefect) as excinfo:
        _generate(profile, tmp_path / "out")
    assert excinfo.value.report.has("address_placeholder_unknown")


def test_an_empty_value_for_a_real_field_only_warns(profile, tmp_path):
    # Data gap, not a template fault: the letter is still correct.
    _paths, report = _generate(profile, tmp_path / "out", strasse="")
    assert report.ok
    assert report.has("address_placeholder_empty")


def test_an_address_template_too_long_is_refused(profile, tmp_path):
    (profile / "address.txt").write_text(
        "\n".join(f"Zeile {i}" for i in range(30)), encoding="utf-8"
    )
    with pytest.raises(LetterDefect) as excinfo:
        _generate(profile, tmp_path / "out")
    assert excinfo.value.report.has("address_lines_dropped")


def test_a_static_address_block_is_accepted(profile, tmp_path):
    (profile / "address.txt").write_text(
        "Marketing Team\nPostfach 1234\n44137 Dortmund", encoding="utf-8"
    )
    _paths, report = _generate(profile, tmp_path / "out")
    assert report.ok


def test_strict_false_returns_the_flawed_letter_for_previews(profile, tmp_path):
    (profile / "pdf_blank_1.pdf").unlink()
    from workers.pdf_generator import generate_pdf_letters

    report = new_report(_COMPANY)
    paths = generate_pdf_letters(
        dict(_COMPANY), str(tmp_path / "out"),
        profile_name="testprofile", report=report, strict=False,
    )
    assert len(paths) == 2
    assert not report.ok, "the fault is still reported, just not raised"


def test_a_letterhead_with_its_own_address_is_refused(profile, tmp_path):
    # Found in production: the active profile's blank was a scanned 2015
    # invoice that still carried its own recipient ("ELFION Consulting AG /
    # Buchhaltung / …"). Our block merges straight on top, so every letter went
    # out showing two addressees. The blank is present and merges fine, so
    # nothing else could catch it.
    from reportlab.lib.pagesizes import A4
    from reportlab.pdfgen import canvas as _canvas

    path = profile / "pdf_blank_1.pdf"
    doc = _canvas.Canvas(str(path), pagesize=A4)
    doc.setFont("Helvetica", 10)
    for i, line in enumerate(
        ["Fremdfirma AG", "Buchhaltung", "Im Mustergrund 21", "12345 Musterstadt"]
    ):
        # 57mm down the page, in the left column — inside the address field.
        doc.drawString(51, A4[1] - (57 + i * 4) * 2.83465, line)
    doc.showPage()
    doc.save()

    with pytest.raises(LetterDefect) as excinfo:
        _generate(profile, tmp_path / "out")
    assert excinfo.value.report.has("blank_has_own_address")
    assert "two addressees" in str(excinfo.value)


def test_a_return_address_line_above_the_block_is_allowed(profile, tmp_path):
    # DIN 5008 puts a small Absenderzeile at 45–50mm, just above the recipient
    # block. That is normal letterhead, not a collision.
    from reportlab.lib.pagesizes import A4
    from reportlab.pdfgen import canvas as _canvas

    path = profile / "pdf_blank_1.pdf"
    doc = _canvas.Canvas(str(path), pagesize=A4)
    doc.setFont("Helvetica", 6)
    doc.drawString(51, A4[1] - 48 * 2.83465, "Musterfirma GmbH · Postfach 1 · 44137 Dortmund")
    doc.showPage()
    doc.save()

    _paths, report = _generate(profile, tmp_path / "out")
    assert not report.has("blank_has_own_address")


def test_the_right_hand_contact_column_is_not_a_collision(profile, tmp_path):
    # Letterheads carry phone/email down the right margin at the same height.
    from reportlab.lib.pagesizes import A4
    from reportlab.pdfgen import canvas as _canvas

    path = profile / "pdf_blank_1.pdf"
    doc = _canvas.Canvas(str(path), pagesize=A4)
    doc.setFont("Helvetica", 8)
    for i, line in enumerate(["Telefon +49 231 1", "info@example.de"]):
        doc.drawString(A4[0] - 120, A4[1] - (58 + i * 4) * 2.83465, line)
    doc.showPage()
    doc.save()

    _paths, report = _generate(profile, tmp_path / "out")
    assert not report.has("blank_has_own_address")


def test_margins_come_from_the_profile_or_else_from_the_app(tmp_path, monkeypatch, make_config):
    """PDFConfig asks the app's config object, it does not open config.json."""
    from workers.pdf_generator import PDFConfig

    monkeypatch.setattr("shared.paths.get_app_data_dir", lambda: tmp_path)
    profile = tmp_path / "profiles" / "Firma A"
    profile.mkdir(parents=True)
    (profile / "profile.json").write_text('{"pdf_margins": {"margin_left_mm": 40}}',
                                          encoding="utf-8")
    config = make_config({"active_profile": "Firma A", "pdf": {"margin_left_mm": 33}})

    def left_mm(**kwargs) -> float:
        return round(PDFConfig(**kwargs).margin_left / 2.8346, 3)

    assert left_mm(app_config=config) == 40  # the active profile
    assert left_mm(app_config=config, profile_name="Firma B") == 33
    config.settings.pdf.margin_left_mm = 20
    assert left_mm(app_config=config, profile_name="Firma B") == 20
    (tmp_path / "profiles" / "Firma C").mkdir()
    (tmp_path / "profiles" / "Firma C" / "profile.json").write_text("{}", encoding="utf-8")
    assert left_mm(app_config=config, profile_name="Firma C") == 25  # not Firma A's
