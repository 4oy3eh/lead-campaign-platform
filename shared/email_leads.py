#!/usr/bin/env python3
"""E-mail addresses → lead candidates: parsing, filtering, liveness.

The customer buys or collects bare e-mail addresses and expects real leads out
of them. Everything in this module is the *cheap* half of that job — the part
that runs before a single page is scraped or a single token is spent:

- :func:`extract_emails` pulls addresses out of whatever was pasted (one per
  line, ``Name <a@b.de>``, comma- or tab-separated, a mail client's copy).
- :func:`read_emails_from_file` does the same for an ``.xlsx``/``.csv`` file,
  scanning every cell of every sheet rather than asking the user which column
  holds the address.
- :func:`prefilter` turns addresses into :class:`EmailLead` candidates and
  throws away the ones that can never become a company: malformed addresses,
  freemail mailboxes, unreachable local parts (``noreply@``), portals, and
  duplicates — both inside the batch and against each other.
- :func:`probe_domains` asks each surviving domain over HTTP whether it is a
  working website at all.

What is NOT here: the scrape, the Gemini calls and the database. Those need a
worker thread and a connection, and live in
:mod:`workers.email_lead_import_worker`. Keeping this half pure is what makes
the filtering rules testable without a database, a network or a Qt event loop.

The one thing the caller must supply is the portal denylist
(:func:`discovery.candidate_filter.load_denylist`): reading it is file I/O and
belongs to the worker, not to a pure function.
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass
from typing import Callable, Iterable, Optional

from shared.org_key import is_freemail, registered_domain

logger = logging.getLogger(__name__)

#: Refuse absurd input outright rather than freezing the UI on it. A list this
#: long is a mistake (a whole export pasted into the box), not a campaign.
MAX_EMAILS = 20_000

# Lead status — the pipeline stage a candidate reached, or why it was dropped.
STATUS_PENDING = "pending"          # survived the cheap filters, needs a probe
STATUS_ALIVE = "alive"              # domain answers over HTTP
STATUS_IMPORTED = "imported"        # written to companies
REJECT_MALFORMED = "malformed"      # not an e-mail address
REJECT_UNUSABLE = "unusable"        # noreply@ & friends — nobody reads it
REJECT_FREEMAIL = "freemail"        # private mailbox, no company website
REJECT_NO_DOMAIN = "no_domain"      # domain has no registrable part
REJECT_DENYLISTED = "denylisted"    # portal / marketplace / social network
REJECT_DUPLICATE = "duplicate"      # same domain twice in this batch
REJECT_EXISTING = "existing"        # already in companies
REJECT_DEAD = "dead"                # domain does not answer over HTTP
REJECT_OFFSITE = "offsite"          # redirects to a domain we cannot attribute
REJECT_NO_NAME = "no_name"          # site gave up no company name
REJECT_ERROR = "error"              # analysis or insert failed

#: Statuses that mean "this address never became a company".
REJECTED_STATUSES = frozenset({
    REJECT_MALFORMED, REJECT_UNUSABLE, REJECT_FREEMAIL, REJECT_NO_DOMAIN,
    REJECT_DENYLISTED, REJECT_DUPLICATE, REJECT_EXISTING, REJECT_DEAD,
    REJECT_OFFSITE, REJECT_NO_NAME, REJECT_ERROR,
})

#: German one-liners for the import log. The customer decides from this list
#: whether a source was worth buying, so every drop has to name its reason.
REJECT_LABELS_DE: dict[str, str] = {
    REJECT_MALFORMED: "keine gueltige E-Mail-Adresse",
    REJECT_UNUSABLE: "Adresse wird nicht gelesen (noreply o. ae.)",
    REJECT_FREEMAIL: "Freemail-Postfach, keine Firmen-Domain",
    REJECT_NO_DOMAIN: "Domain nicht verwertbar",
    REJECT_DENYLISTED: "Portal / Marktplatz, keine Firmenseite",
    REJECT_DUPLICATE: "Domain kommt in der Liste mehrfach vor",
    REJECT_EXISTING: "Firma ist bereits in der Datenbank",
    REJECT_DEAD: "Domain antwortet nicht",
    REJECT_OFFSITE: "Domain leitet auf eine fremde Domain um",
    REJECT_NO_NAME: "kein Firmenname auf der Webseite gefunden",
    REJECT_ERROR: "Fehler bei der Verarbeitung",
}

#: Local parts nobody answers. An address that cannot receive a reply is not a
#: lead, however alive its domain is.
_UNUSABLE_LOCAL_PARTS = frozenset({
    "noreply", "no-reply", "no_reply", "donotreply", "do-not-reply",
    "mailer-daemon", "postmaster", "abuse", "bounce", "bounces", "spam",
    "listserv", "majordomo", "root", "daemon", "nobody", "undisclosed",
})

# Deliberately permissive: this finds addresses in free text, it does not rule
# on RFC 5322 conformance. Anything it finds is validated afterwards.
_EMAIL_RE = re.compile(
    r"[A-Za-z0-9!#$%&'*+/=?^_`{|}~.\-]+@[A-Za-z0-9\-]+(?:\.[A-Za-z0-9\-]+)+"
)
# One address, anchored — used to reject a "found" string that is only a
# fragment of something bigger (``a@b.de.png``, ``..@x.de``).
_STRICT_EMAIL_RE = re.compile(
    r"^[A-Za-z0-9!#$%&'*+/=?^_`{|}~\-]+(?:\.[A-Za-z0-9!#$%&'*+/=?^_`{|}~\-]+)*"
    r"@[A-Za-z0-9](?:[A-Za-z0-9\-]*[A-Za-z0-9])?"
    r"(?:\.[A-Za-z0-9](?:[A-Za-z0-9\-]*[A-Za-z0-9])?)+$"
)
#: File extensions an address-shaped string ends in when it is really a file
#: name scraped off a page (``bild@2x.png``).
_FILE_SUFFIX_RE = re.compile(
    r"\.(?:png|jpe?g|gif|svg|webp|css|js|pdf|zip|docx?|xlsx?)$", re.IGNORECASE
)
#: A domain label in any script, so ``müller-bau.example`` stays as written.
_LABEL = r"[^\W_](?:(?:[^\W_]|-)*[^\W_])?"
#: A character of an unquoted local part, letters of any script included
#: (``müller@…``, SMTPUTF8), and the apostrophe of ``o'brien@…``.
_LOCAL_CHAR = r"[\w!#$%&'*+/=?^`{|}~\-]"
#: One address whose local part or domain may hold umlauts: what :func:`first_address` keeps.
_ONE_ADDRESS_RE = re.compile(
    rf"{_LOCAL_CHAR}+(?:\.{_LOCAL_CHAR}+)*@{_LABEL}(?:\.{_LABEL})*"
    r"\.(?:[^\W\d_]{2,}|xn--[a-z0-9\-]+)", re.IGNORECASE
)
#: What separates the addresses of a list, and a display name from its address.
#: Not the apostrophe: it is part of ``o'brien@…``.
_LIST_SEPARATOR_RE = re.compile(r"[\s,;<>()\[\]\"]+")
_MAILTO_RE = re.compile(r"^mailto:", re.IGNORECASE)


@dataclass
class EmailLead:
    """One address on its way to becoming a company row.

    Attributes:
        email: The address, lower-cased and trimmed.
        domain: Registrable domain of the address, ``''`` when it has none.
        status: Current stage, or the rejection that ended it (``STATUS_*`` /
            ``REJECT_*``).
        reject_reason: Extra detail beyond the status — an HTTP failure kind,
            the name gate's verdict, the domain that took the duplicate.
        http_status: Status code seen while probing, 0 when there was none.
        final_url: Post-redirect URL of the homepage, when it answered.
        name: Company name, once the scrape produced one.
        company_id: Row id, once it was written.
    """

    email: str
    domain: str = ""
    status: str = STATUS_PENDING
    reject_reason: str = ""
    http_status: int = 0
    final_url: str = ""
    name: str = ""
    company_id: int = 0

    @property
    def website(self) -> str:
        """Homepage URL derived from the address — what gets stored and scraped."""
        return f"https://{self.domain}" if self.domain else ""

    @property
    def rejected(self) -> bool:
        """True when this candidate will not become a company."""
        return self.status in REJECTED_STATUSES

    def reject(self, status: str, detail: str = "") -> None:
        """Mark this candidate as dropped.

        Args:
            status: One of the ``REJECT_*`` constants.
            detail: Optional extra explanation for the log.
        """
        self.status = status
        self.reject_reason = detail

    def reason_de(self) -> str:
        """Return the German explanation of this candidate's state."""
        label = REJECT_LABELS_DE.get(self.status, self.status)
        return f"{label} ({self.reject_reason})" if self.reject_reason else label


