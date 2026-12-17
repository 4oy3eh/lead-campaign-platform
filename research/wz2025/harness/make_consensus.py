"""Merge both annotations and the arbiter's decisions into consensus.jsonl.

    python research/wz2025/harness/make_consensus.py

Agreed sites (same main code, same set of codes) take the first annotation;
disputed sites take the arbiter's line from adjudicated_*.jsonl. A disputed
site without a decision is left out and reported.
"""
import json
from pathlib import Path

LAB = Path(__file__).resolve().parents[1]
MULTI = LAB / "data" / "multi"


def main() -> None:
    work = [json.loads(line) for line in
            (MULTI / "adjudicate.jsonl").read_text("utf-8").splitlines() if line.strip()]
    decided = {}
    for path in sorted(MULTI.glob("adjudicated_*.jsonl")):
        for line in path.read_text("utf-8").splitlines():
            if line.strip():
                row = json.loads(line)
                decided[int(row["site"])] = row
    out, missing = [], []
    for row in work:
        if row["status"] == "agreed":
            source = row["first"]
            how = "agreed"
        elif row["site"] in decided:
            source = decided[row["site"]]
            how = "adjudicated"
        else:
            missing.append(row["site"])
            continue
        out.append({"site": row["site"], "website": row["website"],
                    "activities": source.get("activities", []), "how": how,
                    "note": source.get("note", "")})
    (MULTI / "consensus.jsonl").write_text(
        "".join(json.dumps(r, ensure_ascii=False) + "\n" for r in out), encoding="utf-8")
    print(f"consensus: {len(out)} sites ({sum(r['how'] == 'agreed' for r in out)} agreed, "
          f"{sum(r['how'] == 'adjudicated' for r in out)} adjudicated); "
          f"{len(missing)} disputed without a decision: {missing[:10]}")


if __name__ == "__main__":
    main()
