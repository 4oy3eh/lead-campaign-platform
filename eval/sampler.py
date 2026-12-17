#!/usr/bin/env python3
"""Choosing which documents get read, and how much each one stands for.

Random sampling is useless here. Junk is roughly 0.6 % of the cache, so 300
random documents contain one or two of it, and a precision figure computed on
two documents is noise with a decimal point. The sample is therefore stratified
towards the decisions that are actually in doubt — the empty/ok boundary, the
documents sitting near the dominance thresholds — and every sampled document
carries a **weight**: how many corpus documents it speaks for. Metrics multiply
by that weight to undo the oversampling (see :mod:`eval.metrics`).

Everything here is pure and deterministic: same documents plus same seed gives
the same sample, byte for byte, which is what makes two evaluation runs
comparable.
"""
from __future__ import annotations

import logging
import random
from collections import defaultdict
from collections.abc import Iterable, Sequence
from dataclasses import dataclass

from enrichment.site_extractor import assemble
from enrichment.site_extractor.models import CompactSiteDoc, ExtractConfig
from eval.replay import current_status

logger = logging.getLogger(__name__)

# Signal-score bands. The 5-20 band is the whole argument: 5 is the current
# empty/ok threshold and the range just above it is where a word count stops
# telling real companies from filler, so that is where reading documents pays.
SCORE_BUCKETS: tuple[tuple[int, int, str], ...] = (
    (0, 0, "s0"),
    (1, 4, "s1-4"),
    (5, 20, "s5-20"),
    (21, 100, "s21-100"),
    (101, 500, "s101-500"),
    (501, 10**9, "s501+"),
)

# Marker families whose *share* of the document decides a junk verdict, read
# straight out of the module under test. Private names on purpose: this is the
# measuring instrument, and it has to see the thresholds exactly as the
# detector applies them rather than a copy that can drift away from them.
_MARKER_FAMILIES: tuple[tuple[str, ...], ...] = (
    assemble._PARKED_MARKERS,
    assemble._BLOCKWALL_MARKERS,
    assemble._ERRORDUMP_MARKERS,
)

# How far either side of a threshold counts as "the verdict could have gone the
# other way". Half the distance to the nearest measured population on each side
# (see the notes on _MIN_JUNK_SHARE in assemble.py), so the band holds the
# fragile cases without swallowing the clear ones.
_BORDER_LOW = assemble._MIN_JUNK_SHARE * 0.5
_BORDER_HIGH = assemble._MIN_JUNK_SHARE * 1.7

# Documents are read by a human. Past a few thousand characters the reading
# stops being careful, and the judge must see exactly what the human saw, so
# the cut happens here, once, for both.
DEFAULT_MAX_TEXT_CHARS = 4_000
_TRUNCATION_MARK = "\n[... truncated for labelling ...]"

SPLIT_CALIB = "calib"
SPLIT_HOLDOUT = "holdout"


@dataclass(frozen=True)
class SampleItem:
    """One document selected for labelling — the blind view of it.

    Carries no status, no signal score and no junk verdict: an annotator who
    sees the machine's answer agrees with it, and the whole point of the golden
    set is an answer that was arrived at independently.

    Attributes:
        website: Cache key of the document.
        stratum: Stratum it was drawn from.
        weight: How many corpus documents it stands for.
        split: ``calib`` or ``holdout``.
        language: Detected language code, shown so neither reader penalises a
            document for not being German.
        text: The assembled document, truncated for reading.
    """

    website: str
    stratum: str
    weight: float
    split: str
    language: str
    text: str

    def to_row(self) -> dict[str, object]:
        """Return the worklist row written to disk.

        Returns:
            Mapping ready for ``json.dumps``.
        """
        return {
            "website": self.website,
            "stratum": self.stratum,
            "weight": round(self.weight, 4),
            "split": self.split,
            "language": self.language,
            "text": self.text,
        }


def score_bucket(score: int) -> str:
    """Return the name of the signal-score band *score* falls in.

    Args:
        score: A document's signal score.

    Returns:
        Bucket name from :data:`SCORE_BUCKETS`.
    """
    for low, high, name in SCORE_BUCKETS:
        if low <= score <= high:
            return name
    return SCORE_BUCKETS[-1][2]


def language_bucket(language: str) -> str:
    """Group a language code into de / en / other / none.

    Args:
        language: ISO 639-1 code, possibly empty.

    Returns:
        Bucket name.
    """
    code = (language or "").strip().lower()
    if not code:
        return "none"
    return code if code in ("de", "en") else "other"


