"""Print every multi dev site's answer from a raw log: gold, primary, secondaries.

    python research/wz2025/rounds/lr2/S/dump.py RAW.jsonl [--only-sec]

Historical: needs the raw model answers in `raw/`, which are not shipped. Kept
as the record of how the published numbers were produced.
"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from feat import entries, lab, load_raw, get_node


def title(code: str) -> str:
    node = get_node(code)
    return (node.title if node else "?")[:50]


def main() -> None:
    raw = load_raw(sys.argv[1])
    only = "--only-sec" in sys.argv
    for item in lab.load_items("multi", "dev"):
        if not item.gold:
            continue
        data = raw.get(item.key, {})
        sec = list(entries(data))
        if only and not sec and len(item.gold) == 1:
            continue
        p = str(data.get("primary_code", ""))
        print(f"=== {item.key}  gold {' '.join(item.gold)}")
        print(f"  wer: {str(data.get('wer',''))[:140]}")
        print(f"  P {p} {'ok' if p == item.gold[0] else 'WRONG'} {title(p)}")
        for code, conf, zitat in sec:
            mark = "ok" if code in item.gold[1:] else ("=main" if code == item.gold[0] else "FP")
            print(f"  S {code} {conf:7} {mark:5} {title(code)} | {zitat[:90]}")
        for code in item.gold[1:]:
            if code not in [c for c, _, _ in sec] and code != p:
                print(f"  M {code} missed {title(code)}")


if __name__ == "__main__":
    main()