def count_by_status(leads: Iterable[EmailLead]) -> dict[str, int]:
    """Return how many candidates currently sit in each status.

    Derived on demand rather than tallied as the pipeline runs: a counter that
    is incremented in one place and decremented in another drifts as soon as a
    stage is reordered, and the candidate list is the truth anyway.

    Args:
        leads: The candidates of one run.

    Returns:
        ``{status: count}``, statuses that never occurred omitted.
    """
    counts: dict[str, int] = {}
    for lead in leads:
        counts[lead.status] = counts.get(lead.status, 0) + 1
    return counts


def report_lines_de(leads: Iterable[EmailLead], dry_run: bool = False) -> list[str]:
    """Return one German summary line per outcome, worst news first.

    Args:
        leads: The candidates of one run.
        dry_run: True when nothing was written, so the first line says what
            would have happened instead of claiming it did.

    Returns:
        Lines like ``"12 x Freemail-Postfach, keine Firmen-Domain"``, ordered so
        the imported count comes first and the rejections follow by size.
    """
    counts = count_by_status(leads)
    lines: list[str] = []
    imported = counts.pop(STATUS_IMPORTED, 0)
    if imported and dry_run:
        lines.append(f"{imported} Firma/Firmen waeren importiert worden")
    elif imported:
        lines.append(f"{imported} Firma/Firmen importiert")
    rejected = sorted(
        ((status, n) for status, n in counts.items() if status in REJECTED_STATUSES),
        key=lambda item: -item[1],
    )
    for status, number in rejected:
        lines.append(f"{number} x {REJECT_LABELS_DE.get(status, status)}")
    return lines


