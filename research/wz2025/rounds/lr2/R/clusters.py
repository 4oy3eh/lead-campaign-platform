"""Free analysis: router conditions on r_snip10 top 10 and main-code accuracy
of existing lite variants inside each routed set (golden + multi main, dev).

    python research/wz2025/rounds/lr2/R/clusters.py [VARIANT ...]
"""
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parents[2] / "harness"))
import lab  # noqa: E402 - imported after the sys.path setup above

VARS = sys.argv[1:] or ["lr1_Q_k1m", "lr1_Q_k1p", "lr1_Q_k2", "ret25_snip10",
                        "lr1_P_sec", "lr1_P_r94"]


def pref(codes, p):
    return any(c.startswith(p) for c in codes)


def sec_c(codes):
    """A manufacturing (Abschnitt C, divisions 10-33) candidate."""
    return any(10 <= int(c[:2]) <= 33 for c in codes)


CONDS = {
    "55>=2": lambda cs: sum(c.startswith("55.") for c in cs) >= 2,
    "55any": lambda cs: pref(cs, "55."),
    "01+47": lambda cs: pref(cs, "01.") and pref(cs, "47."),
    "47+C": lambda cs: pref(cs, "47.") and sec_c(cs),
    "46|47+C": lambda cs: (pref(cs, "47.") or pref(cs, "46.")) and sec_c(cs),
    "93+94": lambda cs: pref(cs, "93.") and pref(cs, "94."),
    "94any": lambda cs: pref(cs, "94."),
    "all": lambda cs: True,
}


def main() -> None:
    """Print, per condition and dataset, n routed and right counts per variant."""
    for ds in lab.DATASETS:
        items = {i.key: i for i in lab.load_items(ds, "dev") if i.gold}
        cands = lab.load_candidates("r_snip10", ds)
        res = {v: lab.load_results(v, ds, "dev") for v in VARS}
        print(f"\n{ds}: " + " ".join(f"{v[-9:]:>9}" for v in VARS))
        for name, cond in CONDS.items():
            keys = [k for k in items if cond([c for c, _ in cands.get(k, [])[:10]])]
            right = []
            for v in VARS:
                n = 0
                for k in keys:
                    row = res[v].get(k)
                    if row and row.get("codes") and row["codes"][0] == items[k].gold[0]:
                        n += 1
                right.append(n)
            print(f"{name:8} n={len(keys):3} " + " ".join(f"{r:9}" for r in right))


if __name__ == "__main__":
    main()
