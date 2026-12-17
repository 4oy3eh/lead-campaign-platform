#!/usr/bin/env python3
"""The SES identity index — what the UI is allowed to promise.

Four things are pinned here:

1. The verdict matches what the send path does, rung for rung. If the table
   says ✓ where ``_require_verified_sender`` raises (or the reverse), the
   feature is worse than nothing — it would send people to look at DNS that is
   already correct, or let them launch a campaign that cannot deliver.
2. "Verified but muted by AWS" is its own state. The bulk listing reports
   ``VerificationStatus`` and ``SendingEnabled`` separately, and a SUCCESS
   identity with sending disabled fails every send while looking fine.
3. ``load_identity_index`` never raises and makes no call at all when the
   credentials are blank. It is the ``work()`` of ``AsyncRunner``, which
   swallows exceptions and emits nothing — a raise there leaves the user with a
   permanently disabled button.
4. The cache is region-scoped. Identities are per-region, so an index fetched
   for eu-central-1 says nothing about us-west-2, and handing it over would
   report 92 profiles as broken when they are fine.

Run:
    python -m pytest test/test_ses_identities.py -v
"""

import os
import smtplib
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from botocore.exceptions import ClientError  # noqa: E402

import shared.ses_identities as si  # noqa: E402
import shared.ses_sender as ses  # noqa: E402

REGION = "us-west-2"
SENDER = "mara.beispiel@muster-beratung.example"


def _creds(**overrides) -> dict:
    creds = {
        "aws_region": REGION,
        "aws_access_key_id": "AKIAEXAMPLE",
        "aws_secret_access_key": "secret",
        "aws_configuration_set": "",
    }
    creds.update(overrides)
    return creds


def _row(name: str, verified: bool = True, sending: bool = True,
         kind: str = "DOMAIN") -> dict:
    """One row in the shape ListEmailIdentities actually returns."""
    return {
        "IdentityName": name,
        "IdentityType": kind,
        "SendingEnabled": sending,
        "VerificationStatus": "SUCCESS" if verified else "PENDING",
    }


_HEALTHY = {
    "SendingEnabled": True,
    "ProductionAccessEnabled": True,
    "EnforcementStatus": "HEALTHY",
    "SendQuota": {"Max24HourSend": 50000.0, "MaxSendRate": 14.0,
                  "SentLast24Hours": 12.0},
}


class _FakeClient:
    """Records calls; answers from canned pages."""

    def __init__(self, pages=None, account=None, raises=None, identity=None):
        self.pages = pages if pages is not None else [[]]
        self.account = _HEALTHY if account is None else account
        self.raises = raises
        self.identity = identity or {}
        self.list_calls = []
        self.account_calls = 0
        self.identity_calls = []

    def list_email_identities(self, **kwargs):
        self.list_calls.append(kwargs)
        if self.raises is not None:
            raise self.raises
        page = self.pages[len(self.list_calls) - 1]
        out = {"EmailIdentities": page}
        if len(self.list_calls) < len(self.pages):
            out["NextToken"] = f"token-{len(self.list_calls)}"
        return out

    def get_account(self):
        self.account_calls += 1
        return dict(self.account, ResponseMetadata={"HTTPStatusCode": 200})

    def get_email_identity(self, EmailIdentity):  # noqa: N803 — boto3's own name
        self.identity_calls.append(EmailIdentity)
        if self.raises is not None:
            raise self.raises
        return self.identity


@pytest.fixture(autouse=True)
def _clean_cache():
    """The cache is module state; no test may inherit another's."""
    si.clear_cache()
    yield
    si.clear_cache()


@pytest.fixture
def fake(monkeypatch):
    """Install a fake SES client and hand the test the instance.

    Patches ``_build_client``, not ``build_client`` — that is what the rest of
    the suite patches, and routing through it proves the public wrapper really
    resolves the module global rather than a name bound at import.
    """
    def _install(**kwargs):
        client = _FakeClient(**kwargs)
        monkeypatch.setattr(ses, "_build_client", lambda config: client)
        return client

    return _install


def _index(rows, account=None, region=REGION) -> si.IdentityIndex:
    return si.IdentityIndex(
        rows=tuple(rows),
        by_name={str(r["IdentityName"]).lower(): r for r in rows},
        region=region,
        account=_HEALTHY if account is None else account,
    )


# ============================================================================
# 1. The verdict, rung for rung with the send path
# ============================================================================

def test_a_verified_domain_covers_every_address_on_it():
    """This customer verifies domains and almost never addresses."""
    index = _index([_row("muster-beratung.example")])

    assert index.resolve(SENDER) == (si.STATUS_VERIFIED,
                                     "muster-beratung.example")


def test_a_verified_address_answers_before_its_domain():
    """Address first, as ``_require_verified_sender`` tries it."""
    index = _index([
        _row(SENDER, kind="EMAIL_ADDRESS"),
        _row("muster-beratung.example"),
    ])

    assert index.identity_for(SENDER) == SENDER


