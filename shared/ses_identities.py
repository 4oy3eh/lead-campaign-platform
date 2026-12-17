#!/usr/bin/env python3
"""Which sender addresses Amazon SES will accept — answered once for all profiles.

SES takes a From address only when the exact address, or its domain, is a
verified identity in the account. With 92 profiles across 86 sender domains and
only a handful verified so far, "can this profile send?" is the question nobody
could answer without running a campaign and watching it fail.

One ``ListEmailIdentities`` call answers it for every profile at once (measured
984 ms; the per-profile ``GetEmailIdentity`` alternative is 234 ms × 86). The
answer is kept in a module-level cache so the Profile Manager, the Company tab
and the Excel export all read the same snapshot without any of them owning it,
and without a new constructor argument threaded through MainWindow and the tabs.

**The verdict is resolved exactly the way sending resolves it** — the address
first, then its domain, both rungs tried before giving up. That rule lives in
``shared.ses_sender._require_verified_sender``; duplicating it loosely here
would let the table promise what the send path refuses.

Nothing in this module touches Qt. The blocking calls are meant to be run
through ``ui.widgets.async_probe.start_probe``, and :func:`load_identity_index`
is written to be that ``work()`` callable: it never raises, and it stores its
own result before returning, so closing a dialog mid-flight does not waste the
call.
"""

from __future__ import annotations

import logging
import threading
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Dict, Iterable, Optional, Tuple

logger = logging.getLogger(__name__)

#: This profile's sender is a verified identity — SES will accept it.
STATUS_VERIFIED = "verified"
#: SES knows the identity but has not verified it yet (DKIM not published or
#: not propagated). Distinct from ABSENT: the fix is DNS propagation, not
#: adding the domain.
STATUS_PENDING = "pending"
#: Verified, but AWS has disabled sending for it. Renders as a warning rather
#: than a tick: a tick here would promise sends that fail every time.
STATUS_DISABLED = "disabled"
#: Neither the address nor its domain is an identity in this region at all.
STATUS_ABSENT = "absent"
#: The profile has no usable From address, so there is nothing to check.
STATUS_NO_SENDER = "no_sender"
#: No index available — no credentials, or the call has not run or failed.
STATUS_UNKNOWN = "unknown"

#: Largest number of pages the identity listing will walk. 1000 identities per
#: page against a 10 000-identity account quota, so ten pages cannot be reached
#: by this customer; the cap exists so a malformed NextToken cannot spin.
_MAX_PAGES = 10

_CREDENTIAL_KEYS = ("aws_region", "aws_access_key_id", "aws_secret_access_key")


@dataclass(frozen=True)
class DkimInfo:
    """What SES reports about one identity's DKIM setup.

    Attributes:
        identity: The identity this describes — which may be the sender's
            domain rather than the sender itself, so it is always carried
            rather than inferred by the caller.
        status: ``DkimAttributes.Status`` (``SUCCESS``, ``PENDING``, ``FAILED``…).
        signing_enabled: Whether SES signs this identity's mail at all.
        origin: ``AWS_SES`` for Easy DKIM, ``EXTERNAL`` for a BYODKIM key.
        records: The CNAMEs that must exist in DNS, as ``(name, value)`` pairs
            ready to paste. SES hands back bare tokens; a token is not a record
            and pasting one into a DNS panel achieves nothing.
        last_key_generation: When SES last rotated the signing key.
        last_checked: When SES last looked at the DNS, from ``VerificationInfo``.
        nameserver: The domain's primary nameserver as SES saw it — useful when
            the records were added at the wrong provider.
        error: Set when the lookup failed; everything else is then empty.
    """

    identity: str
    status: str = ""
    signing_enabled: bool = False
    origin: str = ""
    records: Tuple[Tuple[str, str], ...] = ()
    last_key_generation: str = ""
    last_checked: str = ""
    nameserver: str = ""
    error: str = ""

    @property
    def ok(self) -> bool:
        """True when SES reports DKIM as fully set up."""
        return not self.error and self.status == "SUCCESS" and self.signing_enabled


