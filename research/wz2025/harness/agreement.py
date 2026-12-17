"""Inter-annotator agreement and the adjudication worklist of the multi set.

    python research/wz2025/harness/agreement.py

Pairs the two independent annotations of every site:
- sites 1-120: annot_A/annot_B (round 1) with annot_r2_*;
- sites 121-240: annot_r1_* with annot_r2_*.

Prints agreement and writes data/multi/adjudicate.jsonl: one line per site
with both annotations, for the arbiter. Sites where both agree exactly on the
set of codes and the main code are marked "agreed".
"""
import json
from pathlib import Path

LAB = Path(__file__).resolve().parents[1]
MULTI = LAB / "data" / "multi"


def read(pattern: str) -> dict[int, dict]:
    rows = {}
    for path in sorted(MULTI.glob(pattern)):
        for line in path.read_text("utf-8").splitlines():
            if line.strip():
                row = json.loads(line)
                rows[int(row["site"])] = row
    return rows


def codes(row: dict) -> list[str]:
    return [a["code"] for a in row.get("activities", [])
            if a.get("code") not in (None, "", "KEINER")]


def main() -> None:
    first = {**read("annot_A.jsonl"), **read("annot_B.jsonl"), **read("annot_r1_*.jsonl")}
    second = read("annot_r2_*.jsonl")
    key = {r["site"]: r["website"] for r in
           json.loads((MULTI / "key.json").read_text("utf-8"))}
    sites = sorted(set(first) & set(second))
    main_same = set_same = 0
    jaccard = []
    out = []
    for site in sites:
        a, b = codes(first[site]), codes(second[site])
        same_main = (a[:1] == b[:1])
        same_set = set(a) == set(b)
        main_same += same_main
        set_same += same_set and same_main
        union = set(a) | set(b)
        jaccard.append(len(set(a) & set(b)) / len(union) if union else 1.0)
        out.append({"site": site, "website": key[site],
                    "status": "agreed" if same_set and same_main else "disputed",
                    "first": first[site], "second": second[site]})
    (MULTI / "adjudicate.jsonl").write_text(
        "".join(json.dumps(r, ensure_ascii=False) + "\n" for r in out), encoding="utf-8")
    # One worklist per arbiter range, so a rerun never changes a file an
    # arbiter is reading; a range is written once all its sites have both.
    for low, high in ((1, 120), (121, 180), (181, 240)):
        part = [r for r in out if low <= r["site"] <= high]
        name = f"adjudicate_{low:03d}-{high:03d}.jsonl"
        if len(part) == high - low + 1 and not (MULTI / name).exists():
            (MULTI / name).write_text(
                "".join(json.dumps(r, ensure_ascii=False) + "\n" for r in part),
                encoding="utf-8")
            print(f"wrote {name}: "
                  f"{sum(r['status'] == 'disputed' for r in part)} disputed")
    n = max(len(sites), 1)
    print(f"{len(sites)} sites with two annotations")
    print(f"main code identical: {main_same / n:.0%}; whole set identical: "
          f"{set_same / n:.0%}; mean Jaccard of the code sets: "
          f"{sum(jaccard) / n:.2f}")
    print(f"disputed: {sum(r['status'] == 'disputed' for r in out)}")


if __name__ == "__main__":
    main()