def test_a_pending_address_does_not_hide_a_verified_domain():
    """The defect fixed in ses_sender, mirrored here so the two agree.

    An address added as its own identity and still waiting for DKIM does not
    stop the verified domain underneath it — SES accepts the send, so the
    column must not show a warning the send path no longer raises.
    """
    index = _index([
        _row(SENDER, verified=False, sending=False, kind="EMAIL_ADDRESS"),
        _row("muster-beratung.example"),
    ])

    assert index.resolve(SENDER) == (si.STATUS_VERIFIED,
                                     "muster-beratung.example")


def test_a_pending_domain_is_not_the_same_as_an_absent_one():
    """The fix is DNS propagation, not adding the domain — different advice."""
    index = _index([_row("muster-beratung.example", verified=False)])

    assert index.status_for(SENDER) == si.STATUS_PENDING
    assert index.status_for("x@nowhere.de") == si.STATUS_ABSENT


def test_verified_but_muted_by_aws_is_not_a_tick():
    """SUCCESS with SendingEnabled false fails every send.

    The bulk listing reports the two separately, while the send path reads a
    single ``VerifiedForSendingStatus`` — so this state exists only here and
    would otherwise render as verified.
    """
    index = _index([_row("muster-beratung.example", sending=False)])

    assert index.status_for(SENDER) == si.STATUS_DISABLED


@pytest.mark.parametrize("address", ["", "   ", None, "not-an-address"])
def test_a_profile_without_a_from_address_has_nothing_to_check(address):
    index = _index([_row("muster-beratung.example")])

    assert index.resolve(address) == (si.STATUS_NO_SENDER, None)


def test_the_lookup_is_case_insensitive():
    index = _index([_row("Muster-Beratung.EXAMPLE")])

    assert index.status_for(SENDER.upper()) == si.STATUS_VERIFIED


# ============================================================================
# 2. Listings
# ============================================================================

def test_only_verified_identities_are_listed():
    index = _index([
        _row("ok.de"),
        _row("pending.de", verified=False),
        _row("muted.de", sending=False),
        _row("someone@ok.de", kind="EMAIL_ADDRESS"),
    ])

    assert index.domains() == ("ok.de",)
    assert index.addresses() == ("someone@ok.de",)


def test_missing_domains_is_what_the_dns_work_is_driven_from():
    """Deduplicated, sorted, pending included — a pending domain cannot send
    yet either — and profiles with no sender left out."""
    index = _index([_row("ok.de"), _row("pending.de", verified=False)])

    assert index.missing_domains([
        "a@ok.de",            # verified -> not missing
        "b@pending.de",       # pending  -> missing, DNS is in flight
        "c@gone.de",
        "d@gone.de",          # duplicate
        "",                   # no sender -> skipped
        None,
    ]) == ("gone.de", "pending.de")


# ============================================================================
# 3. Account state, which no per-identity verdict can see
# ============================================================================

def test_a_paused_account_is_reported_whatever_the_identities_say():
    """A grid of 92 ticks while AWS has stopped the account is the exact
    failure this feature exists to prevent."""
    index = _index([_row("ok.de")], account={**_HEALTHY, "SendingEnabled": False})

    assert "disabled sending" in index.account_problem


def test_an_enforcement_hold_is_reported():
    index = _index([_row("ok.de")],
                   account={**_HEALTHY, "EnforcementStatus": "PROBATION"})

    assert "PROBATION" in index.account_problem


def test_a_healthy_account_has_no_problem_and_is_not_sandboxed():
    index = _index([_row("ok.de")])

    assert index.account_problem == ""
    assert index.sandbox is False


def test_sandbox_is_read_from_production_access():
    index = _index([_row("ok.de")],
                   account={**_HEALTHY, "ProductionAccessEnabled": False})

    assert index.sandbox is True


# ============================================================================
# 4. Fetching
# ============================================================================

def test_all_pages_are_walked(fake):
    client = fake(pages=[[_row("one.de")], [_row("two.de")], [_row("three.de")]])

    index = si.fetch_identity_index(_creds())

    assert len(index.rows) == 3
    assert [c.get("NextToken") for c in client.list_calls] == [None, "token-1", "token-2"]
    assert client.account_calls == 1, "account state must ride along, once"


def test_the_page_walk_cannot_spin(fake):
    """A NextToken that never clears must not loop forever."""
    client = fake(pages=[[_row(f"d{n}.de")] for n in range(si._MAX_PAGES + 5)])

    si.fetch_identity_index(_creds())

    assert len(client.list_calls) == si._MAX_PAGES


def test_the_region_travels_with_the_index(fake):
    fake(pages=[[_row("ok.de")]])

    assert si.fetch_identity_index(_creds(aws_region="eu-west-1")).region == "eu-west-1"


def test_an_aws_failure_is_translated_not_leaked(fake):
    """So a caller can classify it with the same rules as a send."""
    fake(raises=ClientError(
        {"Error": {"Code": "UnrecognizedClientException", "Message": "bad token"},
         "ResponseMetadata": {"HTTPStatusCode": 403}},
        "ListEmailIdentities",
    ))

    with pytest.raises(smtplib.SMTPAuthenticationError):
        si.fetch_identity_index(_creds())


# ============================================================================
# 5. load_identity_index — never raises, never calls blind
# ============================================================================