def normalize_email(raw: object) -> str:
    """Return *raw* as a bare lower-case address, or ``''``.

    Strips a display name (``"Muster GmbH" <info@muster.de>``), surrounding
    punctuation and a ``mailto:`` prefix — all three occur in pasted lists.

    Args:
        raw: Anything a spreadsheet cell or a pasted line may hold.

    Returns:
        The address, or ``''`` when the value holds none.
    """
    if raw is None:
        return ""
    text = str(raw).strip().strip("<>\"'`,;")
    if not text:
        return ""
    if text.lower().startswith("mailto:"):
        text = text[7:]
    match = _EMAIL_RE.search(text)
    return match.group(0).strip(".").lower() if match else ""


def first_address(text: object) -> str:
    """Return the first well-formed address in *text*, as written, or ``''``.

    For a value that must name one recipient, such as the address an AI read
    off a page: ``"info@firma.example, x@victim.example"`` gives the first one
    only. Unlike :func:`normalize_email` it keeps umlauts in the local part
    and the domain (``jörg@müller-bau.example``), and it does not change the
    case: a single well-formed address comes back exactly as written.

    Args:
        text: An answer, a stored value, or anything else.

    Returns:
        The address, or ``''`` when *text* is no string or holds none.
    """
    if not isinstance(text, str):
        return ""
    for token in _LIST_SEPARATOR_RE.split(text):
        candidate = _MAILTO_RE.sub("", token).rstrip(".")
        # Quoted as a whole ('info@firma.example'): the quotes are no part of it.
        for address in (candidate, candidate.strip("'`").rstrip(".")):
            if _is_one_address(address):
                return address
    return ""


