"""The WZ lab: datasets, variant specs, a budgeted Gemini runner and metrics.

Everything an experiment needs, in one place, so every agent measures the
same way. See research/wz2025/harness/README.md.

The labels ship with the repository; the site texts do not (they are scraped
pages with personal data). Metrics and the leaderboard therefore run offline
on the shipped ``results/``. Judging again (:func:`run`) needs the texts in
``data/golden_docs.json`` / ``data/multi_docs.json`` (local, git-ignored) and
a Gemini key in the app's ``config.json``.
"""
from __future__ import annotations

import hashlib
import json
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path

LAB = Path(__file__).resolve().parents[1]
#: The app root (two levels above research/wz2025): enrichment/, shared/, config.json.
APP = LAB.parents[1]
if str(APP) not in sys.path:
    sys.path.insert(0, str(APP))

DATA = LAB / "data"
#: The adjudicated golden labels, text-free (built by tools/golden.py).
GOLDEN_LABELS = LAB / "golden" / "golden.jsonl"
#: The multi-activity sites and their language, text-free.
MULTI_SITES = DATA / "multi_sites.json"
#: Local copies of the site texts; never committed (see .gitignore).
DOC_TEXTS = {"golden": DATA / "golden_docs.json", "multi": DATA / "multi_docs.json"}
RESULTS = LAB / "results"
LEDGER = LAB / "ledger.jsonl"
BUDGET = LAB / "budget.json"
#: Documents of the whole base, for "what would this cost on everything".
BASE_DOCS = 1_900_000
#: Batch API price relative to the interactive price the lab pays.
BATCH_FACTOR = 0.5
DATASETS = ("golden", "multi")
SPLITS = ("dev", "test", "all")


def split_of(key: str) -> str:
    """The split of a document, fixed by its key's md5: about half each.

    Args:
        key: The document key (the website).

    Returns:
        ``"dev"`` or ``"test"``.
    """
    return "dev" if hashlib.md5(key.encode("utf-8")).hexdigest()[0] in "01234567" else "test"


# =========================================================================
# Datasets
# =========================================================================

@dataclass
class Item:
    """One document to classify and what is known to be right."""

    key: str
    text: str                          # "" when the site texts are not present
    language: str
    gold: list[str] = field(default_factory=list)  # main code first


def multi_labels() -> dict[str, list[str]]:
    """Activity codes per website, main first: the consensus when it exists.

    Returns:
        ``website -> codes``; the first code is the main activity.
    """
    consensus = DATA / "multi" / "consensus.jsonl"
    if consensus.exists():
        rows = [json.loads(line) for line in consensus.read_text("utf-8").splitlines()
                if line.strip()]
        return {r["website"]: [a["code"] for a in r["activities"]
                               if a.get("code") not in (None, "", "KEINER")] for r in rows}
    key = {r["site"]: r["website"] for r in
           json.loads((DATA / "multi" / "key.json").read_text("utf-8"))}
    labels = {}
    for name in ("annot_A.jsonl", "annot_B.jsonl"):
        for line in (DATA / "multi" / name).read_text("utf-8").splitlines():
            if line.strip():
                row = json.loads(line)
                labels[key[row["site"]]] = [
                    a["code"] for a in row["activities"]
                    if a.get("code") not in (None, "", "KEINER")]
    return labels


def doc_texts(dataset: str) -> dict[str, str]:
    """The site texts of a dataset, when a local copy exists.

    Args:
        dataset: ``"golden"`` or ``"multi"``.

    Returns:
        ``key -> text``; empty when the texts are not on this machine.
    """
    path = DOC_TEXTS[dataset]
    if not path.exists():
        return {}
    rows = json.loads(path.read_text("utf-8"))
    key = "site" if dataset == "golden" else "key"
    return {r[key]: r["text"] for r in rows}