@dataclass(frozen=True)
class IdentityIndex:
    """An immutable snapshot of one region's SES identities.

    Frozen and built from plain tuples and a dict that is never mutated after
    construction, so the GUI thread can read it while a worker thread replaces
    the cached reference — no lock needed on the read side.

    Attributes:
        rows: The identity rows as SES returned them.
        by_name: Lower-cased identity name → row, for the local lookup.
        region: The region these identities were read from. Identities are
            per-region, so an index from another region is not an answer.
        fetched_at: When the call completed.
        account: The ``GetAccount`` response, minus its metadata. Carries
            ``ProductionAccessEnabled``, ``EnforcementStatus``, account-level
            ``SendingEnabled`` and ``SendQuota`` — none of which appear in the
            identity listing, and all of which can make a grid of ticks a lie.
    """

    rows: Tuple[Dict[str, Any], ...] = ()
    by_name: Dict[str, Dict[str, Any]] = field(default_factory=dict)
    region: str = ""
    fetched_at: Optional[datetime] = None
    account: Dict[str, Any] = field(default_factory=dict)

    # ── the verdict ──────────────────────────────────────────────────────

    def resolve(self, from_email: Optional[str]) -> Tuple[str, Optional[str]]:
        """Decide what SES would do with *from_email*.

        Mirrors ``ses_sender._require_verified_sender``: the exact address is
        tried first, then its domain, and **both rungs are tried before giving
        up**. An address identity still waiting for DKIM does not hide the
        verified domain underneath it, because SES itself accepts the send in
        that case.

        Args:
            from_email: A profile's ``smtp.from_email``.

        Returns:
            ``(status, identity)`` — one of the ``STATUS_*`` constants, and the
            identity that answered (``None`` when nothing did). Both come from
            here so the glyph and the tooltip can never disagree.
        """
        address = (from_email or "").strip().lower()
        if "@" not in address:
            return STATUS_NO_SENDER, None

        domain = address.rsplit("@", 1)[-1]
        fallback: Optional[Tuple[str, str]] = None

        for identity in (address, domain):
            row = self.by_name.get(identity)
            if row is None:
                continue
            status = _row_status(row)
            if status == STATUS_VERIFIED:
                return STATUS_VERIFIED, identity
            if fallback is None:
                fallback = (status, identity)

        if fallback is not None:
            return fallback
        return STATUS_ABSENT, None

    def status_for(self, from_email: Optional[str]) -> str:
        """The ``STATUS_*`` verdict for *from_email*."""
        return self.resolve(from_email)[0]

    def identity_for(self, from_email: Optional[str]) -> Optional[str]:
        """Which identity answers for *from_email*, if any."""
        return self.resolve(from_email)[1]

    # ── listings ─────────────────────────────────────────────────────────

    def domains(self) -> Tuple[str, ...]:
        """Verified domain identities, sorted."""
        return tuple(sorted(
            str(r.get("IdentityName", "")).lower()
            for r in self.rows
            if r.get("IdentityType") == "DOMAIN"
            and _row_status(r) == STATUS_VERIFIED
        ))

    def addresses(self) -> Tuple[str, ...]:
        """Verified single-address identities, sorted."""
        return tuple(sorted(
            str(r.get("IdentityName", "")).lower()
            for r in self.rows
            if r.get("IdentityType") == "EMAIL_ADDRESS"
            and _row_status(r) == STATUS_VERIFIED
        ))

    def missing_domains(self, from_emails: Iterable[Optional[str]]) -> Tuple[str, ...]:
        """Domains among *from_emails* that SES cannot send from yet.

        The list the DNS work is driven from, and the same list the Excel
        export reports — kept here so no surface computes it differently.

        Args:
            from_emails: Sender addresses, duplicates and blanks tolerated.

        Returns:
            Deduplicated domains, sorted, for every address whose verdict is
            not :data:`STATUS_VERIFIED`. A pending domain is included: it
            cannot send yet either.
        """
        missing = set()
        for address in from_emails:
            status, _identity = self.resolve(address)
            if status in (STATUS_VERIFIED, STATUS_NO_SENDER):
                continue
            missing.add(str(address).strip().lower().rsplit("@", 1)[-1])
        return tuple(sorted(missing))

    # ── account state ────────────────────────────────────────────────────

    @property
    def sandbox(self) -> bool:
        """True while the account may only write to verified recipients."""
        return not bool(self.account.get("ProductionAccessEnabled", False))

    @property
    def account_problem(self) -> str:
        """An account-level reason nothing can send, or ``''``.

        Checked separately from the per-identity verdict because none of it
        appears in the identity listing: a grid of 92 ticks while AWS has
        paused the account is the exact failure this module exists to prevent.
        """
        if not self.account:
            return ""
        if not self.account.get("SendingEnabled", True):
            return "Amazon SES has disabled sending for this account."
        enforcement = str(self.account.get("EnforcementStatus") or "")
        if enforcement and enforcement.upper() != "HEALTHY":
            return f"Amazon SES reports the account as {enforcement}, not HEALTHY."
        return ""


