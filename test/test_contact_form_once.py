"""A contact form that may have arrived is not submitted a second time.

The real engine and both of its callers, on a fake browser. Nothing is opened.
"""

from __future__ import annotations

import json
import os
from collections.abc import Callable
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PyQt6 import QtWidgets  # noqa: E402

from shared.delivery_outcome import MAY_HAVE_ARRIVED  # noqa: E402
from shared.i18n import tr  # noqa: E402
from shared.i18n_keys import K  # noqa: E402
from workers.contact_form_sender import ContactFormSender  # noqa: E402
from workers.email_worker import EmailWorker  # noqa: E402
from workers.worker_base import UNRECORDED_SENDS_LOG, WorkerBase  # noqa: E402

_APP = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])

FORM = {
    "status": "ready", "form_status": "ready", "form_action": "/send", "form_method": "post",
    "form_fields": {"text": {"type": "textarea", "purpose": "message"}},
    "contact_page_url": "https://firma.example/kontakt",
}
COMPANY = {**FORM, "company_id": 1, "name": "Muster GmbH", "website": "https://firma.example",
           "contact_max": "Guten Tag"}
SENT = {"ok": True, "reason": "cf7_sent", "text": "Danke"}
REFUSED = {"ok": False, "reason": "cf7_fail", "text": "Pflichtfeld fehlt"}


class Site:
    """The firm's page. Each submit click gets the next of *answers*."""

    def __init__(self, answers: list[dict | Exception], before_click: Exception | None) -> None:
        self.answers = answers
        self.clicks = 0
        self.on_click: Callable[[], None] = lambda: None
        self.page = MagicMock(url=COMPANY["contact_page_url"])
        self.page.expect_navigation.return_value.__exit__.return_value = False
        self.page.locator.side_effect = self._locator
        self.page.evaluate.side_effect = self._evaluate
        self.page.wait_for_selector.side_effect = before_click

    def _locator(self, selector: str) -> MagicMock:
        element = MagicMock()
        if 'type="submit"' in selector:
            element.first.click.side_effect = self._click
        return element

    def _click(self, **_kwargs: object) -> None:
        self.clicks += 1
        self.on_click()

    def _evaluate(self, script: str) -> object:
        if "contact-message" not in script:
            return "kontakt"
        answer = self.answers[self.clicks - 1]
        if isinstance(answer, Exception):
            raise answer
        return answer


def _context(page: MagicMock) -> MagicMock:
    """A new browser context, as each ``new_context`` call gives, that opens *page*.

    Limited to what the engine and playwright-stealth use: a bare MagicMock
    answers every ``hasattr``, so stealth would take each context for one it
    had already patched, warn and skip it.
    """
    context = MagicMock(spec=["new_page", "add_init_script"])
    context.new_page.return_value = page
    return context


@pytest.fixture
def open_site(monkeypatch: pytest.MonkeyPatch) -> Callable[..., Site]:
    """Install a :class:`Site` in place of the browser."""

    def _open(*answers: dict | Exception, before_click: Exception | None = None) -> Site:
        site = Site(list(answers), before_click)
        browser = MagicMock()
        browser.__exit__.return_value = False
        launch = browser.__enter__.return_value.chromium.launch
        launch.return_value.new_context.side_effect = lambda **_kwargs: _context(site.page)
        monkeypatch.setattr("playwright.sync_api.sync_playwright", lambda: browser)
        monkeypatch.setattr("shared.playwright_setup.is_chromium_installed", lambda: True)
        return site

    return _open


@pytest.fixture(autouse=True)
def _no_profile_files(monkeypatch: pytest.MonkeyPatch) -> None:
    """The mail campaign's profile would come from <app data>/profiles: real firms' data."""
    monkeypatch.setattr(EmailWorker, "_load_profile_data", lambda _self: {})


def _database(rows: list[tuple], failures: int = 0) -> SimpleNamespace:
    """Keeps (status, error) of every result recorded, after *failures* errors."""
    errors = [RuntimeError("server closed the connection")] * failures

    def record(_company: int, status: str, error_message: str | None = None, **_: object) -> None:
        if errors:
            raise errors.pop()
        rows.append((status, error_message))

    return SimpleNamespace(forms=SimpleNamespace(
        mark_form_result_atomic=record, upsert_contact_form=lambda *_: None))


def _form_campaign(db: SimpleNamespace, _config: object) -> tuple[object, Callable[[], None]]:
    """The worker of the Contact Forms tab."""
    worker = ContactFormSender(
        companies=[dict(COMPANY)], campaign_dates={}, db_manager=db,
        analyzer=SimpleNamespace(analyze=lambda _url, firm="": dict(FORM)), profile_sender={},
        form_subject="", request_timeout=1, delay_between_forms=0)
    return worker, worker.run