def golden_rows() -> list[dict]:
    """The scored rows of the golden label file (excluded documents dropped).

    Returns:
        One dict per document with ``id``, ``language``, ``split``,
        ``primary``, ``secondary`` and the reference sets.
    """
    rows = [json.loads(line) for line in GOLDEN_LABELS.read_text("utf-8").splitlines()
            if line.strip()]
    return [r for r in rows if not r["excluded"]]


def load_items(dataset: str, split: str) -> list[Item]:
    """The documents of a dataset split, in a stable order.

    Labels come from the text-free label files; ``Item.text`` is filled only
    when the local site texts exist (see :func:`doc_texts`).

    Args:
        dataset: ``"golden"`` or ``"multi"``.
        split: ``"dev"``, ``"test"`` or ``"all"``.

    Returns:
        The items, gold codes main first.
    """
    texts = doc_texts(dataset)
    if dataset == "golden":
        return [Item(r["id"], texts.get(r["id"], ""), r["language"], [r["primary"]])
                for r in golden_rows() if split == "all" or r["split"] == split]
    splits = json.loads((DATA / "splits.json").read_text("utf-8"))[dataset]
    labels = multi_labels()
    sites = json.loads(MULTI_SITES.read_text("utf-8"))
    items = [Item(r["key"], texts.get(r["key"], ""), r["language"], labels.get(r["key"], []))
             for r in sites]
    return [i for i in items if split == "all" or splits.get(i.key) == split]


def load_candidates(name: str, dataset: str) -> dict[str, list[list]]:
    """A candidates file: {key: [[code, score], ...]} best first."""
    path = DATA / "candidates" / f"{name}_{dataset}.json"
    return json.loads(path.read_text("utf-8"))


# =========================================================================
# Variants
# =========================================================================

@dataclass
class Variant:
    """One judge configuration under test (a JSON file in variants/)."""

    name: str
    model: str
    template: str                      # path relative to research/wz2025/
    max_secondary: int = 3
    schema: str = "default"            # default | areas_first
    top_k: int = 10
    detailed: int = 0                  # candidates shown with full text; 0 = all
    candidates: str = "baseline"       # data/candidates/<name>_<dataset>.json
    thinking_budget: int | None = None
    thinking_level: str | None = None
    temperature: float | None = None
    max_output_tokens: int = 2048
    notes: str = ""
    author: str = ""

    @classmethod
    def load(cls, path: str | Path) -> Variant:
        data = json.loads(Path(path).read_text("utf-8"))
        return cls(**data)

    def settings(self):
        from enrichment.wz_classifier import batch

        spec = batch.JUDGE_MODELS[self.model]
        temperature = self.temperature
        if temperature is None:
            temperature = (batch.DEFAULT_TEMPERATURE if spec.sampling
                           else batch.MODEL_DEFAULT_TEMPERATURE)
        thinking = {}
        if spec.thinking_budget:
            thinking["thinking_budget"] = self.thinking_budget or 0
        else:
            thinking["thinking_level"] = self.thinking_level or "minimal"
        return batch.JudgeSettings(model=self.model, temperature=temperature,
                                   max_output_tokens=self.max_output_tokens,
                                   top_k=self.top_k, **thinking)


def install_schema(variant: Variant) -> None:
    """Point judge and batch at the variant's response schema and code cap."""
    from enrichment.wz_classifier import batch, judge

    judge.MAX_SECONDARY_CODES = variant.max_secondary
    original = getattr(judge, "_lab_original_schema", judge.response_schema)
    judge._lab_original_schema = original
    if variant.schema == "default":
        chosen = original
    elif variant.schema == "evidence_first":
        # The same fields, the quote generated before the code is chosen.
        def chosen(candidates):
            schema = original(candidates)
            props = schema["properties"]
            order = ["primary_evidence", "primary_code", "primary_confidence"]
            schema["properties"] = {**{k: props[k] for k in order},
                                    **{k: v for k, v in props.items() if k not in order}}
            return schema
    elif variant.schema == "areas_first":
        def chosen(candidates):
            schema = original(candidates)
            areas = {"type": "ARRAY", "maxItems": 4, "items": {
                "type": "OBJECT",
                "properties": {"bereich": {"type": "STRING"},
                               "zitat": {"type": "STRING"}},
                "required": ["bereich", "zitat"]}}
            schema["properties"] = {"geschaeftsbereiche": areas, **schema["properties"]}
            schema["required"] = ["geschaeftsbereiche", *schema["required"]]
            return schema
    else:
        raise ValueError(f"unknown schema {variant.schema!r}")
    judge.response_schema = batch.response_schema = chosen


