"""Free simulation of a router: documents meeting COND take VARIANT's stored
answer, all others the base's (lr1_Q_k1m). Exact when VARIANT differs from
the base only in what the router switches (lite is deterministic at
temperature 0, checked in NOTES.md E0). Scored like board.py on a scratch
copy; nothing is written to research/wz2025/results.

    python research/wz2025/rounds/lr2/R/sim.py VARIANT COND [COND ...] [--base lr1_Q_k1m]

COND: a route of run_r.py (T, S94, H, F, all).
"""
import json
import shutil
import sys
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parents[2] / "harness"))
sys.path.insert(0, str(HERE))
import lab  # noqa: E402 - imported after the sys.path setup above
from run_r import route  # noqa: E402 - imported after the sys.path setup above


def main() -> None:
    """Merge, score, print one line per condition."""
    args = [a for a in sys.argv[1:] if not a.startswith("--")]
    base = sys.argv[sys.argv.index("--base") + 1] if "--base" in sys.argv else "lr1_Q_k1m"
    args = [a for a in args if a != base]
    variant, conds = args[0], args[1:]
    real, tmp = lab.RESULTS, Path(tempfile.mkdtemp())
    shutil.copytree(real / base, tmp / base)
    names = []
    for cond in conds:
        name = f"sim_{variant}_{cond}"
        names.append(name)
        (tmp / name).mkdir()
        for ds in lab.DATASETS:
            cands = lab.load_candidates("r_snip10", ds)
            ref, var = lab.load_results(base, ds, "dev"), lab.load_results(variant, ds, "dev")
            with (tmp / name / f"{ds}_dev.jsonl").open("w", encoding="utf-8") as handle:
                for key, row in ref.items():
                    codes = [c for c, _ in cands.get(key, [])[:10]]
                    handle.write(json.dumps(var[key] if route(cond, codes) else row) + "\n")
    lab.RESULTS = tmp
    try:
        for name in [base, *names]:
            g, m = lab.metrics_golden(name, "dev"), lab.metrics_multi(name, "dev")
            pair = lab.paired_primary(name, base, "dev") if name != base else None
            print(f"{name:30} golden " + " ".join(f"{x:5.1%}" for x in g["levels"])
                  + (f" (+{pair['only_a']}/-{pair['only_b']} p={pair['p_sign']:.2f})"
                     if pair else "")
                  + " | multi " + " ".join(f"{x:5.1%}" for x in m["main_levels"])
                  + f" | F1 {m['f1']:.1%} codes {m['codes_per_site']:.2f}"
                  f" | base ${g['base_usd_batch']:.0f}")
    finally:
        lab.RESULTS = real
        shutil.rmtree(tmp)


if __name__ == "__main__":
    main()
