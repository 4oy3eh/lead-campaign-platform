"""Generated letters do not outlive their message, and nothing else is touched."""

from __future__ import annotations

import os
import sys
from types import SimpleNamespace

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

import pytest  # noqa: E402

from workers import email_worker, followup_email_builder, pdf_generator  # noqa: E402
from workers.email_worker import EmailWorker  # noqa: E402
from workers.pdf_generator import discard_generated_pdfs  # noqa: E402


def _pdf(directory, name: str):
    path = directory / name
    path.write_bytes(b"%PDF-1.4")
    return path


def test_only_the_named_files_go(tmp_path):
    """The directory is shared: another profile's campaign writes here too."""
    mine = _pdf(tmp_path, "mine.pdf")
    theirs = _pdf(tmp_path, "theirs.pdf")

    discard_generated_pdfs([str(mine)])

    assert not mine.exists()
    assert theirs.exists()


def test_a_file_already_gone_is_not_an_error(tmp_path, caplog):
    discard_generated_pdfs([str(tmp_path / "gone.pdf")])

    assert caplog.records == []
    assert list(tmp_path.iterdir()) == []


def test_a_file_that_cannot_be_deleted_is_logged_and_survived(tmp_path, monkeypatch, caplog):
    def refuse(_path):
        raise PermissionError("in use")

    monkeypatch.setattr(pdf_generator.os, "remove", refuse)

    discard_generated_pdfs(["locked.pdf"])

    assert "locked.pdf" in caplog.text


def _compose(paths: list, build) -> object:
    """Run compose_email with every step but the PDF handling stubbed out."""
    stub = SimpleNamespace(
        test_mode=False,
        test_email="",
        settings={"email_subject": "s"},
        _get_letter_date_strings=lambda: ("01.01.2026", "15.01.2026"),
        _build_greeting=lambda company: None,
        _render_ai_templates=lambda company: None,
        _pdf_count=lambda: len(paths),
        _verify_body_is_sendable=lambda *a: None,
        _generate_pdfs=lambda *a: paths,
        _build_mime=build,
    )
    company = {"email": "firma@example.de", "email_1_body": "Text", "firma": "Firma"}
    return EmailWorker.compose_email(stub, company)


def test_compose_removes_the_letters_once_they_are_in_the_message(tmp_path):
    letters = [str(_pdf(tmp_path, f"{n}.pdf")) for n in (1, 2)]
    seen: list = []

    def build(*_args):
        seen.extend(os.path.exists(path) for path in letters)
        return {}

    _compose(letters, build)

    assert seen == [True, True]
    assert not any(os.path.exists(path) for path in letters)


def test_a_failed_build_leaves_no_letters_behind(tmp_path):
    letters = [str(_pdf(tmp_path, "1.pdf"))]

    def build(*_args):
        raise OSError("disk")

    with pytest.raises(OSError):
        _compose(letters, build)

    assert not os.path.exists(letters[0])


def test_email_keeps_only_the_letter_it_attaches(tmp_path, monkeypatch):
    """generate_pdf_letters always writes both, whatever pdf_count asks for."""
    first = _pdf(tmp_path, "1.pdf")
    second = _pdf(tmp_path, "2.pdf")
    monkeypatch.setattr(
        email_worker, "generate_pdf_letters",
        lambda *a, **k: (str(first), str(second)),
    )
    stub = SimpleNamespace(
        config=None,
        pdf_dir=str(tmp_path),
        campaign_dates={},
        settings={},
        pdf_profile_name=None,
        snapshot_dir=None,
        status_changed=SimpleNamespace(emit=lambda *a: None),
    )

    paths = EmailWorker._generate_pdfs(stub, {"firma": "F"}, "a", "b", 1)

    assert paths == [str(first)]
    assert first.exists()
    assert not second.exists()


def test_followup_keeps_only_the_letter_it_attaches(tmp_path, monkeypatch, make_config):
    first = _pdf(tmp_path, "1.pdf")
    second = _pdf(tmp_path, "2.pdf")
    monkeypatch.setattr(
        followup_email_builder, "generate_pdf_letters",
        lambda *a, **k: (str(first), str(second)),
    )
    monkeypatch.setattr(
        followup_email_builder, "pdf_context", lambda data: {"pdf_count": 1}
    )
    loader = SimpleNamespace(active_set="firm", get_template=lambda name: "Text")

    paths = followup_email_builder.generate_followup_pdfs(
        {"email": "a@b.de"}, str(tmp_path), {}, make_config({}), loader
    )

    assert paths == [str(first)]
    assert not second.exists()
