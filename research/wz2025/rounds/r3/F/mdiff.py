"""Multi dev: per-site code differences between variants (free).

    python research/wz2025/rounds/r3/F/mdiff.py VARIANT [VARIANT ...]

Prints every site whose code set differs between the variants, each code
marked + (in the consensus) or - (not), main code first; then per variant
the right / false secondaries and the main codes right.
"""
import sys
from pathlib import Path

sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(__file__).resolve().parents[3] / "harness"))
import lab  # noqa: E402 - imported after the sys.path setup above


def main() -> None:
    """Print the differing sites and a small tally."""
    names = sys.argv[1:]
    res = {n: lab.load_results(n, "multi", "dev") for n in names}
    items = [i for i in lab.load_items("multi", "dev") if i.gold]
    tally = {n: [0, 0, 0] for n in names}
    for item in items:
        sets = []
        for n in names:
            codes = res[n].get(item.key, {}).get("codes") or []
            sets.append(codes)
            tally[n][0] += sum(c in item.gold for c in codes[1:])
            tally[n][1] += sum(c not in item.gold for c in codes[1:])
            tally[n][2] += bool(codes) and codes[0] == item.gold[0]
        if len({(s[:1][0] if s else "-", frozenset(s[1:])) for s in sets}) > 1:
            print(f"{item.key[:44]:44} gold {' '.join(item.gold)}")
            for n, codes in zip(names, sets):
                marks = " ".join(("+" if c in item.gold else "-") + c for c in codes)
                print(f"    {n:22} {marks}")
    for n in names:
        print(f"{n:22} right sec {tally[n][0]:3}  false sec {tally[n][1]:3}  main ok {tally[n][2]}")


if __name__ == "__main__":
    main()
