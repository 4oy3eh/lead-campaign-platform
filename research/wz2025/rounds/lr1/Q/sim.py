"""Score secondary-confidence floors offline from this folder's raw logs (free).

    python research/wz2025/rounds/r2/E/sim.py VARIANT|RAW.jsonl [...]

Per variant and floor (all / >=mittel / hoch): multi dev found, precision,
F1, codes per site, and a bootstrap 95 % interval of the F1 difference
against lite25_v3's stored results (sites resampled, 2000 draws, seed 0).

Historical: needs the raw model answers in `raw/`, which are not shipped. Kept
as the record of how the published numbers were produced.
"""
import json
import random
import sys
from pathlib import Path

sys.dont_write_bytecode = True
HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parents[2] / "harness"))
import lab  # noqa: E402 - imported after the sys.path setup above
from enrichment.wz_classifier import judge  # noqa: E402 - imported after the sys.path setup above

REF = "ret25_snip10"
LEVELS = {"niedrig": 0, "mittel": 1, "hoch": 2}


def codes_of(data: dict, floor: int) -> list[str]:
    """Primary plus secondaries whose self-confidence is at least *floor*."""
    primary = str(data.get("primary_code", ""))
    if not primary or primary == judge.NO_CODE:
        return []
    kept = [primary]
    for entry in data.get("secondary_codes") or []:
        if not isinstance(entry, dict):
            continue
        code = str(entry.get("code", ""))
        if code and code != judge.NO_CODE and code not in kept and \
                LEVELS.get(entry.get("confidence"), 0) >= floor:
            kept.append(code)
    return kept[:4]


def site_counts(gold: list[str], ours: list[str]) -> tuple[int, int, int, int]:
    """found, others, correct secondaries, secondaries for one site."""
    others = list(dict.fromkeys(gold[1:]))
    sec = ours[1:]
    return (sum(c in ours for c in others), len(others),
            sum(c in gold for c in sec), len(sec))


def f1(rows: list[tuple[int, int, int, int]]) -> float:
    """F1 of summed counts."""
    found, others, ok, sec = (sum(r[i] for r in rows) for i in range(4))
    rec, prec = found / max(others, 1), ok / max(sec, 1)
    return 2 * rec * prec / max(rec + prec, 1e-9)


def main() -> None:
    """Print one line per variant and floor."""
    items = [i for i in lab.load_items("multi", "dev") if i.gold]
    ref = lab.load_results(REF, "multi", "dev")
    rng = random.Random(0)
    draws = [[rng.randrange(len(items)) for _ in items] for _ in range(2000)]
    ref_rows = [site_counts(i.gold, ref[i.key]["codes"]) for i in items]
    for name in sys.argv[1:]:
        raw = {}
        path = Path(name) if name.endswith(".jsonl") else HERE / "raw" / f"{name}_multi.jsonl"
        for line in path.read_text("utf-8").splitlines():
            row = json.loads(line)
            raw[row["key"]] = judge.parse_json_object(row["raw"] or "") or {}
        for label, floor in (("all", 0), (">=mittel", 1), ("hoch", 2)):
            rows = [site_counts(i.gold, codes_of(raw.get(i.key, {}), floor)) for i in items]
            diffs = sorted(f1([rows[k] for k in d]) - f1([ref_rows[k] for k in d])
                           for d in draws)
            found, others, ok, sec = (sum(r[i] for r in rows) for i in range(4))
            print(f"{name:22} {label:9} found {found / others:4.0%} prec {ok / max(sec, 1):4.0%}"
                  f" F1 {f1(rows):5.1%}  vs v3 {f1(rows) - f1(ref_rows):+5.1%}"
                  f" [{diffs[50]:+.1%}, {diffs[1949]:+.1%}]  sec/site {sec / len(items):.2f}")


if __name__ == "__main__":
    main()
