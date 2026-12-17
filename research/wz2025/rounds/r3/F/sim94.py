"""Simulate dropping secondary 94 codes when the primary is 94 (free).

    python research/wz2025/rounds/r3/F/sim94.py VARIANT [VARIANT ...]

Reads the stored multi dev results, applies the post-processing and prints
found / precision / F1 before and after, plus the sites that change.
Golden is unaffected (only the primary counts there).

Historical: needs the raw model answers in `raw/`, which are not shipped. Kept
as the record of how the published numbers were produced.
"""
import sys
from pathlib import Path

sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(__file__).resolve().parents[3] / "harness"))
import lab  # noqa: E402 - imported after the sys.path setup above


def post(codes: list[str]) -> list[str]:
    """Drop secondary 94.x codes when the primary is 94.x."""
    if codes and codes[0].startswith("94."):
        return [codes[0]] + [c for c in codes[1:] if not c.startswith("94.")]
    return codes


def score(items: list, answers: dict, fix: bool) -> tuple[float, float, float, int, int]:
    """found, precision, F1, false secondaries, secondaries."""
    found = others = ok = sec = 0
    for item in items:
        ours = answers[item.key]["codes"]
        ours = post(ours) if fix else ours
        for code in dict.fromkeys(item.gold[1:]):
            others += 1
            found += code in ours
        for extra in ours[1:]:
            sec += 1
            ok += extra in item.gold
    rec, prec = found / max(others, 1), ok / max(sec, 1)
    return rec, prec, 2 * rec * prec / max(rec + prec, 1e-9), sec - ok, sec


def main() -> None:
    """One line per variant, then the changed sites."""
    for name in sys.argv[1:]:
        answers = lab.load_results(name, "multi", "dev")
        items = [i for i in lab.load_items("multi", "dev") if i.gold and i.key in answers]
        for fix in (False, True):
            rec, prec, f1, fp, sec = score(items, answers, fix)
            print(f"{name:24} {'post' if fix else 'raw ':4} found {rec:.1%} prec {prec:.1%}"
                  f" F1 {f1:.1%} false {fp} sec {sec}")
        for item in items:
            ours = answers[item.key]["codes"]
            if post(ours) != ours:
                dropped = [c for c in ours if c not in post(ours)]
                tag = ["ok" if c in item.gold else "FP" for c in dropped]
                print(f"   {item.key[:45]:45} gold {item.gold} ours {ours} drop {dropped} {tag}")


if __name__ == "__main__":
    main()