def _is_one_address(candidate: str) -> bool:
    """True when *candidate* is one well-formed address and no file name."""
    return (len(candidate) <= 254 and _ONE_ADDRESS_RE.fullmatch(candidate) is not None
            and not _FILE_SUFFIX_RE.search(candidate))


def is_valid_email(email: str) -> bool:
    """Return True when *email* is a usable single address.

    Args:
        email: A normalised address.
    """
    if not email or len(email) > 254:
        return False
    if _FILE_SUFFIX_RE.search(email):
        return False
    return bool(_STRICT_EMAIL_RE.match(email))


def extract_emails(text: str) -> list[str]:
    """Return every distinct address found in *text*, in the order it appears.

    Accepts whatever the user pastes: one address per line, a column copied out
    of Excel (tab-separated), a semicolon list from a mail client, or prose with
    addresses in it.

    Args:
        text: Raw pasted text.

    Returns:
        Lower-case addresses without duplicates.
    """
    if not text:
        return []
    seen: set[str] = set()
    found: list[str] = []
    for match in _EMAIL_RE.finditer(text):
        email = match.group(0).strip(".").lower()
        if email in seen:
            continue
        seen.add(email)
        found.append(email)
    return found


def read_emails_from_file(path: str) -> list[str]:
    """Return every address found in a spreadsheet or text file.

    Every cell of every sheet is scanned instead of asking which column holds
    the address: the customer's lists come from a dozen different exports, and
    "the column is called E-Mail" has never once been true of all of them.

    Args:
        path: ``.xlsx``/``.xlsm`` workbook, or any text file (``.csv``,
            ``.txt``) — anything else is read as text too.

    Returns:
        Lower-case addresses without duplicates, in file order.

    Raises:
        Exception: When the file cannot be read at all (missing, locked,
            corrupt workbook).
    """
    lowered = str(path).lower()
    if lowered.endswith((".xlsx", ".xlsm", ".xltx")):
        return extract_emails(_workbook_text(path))
    return extract_emails(_file_text(path))


def _workbook_text(path: str) -> str:
    """Return every cell of every sheet of an Excel file as one text blob.

    openpyxl is imported lazily so the application starts without it.

    Args:
        path: Workbook path.
    """
    from openpyxl import load_workbook

    parts: list[str] = []
    workbook = load_workbook(path, read_only=True, data_only=True)
    try:
        for sheet in workbook.worksheets:
            for row in sheet.iter_rows(values_only=True):
                parts.extend(str(cell) for cell in row if cell is not None)
    finally:
        workbook.close()
    return "\n".join(parts)


def _file_text(path: str) -> str:
    """Return a text file's content, guessing the encoding.

    Customer CSVs arrive as UTF-8 with and without BOM and as Windows-1252;
    a decode error must not lose the whole file, so the last pass replaces
    undecodable bytes instead of raising.

    Args:
        path: File path.
    """
    for encoding in ("utf-8-sig", "cp1252"):
        try:
            with open(path, encoding=encoding) as handle:
                return handle.read()
        except UnicodeDecodeError:
            continue
    with open(path, encoding="utf-8", errors="replace") as handle:
        return handle.read()