def junk_border(text: str) -> bool:
    """Report whether a document sits near a junk threshold.

    These are the documents where the verdict is one sentence away from
    flipping, and where reading is worth the most: a threshold can only be
    defended against the documents it nearly rejected.

    Args:
        text: Assembled document text.

    Returns:
        True when any junk detector's evidence lands in the fragile band.
    """
    if not text.strip():
        return False
    units = assemble.text_units(text)
    for markers in _MARKER_FAMILIES:
        share = assemble.marker_share(units, markers)
        if _BORDER_LOW <= share < _BORDER_HIGH:
            return True
    lowered = text.lower()
    consent = sum(1 for marker in assemble._CONSENT_MARKERS if marker in lowered)
    if assemble._MIN_CONSENT_MARKERS - 2 <= consent <= assemble._MIN_CONSENT_MARKERS:
        return True
    spam = len({m.group(1).lower() for m in assemble._SPAM_RE.finditer(text)})
    return 0 < spam < assemble._MIN_SPAM_MARKERS + 1


def stratum_key(doc: CompactSiteDoc, config: ExtractConfig | None = None) -> str:
    """Return the stratum a document belongs to.

    Three axes, not six. Every extra axis multiplies the number of strata, and
    with a few hundred documents to read a fine grid degenerates into one
    document per cell — which is random sampling with extra steps. Language,
    fetch method and section coverage are handled instead by
    :func:`secondary_key`, which spreads them *within* a stratum.

    The status axis is the **replayed** verdict, never the stored column: a
    third of the cache carries a status from an older version of the filters
    (see :mod:`eval.replay`), and stratifying on those would spend the reading
    budget on decisions nothing makes any more, while today's junk sat diluted
    in the ``ok`` strata.

    Args:
        doc: The cached document.
        config: Thresholds to replay with; defaults to the shipped ones.

    Returns:
        Stratum name, e.g. ``ok|s5-20|border``.
    """
    edge = "border" if junk_border(doc.assembled_text) else "clear"
    status = current_status(doc, config)
    return f"{status}|{score_bucket(doc.signal_score)}|{edge}"


def secondary_key(doc: CompactSiteDoc) -> str:
    """Return the balancing key used to order picks inside a stratum.

    Args:
        doc: The cached document.

    Returns:
        Key combining language, fetch method and which sections were found.
    """
    sections = "".join(
        flag
        for flag, value in (("L", doc.leistungen), ("I", doc.impressum))
        if value.strip()
    )
    method = doc.fetch_method or "none"
    return f"{language_bucket(doc.language)}|{method}|{sections or '-'}"


def stratify(
    docs: Iterable[CompactSiteDoc],
    size: int,
    seed: int = 20260822,
    holdout_share: float = 0.4,
    max_text_chars: int = DEFAULT_MAX_TEXT_CHARS,
    config: ExtractConfig | None = None,
) -> list[SampleItem]:
    """Draw a stratified, weighted, reproducible sample.

    Strata are visited round-robin, so a stratum holding four documents is
    represented as well as one holding two thousand — that is the oversampling
    the weights then undo.

    Args:
        docs: The corpus, as decoded cache documents.
        size: How many documents to draw. More than the corpus holds draws all
            of it.
        seed: Sampling seed; the same seed always yields the same sample.
        holdout_share: Fraction reserved for held-out evaluation. The judge is
            never calibrated on these, so its measured agreement is not the
            agreement it was fitted to.
        max_text_chars: Reading cap applied to every document.
        config: Thresholds the status axis is replayed with.

    Returns:
        The sample, ordered stratum-round-robin.
    """
    by_stratum: dict[str, list[CompactSiteDoc]] = defaultdict(list)
    for doc in docs:
        by_stratum[stratum_key(doc, config)].append(doc)
    if not by_stratum:
        return []

    ordered = {
        name: _order_stratum(members, seed, name)
        for name, members in sorted(by_stratum.items())
    }
    picks = _round_robin(ordered, size)
    weights = {
        name: len(by_stratum[name]) / len(chosen)
        for name, chosen in picks.items()
        if chosen
    }
    logger.info(
        f"Sampled {sum(len(v) for v in picks.values())} of "
        f"{sum(len(v) for v in by_stratum.values())} documents "
        f"across {len(picks)} strata"
    )
    return _assemble_items(picks, weights, holdout_share, max_text_chars)