@dataclass(frozen=True)
class IndexResult:
    """The cache's answer, including the two non-answers a caller must render.

    Attributes:
        index: The snapshot, or None when there is not one.
        error: Why there is not one. Empty when the index is present or when
            nothing has been attempted yet.
        in_flight: A fetch is running right now, so *index* may be stale or
            None but is about to be replaced.
    """

    index: Optional[IdentityIndex] = None
    error: str = ""
    in_flight: bool = False


def _row_status(row: Dict[str, Any]) -> str:
    """Map one listing row onto a ``STATUS_*`` constant.

    The bulk listing reports ``VerificationStatus`` and ``SendingEnabled``,
    while the send path reads ``VerifiedForSendingStatus`` from the per-identity
    call. Those are near-synonyms, not synonyms, so the mapping is written once
    here — and "verified but muted by AWS" gets its own state, because showing
    it as verified would promise sends that fail every single time.

    Args:
        row: One entry from ``ListEmailIdentities``.

    Returns:
        :data:`STATUS_VERIFIED`, :data:`STATUS_DISABLED` or
        :data:`STATUS_PENDING`.
    """
    if str(row.get("VerificationStatus") or "").upper() != "SUCCESS":
        return STATUS_PENDING
    return STATUS_VERIFIED if row.get("SendingEnabled") else STATUS_DISABLED


def credentials_complete(credentials: Optional[dict]) -> bool:
    """True when there is enough to build a client.

    Args:
        credentials: Result of
            ``shared.campaign_settings.delivery_credentials``.

    Returns:
        False when any of region, key id or secret is blank — in which case no
        AWS call should be constructed at all, rather than attempted and
        reported as a failure.
    """
    if not credentials:
        return False
    return all(str(credentials.get(key) or "").strip() for key in _CREDENTIAL_KEYS)


def fetch_identity_index(credentials: dict) -> IdentityIndex:
    """Read one region's identities and account state. May raise.

    Args:
        credentials: Region plus key pair; see :func:`credentials_complete`.

    Returns:
        A fresh :class:`IdentityIndex`.

    Raises:
        smtplib.SMTPException or subclass: credentials, connectivity or
            permissions, already translated by ``shared.ses_sender``.
    """
    from shared import ses_sender

    client = ses_sender.build_client(credentials)
    region = str(credentials.get("aws_region") or "").strip()

    rows: list = []
    token: Optional[str] = None
    try:
        for _page in range(_MAX_PAGES):
            kwargs: Dict[str, Any] = {"PageSize": 1000}
            if token:
                kwargs["NextToken"] = token
            response = client.list_email_identities(**kwargs)
            rows.extend(response.get("EmailIdentities") or [])
            token = response.get("NextToken")
            if not token:
                break
        else:
            logger.warning(
                f"SES identity listing stopped at {_MAX_PAGES} pages — "
                f"{len(rows)} identities read, there may be more"
            )

        # One extra call, because sandbox state and an enforcement hold are
        # invisible in the listing and override every per-identity verdict.
        account = client.get_account()
        account.pop("ResponseMetadata", None)
    except Exception as exc:
        raise ses_sender._translate(exc, "") from exc

    index = IdentityIndex(
        rows=tuple(rows),
        by_name={str(r.get("IdentityName", "")).lower(): r for r in rows},
        region=region,
        fetched_at=datetime.now(),
        account=account,
    )
    logger.info(
        f"SES identities in {region}: {len(rows)} "
        f"({len(index.domains())} verified domains, "
        f"{len(index.addresses())} verified addresses), "
        f"production access: {not index.sandbox}"
    )
    return index


