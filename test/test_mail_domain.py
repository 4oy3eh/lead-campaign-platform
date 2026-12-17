"""A domain is called dead only on a definite answer from DNS."""

from __future__ import annotations

import os
import sys
from types import SimpleNamespace

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

import dns.exception  # noqa: E402
import dns.resolver  # noqa: E402
import pytest  # noqa: E402

from shared import mail_domain  # noqa: E402
from shared.mail_domain import domain_accepts_mail  # noqa: E402
from workers.email_worker import EmailWorker  # noqa: E402


class _Resolver:
    """Answers from a table of (domain, record type) to a result or exception."""

    def __init__(self, answers: dict) -> None:
        self.answers = answers
        self.queries: list = []

    def resolve(self, domain: str, record_type: str):
        self.queries.append((domain, record_type))
        answer = self.answers.get((domain, record_type), dns.resolver.NoAnswer())
        if isinstance(answer, Exception):
            raise answer
        return answer


def _mx(*hosts: str) -> list:
    return [SimpleNamespace(exchange=host) for host in hosts]


@pytest.fixture
def resolver(monkeypatch):
    def install(answers: dict) -> _Resolver:
        fake = _Resolver(answers)
        monkeypatch.setattr(mail_domain, "_make_resolver", lambda: fake)
        return fake

    return install


def test_a_domain_with_a_mail_server_is_fine(resolver):
    resolver({("firma.de", "MX"): _mx("mail.firma.de.")})

    assert domain_accepts_mail("info@firma.de") is True


def test_a_domain_that_does_not_exist_is_dead(resolver):
    resolver({("weg.de", "MX"): dns.resolver.NXDOMAIN()})

    assert domain_accepts_mail("info@weg.de") is False


def test_a_null_mx_says_it_takes_no_mail(resolver):
    resolver({("keine.de", "MX"): _mx(".")})

    assert domain_accepts_mail("info@keine.de") is False


def test_no_mx_falls_back_to_the_address_record(resolver):
    """RFC 5321: a domain without MX receives mail at its A record."""
    resolver({("alt.de", "A"): ["1.2.3.4"]})

    assert domain_accepts_mail("info@alt.de") is True


def test_no_mx_and_no_address_is_dead(resolver):
    resolver({})

    assert domain_accepts_mail("info@leer.de") is False


@pytest.mark.parametrize(
    "failure",
    [dns.exception.Timeout(), dns.resolver.NoNameservers(), dns.exception.DNSException()],
)
def test_a_dns_failure_does_not_throw_a_lead_away(resolver, failure):
    resolver({("firma.de", "MX"): failure})

    assert domain_accepts_mail("info@firma.de") is True


def test_a_definite_answer_is_asked_once(resolver):
    fake = resolver({("firma.de", "MX"): _mx("mail.firma.de.")})

    domain_accepts_mail("a@firma.de")
    domain_accepts_mail("b@FIRMA.de")

    assert len(fake.queries) == 1


def test_an_inconclusive_answer_is_asked_again(resolver):
    fake = resolver({("firma.de", "MX"): dns.exception.Timeout()})

    domain_accepts_mail("a@firma.de")
    domain_accepts_mail("b@firma.de")

    assert len(fake.queries) == 2


@pytest.mark.parametrize("address", ["", "keine-adresse", "kaputt@"])
def test_something_that_is_no_address_passes(resolver, address):
    fake = resolver({})

    assert domain_accepts_mail(address) is True
    assert fake.queries == []


def test_no_resolver_at_all_passes(monkeypatch):
    monkeypatch.setattr(mail_domain, "_make_resolver", lambda: None)

    assert domain_accepts_mail("info@firma.de") is True


# ============================================================================
# In the send loop
# ============================================================================


def _worker(failed: list, test_mode: bool = False) -> SimpleNamespace:
    worker = SimpleNamespace(
        test_mode=test_mode,
        failed_count=0,
        _stats_lock=__import__("threading").Lock(),
        status_changed=SimpleNamespace(emit=lambda *a: None),
        _save_failed=lambda company, message: failed.append(message),
    )
    return worker


def test_a_dead_domain_is_recorded_and_skipped(monkeypatch):
    monkeypatch.setattr(mail_domain, "domain_accepts_mail", lambda address: False)
    failed: list = []
    worker = _worker(failed)

    skipped = EmailWorker._skip_dead_domain(
        worker, {"email": "info@weg.de", "firma": "Weg GmbH"}
    )

    assert skipped is True
    assert worker.failed_count == 1
    assert "weg.de" in failed[0]


def test_a_live_domain_goes_on(monkeypatch):
    monkeypatch.setattr(mail_domain, "domain_accepts_mail", lambda address: True)
    failed: list = []

    assert EmailWorker._skip_dead_domain(_worker(failed), {"email": "a@b.de"}) is False
    assert failed == []


def test_test_mode_does_not_check_an_address_it_will_not_mail(monkeypatch):
    def forbidden(_address):
        raise AssertionError("checked")

    monkeypatch.setattr(mail_domain, "domain_accepts_mail", forbidden)

    assert EmailWorker._skip_dead_domain(
        _worker([], test_mode=True), {"email": "a@b.de"}
    ) is False
