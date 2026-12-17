"""Golden dev per-document primary diff of two variants (free, reads results).

    python research/wz2025/rounds/r2/E/gdiff.py VARIANT_A VARIANT_B [--prefix 94]

Prints documents where exactly one variant is right, and, with --prefix,
every document whose gold primary starts with the prefix.
"""
import sys
from pathlib import Path

sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(__file__).resolve().parents[3] / "harness"))
import lab  # noqa: E402 - imported after the sys.path setup above


def main() -> None:
    """Print the paired differences."""
    a, b = sys.argv[1], sys.argv[2]
    prefix = sys.argv[sys.argv.index("--prefix") + 1] if "--prefix" in sys.argv else None
    ra, rb = lab.load_results(a, "golden", "dev"), lab.load_results(b, "golden", "dev")
    for item in lab.load_items("golden", "dev"):
        gold = item.gold[0]
        ca = (ra.get(item.key, {}).get("codes") or ["-"])[0]
        cb = (rb.get(item.key, {}).get("codes") or ["-"])[0]
        tag = None
        if (ca == gold) != (cb == gold):
            tag = "A+" if ca == gold else "B+"
        elif prefix and gold.startswith(prefix):
            tag = "ok" if ca == gold else "--"
        if tag:
            print(f"{tag} {item.key[:48]:48} gold {gold}  A {ca}  B {cb}")


if __name__ == "__main__":
    main()