@pytest.mark.parametrize("missing", ["aws_region", "aws_access_key_id",
                                     "aws_secret_access_key"])
def test_blank_credentials_make_no_call_at_all(missing, fake):
    client = fake(pages=[[_row("ok.de")]])

    result = si.load_identity_index(_creds(**{missing: ""}))

    assert result.index is None and result.error
    assert client.list_calls == [], "no request may be built without credentials"


def test_a_failure_is_returned_not_raised(fake):
    """AsyncRunner swallows a raise and emits nothing, which would leave the
    Refresh button disabled forever."""
    fake(raises=ClientError(
        {"Error": {"Code": "TooManyRequestsException", "Message": "slow down"},
         "ResponseMetadata": {"HTTPStatusCode": 429}},
        "ListEmailIdentities",
    ))

    result = si.load_identity_index(_creds())

    assert result.index is None
    assert "slow down" in result.error


def test_a_successful_load_stores_itself(fake):
    """The caller may already be gone; the 984 ms must not be wasted."""
    fake(pages=[[_row("ok.de")]])

    si.load_identity_index(_creds())

    assert si.cached_index(REGION) is not None


# ============================================================================
# 6. The cache
# ============================================================================

def test_an_index_from_another_region_is_a_miss(fake):
    fake(pages=[[_row("ok.de")]])
    si.load_identity_index(_creds(aws_region="eu-central-1"))

    assert si.cached_index("eu-central-1") is not None
    assert si.cached_index(REGION) is None, "identities are per region"


def test_clearing_forgets_both_index_and_error(fake):
    fake(pages=[[_row("ok.de")]])
    si.load_identity_index(_creds())
    si.clear_cache()

    state = si.cache_state(REGION)
    assert state.index is None and state.error == "" and state.in_flight is False


def test_a_second_caller_is_coalesced_not_duplicated(fake, monkeypatch):
    """The dialog and the Company tab can ask at the same moment; that is one
    AWS call, not two."""
    client = fake(pages=[[_row("ok.de")]])
    seen = []

    real = si.fetch_identity_index

    def reentrant(credentials):
        # Ask again while the first call is still in flight.
        seen.append(si.load_identity_index(credentials))
        return real(credentials)

    monkeypatch.setattr(si, "fetch_identity_index", reentrant)
    si.load_identity_index(_creds())

    assert len(seen) == 1 and seen[0].in_flight is True
    assert len(client.list_calls) == 1


def test_credentials_complete_is_what_decides_whether_to_call():
    assert si.credentials_complete(_creds()) is True
    assert si.credentials_complete(_creds(aws_secret_access_key="  ")) is False
    assert si.credentials_complete({}) is False
    assert si.credentials_complete(None) is False


# ============================================================================
# 7. DKIM detail
# ============================================================================

def test_dkim_tokens_are_rendered_as_pasteable_records(fake):
    """A token is not a DNS record. Pasting one into a DNS panel achieves
    nothing, so the pair is built here."""
    fake(identity={
        "DkimAttributes": {
            "Status": "SUCCESS", "SigningEnabled": True,
            "SigningAttributesOrigin": "AWS_SES",
            "Tokens": ["aaa", "bbb", "ccc"],
            "LastKeyGenerationTimestamp": "2026-09-27 21:23:13",
        },
        "VerificationInfo": {
            "LastCheckedTimestamp": "2026-10-05 09:35:51",
            "SOARecord": {"PrimaryNameServer": "hydrogen.ns.hetzner.com"},
        },
    })

    info = si.fetch_dkim(_creds(), "muster-beratung.example")

    assert info.ok is True
    assert info.records == (
        ("aaa._domainkey.muster-beratung.example", "aaa.dkim.amazonses.com"),
        ("bbb._domainkey.muster-beratung.example", "bbb.dkim.amazonses.com"),
        ("ccc._domainkey.muster-beratung.example", "ccc.dkim.amazonses.com"),
    )
    assert info.nameserver == "hydrogen.ns.hetzner.com"


def test_dkim_records_of_an_address_identity_name_its_domain(fake):
    """The CNAMEs live on the domain; an address identity has none of its own."""
    fake(identity={"DkimAttributes": {"Status": "SUCCESS", "SigningEnabled": True,
                                      "Tokens": ["aaa"]}})

    info = si.fetch_dkim(_creds(), "someone@mxmuster.de")

    assert info.records == (("aaa._domainkey.mxmuster.de", "aaa.dkim.amazonses.com"),)


def test_a_dkim_lookup_failure_is_a_result_not_a_raise(fake):
    fake(raises=ClientError(
        {"Error": {"Code": "NotFoundException", "Message": "no such identity"}},
        "GetEmailIdentity",
    ))

    info = si.fetch_dkim(_creds(), "gone.de")

    assert info.ok is False
    assert "no such identity" in info.error
    assert info.identity == "gone.de"


def test_pending_dkim_is_not_ok(fake):
    fake(identity={"DkimAttributes": {"Status": "PENDING", "SigningEnabled": True,
                                      "Tokens": []}})

    assert si.fetch_dkim(_creds(), "pending.de").ok is False
