"""FP / miss statistics of multi dev runs, split by candidate place (pool 1 / pool 2).

    python research/wz2025/rounds/r1/A/fpstats.py VARIANT [VARIANT ...]
"""
import sys
from collections import Counter
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parents[2] / "harness"))
import lab  # noqa: E402 - imported after the sys.path setup above
from errors import find_spec, place  # noqa: E402 - imported after the sys.path setup above


def stats(name: str) -> dict:
    """Count secondaries, hits and misses by place for one variant."""
    variant = find_spec(name)
    answers = lab.load_results(name, "multi", "dev")
    cands = lab.load_candidates(variant.candidates, "multi")
    count = Counter()
    fps = {}
    for item in lab.load_items("multi", "dev"):
        if not item.gold or item.key not in answers:
            continue
        ours = answers[item.key]["codes"]
        ranked = cands.get(item.key, [])[:variant.top_k]
        for code in ours[1:]:
            where = "pool2" if place(code, ranked) == "pool2" else "pool1"
            ok = code in item.gold
            count[f"{where}_{'tp' if ok else 'fp'}"] += 1
            if not ok:
                fps.setdefault(item.key, []).append(code)
        for code in dict.fromkeys(item.gold[1:]):
            if code not in ours:
                count["miss_" + place(code, ranked).split()[0].lstrip("#")[:5]] += 1
        count["sites"] += 1
        count["main_ok"] += bool(ours) and ours[0] == item.gold[0]
    return {"count": count, "fps": fps}


def main() -> None:
    """Print the counts of each variant and the FPs shared by all."""
    results = {name: stats(name) for name in sys.argv[1:]}
    for name, res in results.items():
        cnt = res["count"]
        print(name, dict(sorted(cnt.items())))
    if len(results) > 1:
        names = list(results)
        shared = 0
        for key, codes in results[names[0]]["fps"].items():
            for code in codes:
                if all(code in results[n]["fps"].get(key, []) for n in names[1:]):
                    shared += 1
        print("FPs in all runs:", shared)


if __name__ == "__main__":
    main()