def prefilter(
    emails: Iterable[str],
    denylist: Optional[frozenset[str]] = None,
    seen_domains: Optional[set[str]] = None,
) -> list[EmailLead]:
    """Turn addresses into candidates and drop the hopeless ones.

    No network, no database, no model — this runs first precisely so that
    nothing further down the pipeline is spent on an address that could never
    have produced a company.

    Order matters for the log the customer reads: an address is reported as
    freemail rather than as a duplicate when it is both, because "your list is
    half private mailboxes" is the actionable finding.

    Args:
        emails: Addresses, already extracted from the input.
        denylist: Registrable domains that are portals rather than companies
            (:func:`discovery.candidate_filter.load_denylist`). None disables
            that check.
        seen_domains: Domains already taken; updated in place, so a second
            call continues the same batch.

    Returns:
        Every candidate, rejected ones included and in input order, so the
        caller can report what happened to each address.
    """
    taken = seen_domains if seen_domains is not None else set()
    leads: list[EmailLead] = []

    for raw in emails:
        email = normalize_email(raw)
        lead = EmailLead(email=email or str(raw).strip()[:254])
        leads.append(lead)

        if not is_valid_email(email):
            lead.reject(REJECT_MALFORMED)
            continue

        lead.email = email
        local, _, mail_domain = email.rpartition("@")
        if local.lower() in _UNUSABLE_LOCAL_PARTS:
            lead.reject(REJECT_UNUSABLE)
            continue

        if is_freemail(mail_domain):
            lead.reject(REJECT_FREEMAIL, mail_domain)
            continue

        # The registrable domain, not the mail host: a lead reachable at
        # mail.muster-gmbh.de has its website on muster-gmbh.de.
        domain = registered_domain(mail_domain)
        if not domain:
            lead.reject(REJECT_NO_DOMAIN, mail_domain)
            continue
        lead.domain = domain

        if denylist and domain in denylist:
            lead.reject(REJECT_DENYLISTED, domain)
            continue

        if domain in taken:
            lead.reject(REJECT_DUPLICATE, domain)
            continue
        taken.add(domain)

    return leads


def mark_existing(
    leads: list[EmailLead],
    by_domain: dict,
    by_email: dict,
) -> None:
    """Drop candidates the database already knows.

    Both keys are checked because either one alone misses a real duplicate: a
    company can be stored with a different address on the same website, or with
    this address and no website at all.

    Args:
        leads: Candidates; the pending ones are updated in place.
        by_domain: ``{domain: company_id}`` from
            ``db.companies.find_companies_by_domains``.
        by_email: ``{email: company_id}`` from ``db.companies.find_existing_companies``.
    """
    for lead in leads:
        if lead.status != STATUS_PENDING:
            continue
        existing = by_domain.get(lead.domain) or by_email.get(lead.email)
        if not existing:
            continue
        lead.company_id = int(existing)
        lead.reject(REJECT_EXISTING, f"Firma Nr. {existing}")


def is_bulk_source(source: Optional[str]) -> bool:
    """Return True for a source that is a bulk map extract, not a chosen list.

    A company from OpenStreetMap or Overture was never picked by anyone — it is
    there because it is on the map. When the customer's own list names it, the
    list is the better answer to "where does this lead come from", so these are
    the sources an import offers to replace by default. Every other source
    (an association list, a fair, a discovery run) was a decision and is only
    replaced when the user ticks it.

    Args:
        source: A ``companies.source`` value, possibly None.

    Returns:
        True for ``osm``, ``osm_*`` and ``overture`` (case-insensitive).
    """
    value = (source or "").strip().lower()
    return value == "overture" or value == "osm" or value.startswith("osm_")


@dataclass
class SourceGroup:
    """Companies already in the database that share one current source.

    Attributes:
        source: Their current ``companies.source``; None when it is empty.
        ids: Their company ids, ascending.
        bulk: True when :func:`is_bulk_source` — offered pre-ticked.
    """

    source: Optional[str]
    ids: list[int]
    bulk: bool