def _mail_campaign(db: SimpleNamespace, config: object) -> tuple[object, Callable[[], None]]:
    """The form an e-mail campaign submits next to each mail."""
    worker = EmailWorker(
        companies=[], config=config, gemini_config={}, smtp_config={}, campaign_settings={},
        campaign_dates={}, db_manager=db, pdf_dir="", test_mode=False, test_email="",
        send_forms=True, forms_analyzer=SimpleNamespace(analyze=lambda _url, firm="": dict(FORM)))
    return worker, lambda: worker._send_form_for_company(dict(COMPANY))


each_sender = pytest.mark.parametrize("make", [_form_campaign, _mail_campaign])


@each_sender
def test_a_browser_error_after_the_click_is_not_submitted_again(make, open_site, make_config):
    site = open_site(RuntimeError("Execution context was destroyed"), SENT)
    rows: list[tuple] = []
    _worker, run = make(_database(rows), make_config({}))
    run()
    assert site.clicks == 1
    [(status, error)] = rows
    assert status == "failed" and error.startswith(MAY_HAVE_ARRIVED)


@each_sender
def test_a_form_its_site_refused_is_submitted_once_more(make, open_site, make_config):
    site = open_site(REFUSED, SENT)
    rows: list[tuple] = []
    _worker, run = make(_database(rows), make_config({}))
    run()
    assert (site.clicks, rows) == (2, [("sent", None)])


@each_sender
def test_the_second_submit_may_have_arrived_too(make, open_site, make_config):
    site = open_site(REFUSED, RuntimeError("Target closed"))
    rows: list[tuple] = []
    _worker, run = make(_database(rows), make_config({}))
    run()
    assert site.clicks == 2
    assert rows[0][1].startswith(MAY_HAVE_ARRIVED)


@each_sender
def test_an_error_before_the_click_is_certain(make, open_site, make_config):
    site = open_site(before_click=RuntimeError("Target closed"))
    rows: list[tuple] = []
    _worker, run = make(_database(rows), make_config({}))
    run()
    assert (site.clicks, rows) == (0, [("failed", "Playwright error: Target closed")])


@each_sender
def test_stop_ends_the_retry_of_a_form(make, open_site, make_config):
    site = open_site(REFUSED, SENT)
    rows: list[tuple] = []
    worker, run = make(_database(rows), make_config({}))
    site.on_click = worker.stop
    run()
    assert site.clicks == 1
    assert [status for status, _error in rows] == ["failed"]


@each_sender
def test_a_form_started_before_stop_is_not_submitted(make, open_site, make_config):
    """No record either, so the firm can still get its form."""
    site = open_site(SENT)
    rows: list[tuple] = []
    worker, run = make(_database(rows), make_config({}))
    site.page.goto.side_effect = lambda *_, **__: worker.stop()
    run()
    assert (site.clicks, rows) == (0, [])


@each_sender
def test_stop_while_the_retry_opens_its_page(make, open_site, make_config):
    site = open_site(REFUSED, SENT)
    rows: list[tuple] = []
    worker, run = make(_database(rows), make_config({}))
    site.page.goto.side_effect = lambda *_, **__: site.clicks and worker.stop()
    run()
    assert (site.clicks, rows) == (1, [("failed", "Submit error: cf7_fail — Pflichtfeld fehlt")])


def test_a_form_waiting_for_its_page_when_stop_comes_opens_no_browser(open_site, make_config):
    """The forms of an e-mail campaign run next to it."""
    site = open_site(SENT)
    worker, run = _mail_campaign(_database([]), make_config({}))
    worker.stop()
    run()
    site.page.goto.assert_not_called()


each_delivery = pytest.mark.parametrize(
    "answer, status", [(SENT, "sent"), (RuntimeError("Target closed"), "failed")])


@each_sender
@each_delivery
def test_a_delivered_form_is_recorded_after_a_database_error(
    make, answer, status, open_site, make_config
):
    open_site(answer)
    rows: list[tuple] = []
    _worker, run = make(_database(rows, failures=1), make_config({}))
    run()
    assert [row[0] for row in rows] == [status]


@each_sender
@each_delivery
def test_a_delivered_form_the_database_refuses_is_journalled(
    make, answer, status, open_site, make_config, tmp_path, monkeypatch
):
    monkeypatch.setattr("shared.paths.get_app_data_dir", lambda: tmp_path)
    open_site(answer)
    _worker, run = make(_database([], failures=99), make_config({}))
    run()
    entry = json.loads((tmp_path / "logs" / UNRECORDED_SENDS_LOG).read_text(encoding="utf-8"))
    assert (entry["channel"], entry["company_id"]) == ("form", 1)
    assert entry["outcome"] == ("sent" if status == "sent" else f"{MAY_HAVE_ARRIVED}Target closed")