# =========================================================================
# Budget
# =========================================================================

def spent_usd() -> float:
    """Everything the lab's ledger records."""
    if not LEDGER.exists():
        return 0.0
    return sum(json.loads(line)["usd"] for line in LEDGER.read_text("utf-8").splitlines()
               if line.strip())


def cap_usd() -> float:
    """The lab's total spending cap (budget.json)."""
    return float(json.loads(BUDGET.read_text("utf-8"))["cap_usd"])


def record(entry: dict) -> None:
    """Append one run to the ledger."""
    entry = {"at": datetime.now(timezone.utc).isoformat(timespec="seconds"), **entry}
    with LEDGER.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(entry) + "\n")


# =========================================================================
# Running
# =========================================================================

def result_path(variant: str, dataset: str, split: str) -> Path:
    return RESULTS / variant / f"{dataset}_{split}.jsonl"


def _client():
    from google import genai
    from google.genai import types

    from config_manager import ReadOnlyConfig
    from enrichment.wz_classifier.embeddings import resolve_api_key

    return genai.Client(api_key=resolve_api_key(ReadOnlyConfig(APP / "config.json")),
                        http_options=types.HttpOptions(timeout=120_000))


def _call_with_retry(client, settings, prompt, candidates, attempts: int = 7):
    """One judge call; waits out 429 and 5xx (quota refusals are not billed)."""
    delay = 5.0
    for attempt in range(attempts):
        try:
            return client.models.generate_content(
                model=settings.model, contents=prompt,
                config=settings.generate_config(candidates))
        except Exception as exc:  # noqa: BLE001 - classified below
            code = getattr(exc, "code", None) or getattr(exc, "status_code", None)
            transient = code in (429, 500, 502, 503, 504) or "timed out" in str(exc).lower()
            if not transient or attempt == attempts - 1:
                raise
            time.sleep(delay)
            delay = min(delay * 2, 90.0)
    raise RuntimeError("unreachable")