def fetch_dkim(credentials: dict, identity: str) -> DkimInfo:
    """Read one identity's DKIM detail. Never raises.

    One call, ~234 ms, so this is for a single selected row — never a loop over
    the profiles.

    Args:
        credentials: Region plus key pair.
        identity: The identity to ask about, as
            :meth:`IdentityIndex.identity_for` returned it.

    Returns:
        A :class:`DkimInfo`; on failure only ``identity`` and ``error`` are set.
    """
    from shared import ses_sender

    try:
        client = ses_sender.build_client(credentials)
        info = client.get_email_identity(EmailIdentity=identity)
    except Exception as exc:
        logger.warning(f"Could not read DKIM for {identity}: {exc}")
        return DkimInfo(identity=identity, error=str(exc))

    dkim = info.get("DkimAttributes", {}) or {}
    verification = info.get("VerificationInfo", {}) or {}
    soa = verification.get("SOARecord", {}) or {}

    # A DKIM token is not a DNS record. The customer needs the pair, and
    # the host is always the identity's DOMAIN - for an address identity that
    # is the part after the @, not the identity name.
    domain = identity.rsplit("@", 1)[-1]
    records = tuple(
        (f"{token}._domainkey.{domain}", f"{token}.dkim.amazonses.com")
        for token in (dkim.get("Tokens") or [])
    )

    return DkimInfo(
        identity=identity,
        status=str(dkim.get("Status") or ""),
        signing_enabled=bool(dkim.get("SigningEnabled")),
        origin=str(dkim.get("SigningAttributesOrigin") or ""),
        records=records,
        last_key_generation=str(dkim.get("LastKeyGenerationTimestamp") or ""),
        last_checked=str(verification.get("LastCheckedTimestamp") or ""),
        nameserver=str(soa.get("PrimaryNameServer") or ""),
    )


# ── the module cache ────────────────────────────────────────────────────
#
# Module-level rather than owned by a widget: the Profile Manager dialog is
# modal and short-lived, the Company tab and the Excel export need the same
# answer, and threading one object through MainWindow -> CompanyTab -> dialog
# would mean a new constructor argument on classes that several tests build
# bare. The index is immutable, so only the reference swap needs the lock.

_LOCK = threading.RLock()
_INDEX: Optional[IdentityIndex] = None
_ERROR: str = ""
_IN_FLIGHT: bool = False


def cached_index(region: Optional[str] = None) -> Optional[IdentityIndex]:
    """The cached snapshot, or None.

    Args:
        region: When given, an index fetched for a different region counts as
            a miss. Identities are per-region, so yesterday's eu-central-1
            answer says nothing about us-west-2.

    Returns:
        The snapshot, or None.
    """
    with _LOCK:
        index = _INDEX
    if index is None:
        return None
    if region and index.region != str(region).strip():
        return None
    return index


def cache_state(region: Optional[str] = None) -> IndexResult:
    """Everything a surface needs to render, in one read."""
    with _LOCK:
        return IndexResult(
            index=cached_index(region), error=_ERROR, in_flight=_IN_FLIGHT
        )


def clear_cache() -> None:
    """Forget the snapshot — the credentials or the region changed."""
    global _INDEX, _ERROR
    with _LOCK:
        _INDEX = None
        _ERROR = ""
    logger.info("SES identity cache cleared")


def load_identity_index(credentials: dict) -> IndexResult:
    """Fetch, store and return the index. **Never raises.**

    Written to be the ``work()`` callable of
    ``ui.widgets.async_probe.start_probe``, which means two things. It must not
    raise — ``AsyncRunner`` swallows an exception and emits nothing, leaving a
    permanently disabled button. And it stores the result itself, before
    returning, so the 984 ms is not wasted when the dialog that asked for it
    has already been closed.

    Concurrent callers are coalesced: the second one gets the current state
    back instead of making a second call.

    Args:
        credentials: Region plus key pair.

    Returns:
        An :class:`IndexResult`. ``index`` is None exactly when ``error`` is
        set or nothing is configured.
    """
    global _INDEX, _ERROR, _IN_FLIGHT

    if not credentials_complete(credentials):
        with _LOCK:
            _ERROR = "Amazon SES is not configured."
            return IndexResult(index=None, error=_ERROR, in_flight=False)

    with _LOCK:
        if _IN_FLIGHT:
            return IndexResult(index=_INDEX, error=_ERROR, in_flight=True)
        _IN_FLIGHT = True

    try:
        index = fetch_identity_index(credentials)
    except Exception as exc:
        with _LOCK:
            _ERROR = str(exc)
            _IN_FLIGHT = False
        logger.warning(f"Could not read the SES identities: {exc}")
        return IndexResult(index=None, error=str(exc), in_flight=False)

    with _LOCK:
        _INDEX = index
        _ERROR = ""
        _IN_FLIGHT = False
    return IndexResult(index=index, error="", in_flight=False)