def test_a_database_error_does_not_end_the_form_run(
    open_site, make_config, tmp_path, monkeypatch
):
    monkeypatch.setattr("shared.paths.get_app_data_dir", lambda: tmp_path)
    site = open_site(SENT, SENT)
    rows: list[tuple] = []
    worker, run = _form_campaign(_database(rows, failures=2), make_config({}))
    worker.companies.append({**COMPANY, "company_id": 2})
    run()
    assert (site.clicks, rows) == (2, [("sent", None)])


@each_sender
def test_the_log_names_a_form_that_may_have_arrived(make, open_site, make_config, caplog):
    open_site(RuntimeError("Target closed"))
    _worker, run = make(_database([]), make_config({}))
    run()
    assert tr(K.status.may_have_arrived, detail="Target closed") in caplog.text
    assert MAY_HAVE_ARRIVED not in caplog.text


def test_the_contact_forms_tab_names_a_form_that_may_have_arrived():
    from ui.main_window import MainWindow

    logged: list[str] = []
    window = MainWindow.__new__(MainWindow)  # its methods, without the whole UI
    window._get_active_profile_id = lambda: "p"
    window.contact_forms_tab = SimpleNamespace(log=logged.append)
    window._on_forms_send_failed_for("p", COMPANY, f"{MAY_HAVE_ARRIVED}Target closed")
    assert logged == [f"❌ Muster GmbH: {tr(K.status.may_have_arrived, detail='Target closed')}"]


def _two_firms(first_status: str, analyze: Callable[..., dict], broken: str) -> tuple:
    """The Contact Forms tab's worker with firms 1 and 2; *broken* writes raise.

    *broken* is ``"failed"``, ``"skipped"`` or ``"upsert"``. Returns the worker
    and the (company, status) of every result recorded.
    """
    rows: list[tuple] = []

    def record(company: int, status: str, *_: object, **__: object) -> None:
        if status.startswith(broken):
            raise RuntimeError("server closed the connection")
        if status in ("sent", "failed"):  # the repository stores no skip
            rows.append((company, status))

    def upsert(*_: object) -> None:
        if broken == "upsert":
            raise RuntimeError("server closed the connection")

    db = SimpleNamespace(forms=SimpleNamespace(
        mark_form_result_atomic=record, upsert_contact_form=upsert))
    worker = ContactFormSender(
        companies=[{**COMPANY, "form_status": first_status}, {**COMPANY, "company_id": 2}],
        campaign_dates={}, db_manager=db, analyzer=SimpleNamespace(analyze=analyze),
        profile_sender={}, form_subject="", request_timeout=1, delay_between_forms=0)
    return worker, rows


def _fails(_url: str, firm: str = "") -> dict:
    raise RuntimeError("site did not answer")


@pytest.mark.parametrize("first_status, analyze, broken, answers", [
    ("ready", lambda _url, firm="": dict(FORM), "failed", (REFUSED, REFUSED, SENT)),
    ("unknown", lambda _url, firm="": {**FORM, "status": "captcha"}, "skipped", (SENT,)),
    ("unknown", lambda _url, firm="": dict(FORM), "upsert", (SENT,)),
    ("unknown", _fails, "none", (SENT,)),
], ids=["recording a failure", "recording a skip", "storing the analysis", "analysis"])
def test_an_error_with_one_firm_does_not_end_the_form_run(
    first_status, analyze, broken, answers, open_site
):
    """The firm whose preparation failed is not submitted."""
    site = open_site(*answers)
    worker, rows = _two_firms(first_status, analyze, broken)
    finished: list[bool] = []
    worker.done.connect(lambda: finished.append(True))
    worker.run()
    assert (site.clicks, rows, finished) == (len(answers), [(2, "sent")], [True])


def test_the_journal_log_line_names_a_form_that_may_have_arrived(tmp_path, monkeypatch, caplog):
    """The Logs tab shows that line; the journal itself keeps the stored text."""
    monkeypatch.setattr("shared.paths.get_app_data_dir", lambda: tmp_path)
    outcome = f"{MAY_HAVE_ARRIVED}Target closed"

    def write() -> None:
        raise RuntimeError("server closed the connection")

    WorkerBase.record_delivery(SimpleNamespace(), write, {"company_id": 1, "outcome": outcome})
    assert tr(K.status.may_have_arrived, detail="Target closed") in caplog.text
    assert MAY_HAVE_ARRIVED not in caplog.text
    entry = json.loads((tmp_path / "logs" / UNRECORDED_SENDS_LOG).read_text(encoding="utf-8"))
    assert entry["outcome"] == outcome