def run(variant: Variant, dataset: str, split: str, *, agent: str, workers: int = 4,
        max_usd: float = 2.0, limit: int | None = None) -> dict:
    """Judge every document of the split not yet answered; return a summary."""
    from enrichment.wz_classifier import batch, judge
    from enrichment.wz_classifier.index import Candidate
    from shared.wz_taxonomy import get_node

    if split == "test" and agent != "orchestrator":
        raise SystemExit("the test split is measured by the orchestrator only")
    room = cap_usd() - spent_usd()
    if room <= 0:
        raise SystemExit(f"the lab's cap of ${cap_usd():.2f} is spent")
    max_usd = min(max_usd, room)
    install_schema(variant)
    settings = variant.settings()
    template = (LAB / variant.template).read_text(encoding="utf-8")
    candidates = load_candidates(variant.candidates, dataset)
    out = result_path(variant.name, dataset, split)
    out.parent.mkdir(parents=True, exist_ok=True)
    (out.parent / "variant.json").write_text(
        json.dumps(variant.__dict__, indent=1, ensure_ascii=False), encoding="utf-8")
    done = ({json.loads(line)["key"] for line in out.read_text("utf-8").splitlines()
             if line.strip()} if out.exists() else set())
    items = [i for i in load_items(dataset, split) if i.key not in done][:limit]
    if any(not i.text for i in items):
        raise SystemExit(f"no site texts for {dataset}: judging needs a local "
                         f"{DOC_TEXTS[dataset].name} (not shipped, see README)")
    client = _client()
    lock = threading.Lock()
    spent = [0.0]
    failures = []

    def one(item: Item) -> None:
        with lock:
            if spent[0] >= max_usd:
                return
        cands = [Candidate(c, get_node(c).title, float(s))
                 for c, s in candidates.get(item.key, [])[:variant.top_k] if get_node(c)]
        doc = batch.PreparedDoc(website=item.key, content_hash="", text=item.text,
                                language=item.language, candidates=cands)
        prompt = judge.build_prompt(item.text, cands, item.language, template=template,
                                    detailed=variant.detailed)
        try:
            response = _call_with_retry(client, settings, prompt, cands)
        except Exception as exc:  # noqa: BLE001 - reported, a rerun retries it
            with lock:
                failures.append(f"{item.key}: {type(exc).__name__}: {str(exc)[:160]}")
            return
        result, usage, cost = batch.read_reply(doc, response, settings)
        with lock:
            spent[0] += cost
            with out.open("a", encoding="utf-8") as handle:
                handle.write(json.dumps({
                    "key": item.key, "model": variant.model, "outcome": result["outcome"],
                    "codes": [c["code"] for c in result.get("codes") or []],
                    "prompt_tokens": usage.prompt if usage else 0,
                    "output_tokens": usage.output if usage else 0,
                    "thinking_tokens": usage.thinking if usage else 0,
                    "cost": cost}) + "\n")

    with ThreadPoolExecutor(max_workers=workers) as pool:
        list(pool.map(one, items))
    record({"agent": agent, "variant": variant.name, "dataset": dataset,
            "split": split, "documents": len(items), "usd": round(spent[0], 5),
            "failures": len(failures)})
    return {"answered_now": len(items) - len(failures), "usd": spent[0],
            "failures": failures[:5], "failed": len(failures)}


# =========================================================================
# Metrics
# =========================================================================

def load_results(variant: str, dataset: str, split: str) -> dict[str, dict]:
    path = result_path(variant, dataset, split)
    if not path.exists():
        return {}
    return {json.loads(line)["key"]: json.loads(line)
            for line in path.read_text("utf-8").splitlines() if line.strip()}


def _list_cost(answer: dict) -> tuple[float, float]:
    """Interactive and batch list price of one answer, from its tokens.

    The paid ``cost`` includes Gemini's implicit cache discount. A repeated
    run on the same documents gets it and a production run does not, so
    variants are compared on list prices. Rows without ``model`` (none
    should remain) fall back to the paid cost.
    """
    from enrichment.wz_classifier import batch

    model = batch.JUDGE_MODELS.get(answer.get("model", ""))
    if model is None:
        return answer["cost"], answer["cost"] * BATCH_FACTOR
    tokens_out = answer["output_tokens"] + answer["thinking_tokens"]
    standard, bulk = (
        (answer["prompt_tokens"] * price.input + tokens_out * price.output) / 1_000_000
        for price in (model.standard, model.batch))
    return standard, bulk


def _cost_fields(answers: dict) -> dict:
    n = max(len(answers), 1)
    costs = [_list_cost(a) for a in answers.values()]
    return {"usd_per_doc": sum(c[0] for c in costs) / n,
            "base_usd_batch": sum(c[1] for c in costs) / n * BASE_DOCS,
            "output_tokens": sum(a["output_tokens"] for a in answers.values()) / n}


LEVELS = ("L1", "L2", "L3", "L4", "L5")  # Abschnitt .. Unterklasse


def level_hits(gold: str, ours: str | None) -> list[bool]:
    """Whether *ours* matches *gold* at each WZ level, L1 Abschnitt to L5 Unterklasse."""
    from shared.wz_taxonomy import get_node, path

    def by_level(code: str | None) -> dict[int, str]:
        return {get_node(c).level: c for c in path(code)} if code else {}

    want, have = by_level(gold), by_level(ours)
    return [level in want and want[level] == have.get(level) for level in range(1, 6)]


def _level_shares(pairs: list[tuple[str, str | None]]) -> list[float]:
    """Share of (gold, ours) pairs right at each level L1..L5."""
    hits = [level_hits(gold, ours) for gold, ours in pairs]
    return [sum(h[i] for h in hits) / max(len(hits), 1) for i in range(5)]