def _order_stratum(
    members: Sequence[CompactSiteDoc],
    seed: int,
    stratum: str,
) -> list[CompactSiteDoc]:
    """Shuffle one stratum, then interleave it by :func:`secondary_key`.

    The shuffle makes the choice unbiased; the interleave makes the *first* few
    picks cover distinct languages, fetch methods and section shapes, which is
    what matters when a stratum only contributes two documents.

    Args:
        members: Every corpus document in the stratum.
        seed: Sampling seed.
        stratum: Stratum name, mixed into the seed so two strata do not shuffle
            in lockstep.

    Returns:
        The stratum's documents in pick order.
    """
    shuffled = sorted(members, key=lambda doc: doc.website)
    random.Random(f"{seed}:{stratum}").shuffle(shuffled)

    groups: dict[str, list[CompactSiteDoc]] = defaultdict(list)
    for doc in shuffled:
        groups[secondary_key(doc)].append(doc)
    queues = [groups[key] for key in sorted(groups)]

    interleaved: list[CompactSiteDoc] = []
    while queues:
        queues = [queue for queue in queues if queue]
        for queue in queues:
            interleaved.append(queue.pop(0))
    return interleaved


def _round_robin(
    ordered: dict[str, list[CompactSiteDoc]],
    size: int,
) -> dict[str, list[CompactSiteDoc]]:
    """Take documents one stratum at a time until *size* are collected.

    Args:
        ordered: Stratum name to its documents in pick order.
        size: Total number of documents wanted.

    Returns:
        Stratum name to the documents drawn from it.
    """
    picks: dict[str, list[CompactSiteDoc]] = {name: [] for name in ordered}
    cursors = {name: 0 for name in ordered}
    taken = 0
    while taken < size:
        progressed = False
        for name in sorted(ordered):
            if taken >= size:
                break
            index = cursors[name]
            if index >= len(ordered[name]):
                continue
            picks[name].append(ordered[name][index])
            cursors[name] = index + 1
            taken += 1
            progressed = True
        if not progressed:
            break
    return {name: chosen for name, chosen in picks.items() if chosen}


def _assemble_items(
    picks: dict[str, list[CompactSiteDoc]],
    weights: dict[str, float],
    holdout_share: float,
    max_text_chars: int,
) -> list[SampleItem]:
    """Flatten the per-stratum picks into the final, split sample.

    The split is assigned over the round-robin order rather than per stratum:
    consecutive picks come from different strata, so a running quota spreads
    both splits evenly without giving a two-document stratum a whole holdout.

    Args:
        picks: Stratum name to the documents drawn from it.
        weights: Stratum name to corpus weight per document.
        holdout_share: Fraction to reserve for held-out evaluation.
        max_text_chars: Reading cap applied to every document.

    Returns:
        The sample items.
    """
    flat: list[tuple[str, CompactSiteDoc]] = []
    for position in range(max(len(chosen) for chosen in picks.values())):
        for name in sorted(picks):
            if position < len(picks[name]):
                flat.append((name, picks[name][position]))

    share = min(max(holdout_share, 0.0), 1.0)
    items: list[SampleItem] = []
    for index, (name, doc) in enumerate(flat):
        crossed = int((index + 1) * share) > int(index * share)
        items.append(
            SampleItem(
                website=doc.website,
                stratum=name,
                weight=weights[name],
                split=SPLIT_HOLDOUT if crossed else SPLIT_CALIB,
                language=doc.language,
                text=clip(doc.assembled_text, max_text_chars),
            )
        )
    return items


def clip(text: str, max_chars: int) -> str:
    """Cut *text* to *max_chars*, marking that it was cut.

    Args:
        text: Assembled document text.
        max_chars: Maximum characters to keep; zero or less keeps everything.

    Returns:
        The text, truncated at a whitespace boundary where one is near the cut.
    """
    if max_chars <= 0 or len(text) <= max_chars:
        return text
    head = text[:max_chars]
    boundary = head.rfind("\n")
    if boundary < max_chars // 2:
        boundary = head.rfind(" ")
    if boundary >= max_chars // 2:
        head = head[:boundary]
    return head.rstrip() + _TRUNCATION_MARK


def stratum_sizes(
    docs: Iterable[CompactSiteDoc],
    config: ExtractConfig | None = None,
) -> dict[str, int]:
    """Count the corpus by stratum.

    Used to report what the sample was drawn from, and to sanity-check weights
    computed in an earlier run against the corpus as it stands now.

    Args:
        docs: The corpus.
        config: Thresholds the status axis is replayed with.

    Returns:
        Stratum name to document count, ordered by name.
    """
    counts: dict[str, int] = defaultdict(int)
    for doc in docs:
        counts[stratum_key(doc, config)] += 1
    return dict(sorted(counts.items()))
