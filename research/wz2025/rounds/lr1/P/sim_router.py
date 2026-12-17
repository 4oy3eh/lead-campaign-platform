"""Free simulation: route by candidate set, then score like board.py.

    python research/wz2025/rounds/lr1/P/sim_router.py VARIANT [VARIANT ...] [--prefix 94]

For each VARIANT, a document whose candidates (r_snip10 top 10) contain a code
starting with --prefix takes VARIANT's stored answer, every other document
takes ret25_snip10's. Exact for a router that sends those documents to
VARIANT's prompt and the rest to V3, because 2.5-lite at temperature 0 gives
identical answers to identical prompts. Writes merged results to a scratch
folder only (never to research/wz2025/results).
"""
import json
import shutil
import sys
import tempfile
from pathlib import Path

sys.dont_write_bytecode = True
HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parents[2] / "harness"))
import lab  # noqa: E402 - imported after the sys.path setup above

REF = "ret25_snip10"
args = [a for a in sys.argv[1:] if not a.startswith("--")]
prefix = sys.argv[sys.argv.index("--prefix") + 1] if "--prefix" in sys.argv else "94"
args = [a for a in args if a != prefix]
real = lab.RESULTS
tmp = Path(tempfile.mkdtemp())
names = [REF]
shutil.copytree(real / REF, tmp / REF)
for variant in args:
    name = f"sim_{variant}_r{prefix}"
    names.append(name)
    (tmp / name).mkdir()
    for ds in ("golden", "multi"):
        cands = lab.load_candidates("r_snip10", ds)
        ref = lab.load_results(REF, ds, "dev")
        var = lab.load_results(variant, ds, "dev")
        with (tmp / name / f"{ds}_dev.jsonl").open("w", encoding="utf-8") as handle:
            for key, row in ref.items():
                routed = any(c.startswith(prefix) for c, _ in cands.get(key, [])[:10])
                handle.write(json.dumps(var[key] if routed else row) + "\n")
lab.RESULTS = tmp
for name in names:
    g, m = lab.metrics_golden(name, "dev"), lab.metrics_multi(name, "dev")
    pair = lab.paired_primary(name, REF, "dev") if name != REF else None
    print(f"{name:28} golden " + " ".join(f"{x:5.1%}" for x in g["levels"])
          + (f" ({pair['only_a']}/-{pair['only_b']} p={pair['p_sign']:.2f})" if pair else "")
          + " | multi " + " ".join(f"{x:5.1%}" for x in m["main_levels"])
          + f" | F1 {m['f1']:.1%} prec {m['precision']:.1%} found {m['recall']:.1%}"
          f" codes {m['codes_per_site']:.2f} | base ${g['base_usd_batch']:.0f}")
lab.RESULTS = real
shutil.rmtree(tmp)