def metrics_golden(variant: str, split: str) -> dict:
    """Primary accuracy on the golden split, exact and per WZ level."""
    answers = load_results(variant, "golden", split)
    items = {i.key: i for i in load_items("golden", split)}
    pairs = [(items[k].gold[0], a["codes"][0] if a["codes"] else None)
             for k, a in answers.items() if k in items]
    right = sum(gold == ours for gold, ours in pairs)
    n = len(pairs)
    return {"n": n, "of": len(items), "primary": right / max(n, 1), "right": right,
            "levels": _level_shares(pairs), **_cost_fields(answers)}


def metrics_multi(variant: str, split: str) -> dict:
    """Further activities found, secondary precision, F1, main exact."""
    answers = load_results(variant, "multi", split)
    items = [i for i in load_items("multi", split) if i.gold and i.key in answers]
    found = others = sec_ok = sec = main = xdiv = xdiv_found = codes = 0
    for item in items:
        ours = answers[item.key]["codes"]
        codes += len(ours)
        main += bool(ours) and ours[0] == item.gold[0]
        for code in dict.fromkeys(item.gold[1:]):
            others += 1
            found += code in ours
            if not ours or ours[0][:2] != code[:2]:
                xdiv += 1
                xdiv_found += code in ours
        for extra in ours[1:]:
            sec += 1
            sec_ok += extra in item.gold
    recall = found / max(others, 1)
    precision = sec_ok / max(sec, 1)
    f1 = 2 * recall * precision / max(recall + precision, 1e-9)
    return {"n": len(items), "main": main / max(len(items), 1), "recall": recall,
            "precision": precision, "f1": f1, "found": found, "others": others,
            "xdiv_recall": xdiv_found / max(xdiv, 1), "codes_per_site": codes / max(len(items), 1),
            "main_levels": _level_shares([(i.gold[0], (answers[i.key]["codes"] or [None])[0])
                                          for i in items]),
            **_cost_fields(answers)}


def paired_primary(a: str, b: str, split: str) -> dict:
    """Golden documents only a, or only b, got right (for an exact sign test)."""
    ra, rb = load_results(a, "golden", split), load_results(b, "golden", split)
    items = {i.key: i.gold[0] for i in load_items("golden", split)}
    only_a = only_b = 0
    for key in set(ra) & set(rb) & set(items):
        ok_a = bool(ra[key]["codes"]) and ra[key]["codes"][0] == items[key]
        ok_b = bool(rb[key]["codes"]) and rb[key]["codes"][0] == items[key]
        only_a += ok_a and not ok_b
        only_b += ok_b and not ok_a
    from math import comb
    n, k = only_a + only_b, min(only_a, only_b)
    p = min(1.0, 2 * sum(comb(n, i) for i in range(k + 1)) / 2 ** n) if n else 1.0
    return {"only_a": only_a, "only_b": only_b, "p_sign": p}


def offered(candidates: str, dataset: str, split: str, k: int = 10) -> dict:
    """Retrieval only, free: how often the right codes are among the top k.

    golden: the reference primary code.  multi: the main activity, and each
    further activity (also split by "another division than the main").
    """
    cands = load_candidates(candidates, dataset)
    items = [i for i in load_items(dataset, split) if i.gold and i.key in cands]
    main = others = others_hit = xdiv = xdiv_hit = 0
    for item in items:
        top = [c for c, _ in cands[item.key][:k]]
        main += item.gold[0] in top
        for code in dict.fromkeys(item.gold[1:]):
            others += 1
            others_hit += code in top
            if code[:2] != item.gold[0][:2]:
                xdiv += 1
                xdiv_hit += code in top
    n = max(len(items), 1)
    return {"n": len(items), "k": k, "main": main / n,
            "others": others_hit / max(others, 1), "others_n": others,
            "xdiv": xdiv_hit / max(xdiv, 1), "xdiv_n": xdiv}