def group_existing_by_source(
    existing: dict[int, Optional[str]],
    new_source: str,
) -> list[SourceGroup]:
    """Group the already-known companies of a run by their current source.

    Companies that already carry *new_source* are left out — there is nothing
    to change on them, which is also what makes re-running the same list safe.
    The comparison ignores case because the campaign filter does too.

    Args:
        existing: ``{company_id: current source}`` of the companies the run
            found in the database.
        new_source: The source the run imports with.

    Returns:
        One group per current source, the largest first.
    """
    target = (new_source or "").strip().lower()
    by_source: dict[Optional[str], list[int]] = {}
    for company_id, source in existing.items():
        clean = (source or "").strip() or None
        if (clean or "").lower() == target:
            continue
        by_source.setdefault(clean, []).append(int(company_id))
    groups = [
        SourceGroup(source=source, ids=sorted(ids), bulk=is_bulk_source(source))
        for source, ids in by_source.items()
    ]
    groups.sort(key=lambda group: (-len(group.ids), group.source or ""))
    return groups


def probe_domains(
    leads: list[EmailLead],
    fetcher: Callable[[str, int], object],
    timeout: int = 15,
    parallel: int = 8,
    is_stopped: Optional[Callable[[], bool]] = None,
    on_progress: Optional[Callable[[int, int], None]] = None,
) -> list[EmailLead]:
    """Ask every pending domain over HTTP whether it is a working website.

    This is the "is the domain any good" gate. It is deliberately an HTTP
    fetch and not a DNS or MX lookup: the domain has to serve a page that can
    be scraped for the company behind it, which is a strictly stronger
    requirement than resolving, and one that a parked or expired domain fails.

    *fetcher* is injected (normally ``shared.http_fetcher.
    fetch_with_diagnostics``) so this function can be tested without network
    access. A returned object carrying ``final_url`` counts as alive; anything
    else is treated as the failure it describes (``kind``, ``http_status``).

    Args:
        leads: Candidates; the pending ones are updated in place.
        fetcher: ``(url, timeout) -> FetchResult | FetchFailure``.
        timeout: Per-request timeout in seconds.
        parallel: Concurrent probes.
        is_stopped: Polled between results; stops the pass when True.
        on_progress: Called ``(done, total)`` after each result.

    Returns:
        The candidates that answered, in input order.
    """
    from concurrent.futures import ThreadPoolExecutor

    from shared.concurrency import iter_completed_windowed

    pending = [lead for lead in leads if lead.status == STATUS_PENDING]
    if not pending:
        return []

    total = len(pending)
    done = 0
    workers = max(1, int(parallel))
    with ThreadPoolExecutor(max_workers=workers) as pool:
        futures = iter_completed_windowed(
            pool,
            pending,
            lambda lead: pool.submit(_probe_one, lead, fetcher, timeout),
            window=workers * 2,
        )
        for future in futures:
            try:
                lead, result = future.result()
            except Exception as exc:  # a probe must never kill the run
                logger.warning(f"Domain probe crashed: {exc}")
                done += 1
                continue

            final_url = getattr(result, "final_url", "")
            if final_url:
                lead.status = STATUS_ALIVE
                lead.final_url = final_url
                lead.http_status = 200
            else:
                lead.http_status = int(getattr(result, "http_status", 0) or 0)
                detail = str(getattr(result, "kind", "") or "")
                if lead.http_status:
                    detail = f"{detail} {lead.http_status}".strip()
                lead.reject(REJECT_DEAD, detail)

            done += 1
            if on_progress is not None:
                on_progress(done, total)
            if is_stopped is not None and is_stopped():
                logger.info("Domain probe stopped by user")
                break

    return [lead for lead in leads if lead.status == STATUS_ALIVE]


def _probe_one(lead: EmailLead, fetcher: Callable[[str, int], object], timeout: int):
    """Fetch one candidate's homepage.

    Args:
        lead: Candidate to probe.
        fetcher: Fetch function.
        timeout: Per-request timeout in seconds.

    Returns:
        Tuple ``(lead, fetch result)``.
    """
    return lead, fetcher(lead.website, timeout)
