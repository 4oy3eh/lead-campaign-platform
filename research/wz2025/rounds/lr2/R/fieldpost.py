"""Free: the routed fields' answers against the primary code, and a
simulated post-processing step "the field's code wins inside its family".

    python research/wz2025/rounds/lr2/R/fieldpost.py VARIANT [--list]

Post-processing (one call per document, applied to the same answer): if the
routed field names a code (e.g. "...: 94.99.9") that is among the candidates,
and the primary code lies in the same family (94.x / 93.1x for the
organisation field, 55.x for the unterkunft field), the primary becomes the
field's code (the old primary is dropped from the secondaries if there).
Prints golden L1-L5 and multi main L5 / F1 for the variant with and without
the step (scored like board.py on a scratch copy; nothing is written to
research/wz2025/results).

Historical: needs the raw model answers in `raw/`, which are not shipped. Kept
as the record of how the published numbers were produced.
"""
import json
import re
import shutil
import sys
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parents[2] / "harness"))
import lab  # noqa: E402 - imported after the sys.path setup above

FAMILY = {"organisation": ("94.", "93.1"), "unterkunft": ("55.",),
          "art_der_organisation": ("94.", "93.1"), "art_der_unterkunft": ("55.",)}
CODE = re.compile(r"(\d\d\.\d\d\.\d)\s*$")


def field_code(data: dict) -> tuple[str | None, tuple]:
    """The code a routed field names, and its family prefixes."""
    for name, family in FAMILY.items():
        value = data.get(name)
        if value:
            match = CODE.search(value)
            return (match.group(1) if match else None), family
    return None, ()


def post(variant: str, ds: str, listing: bool) -> list[dict]:
    """The variant's rows with the step applied."""
    rows = lab.load_results(variant, ds, "dev")
    cands = lab.load_candidates("r_snip10", ds)
    gold = {i.key: i.gold for i in lab.load_items(ds, "dev")}
    raw = HERE / "raw" / f"{variant}_{ds}.jsonl"
    answers = {}
    for line in raw.read_text("utf-8").splitlines():
        rec = json.loads(line)
        try:
            answers[rec["key"]] = json.loads(rec["raw"])
        except (TypeError, json.JSONDecodeError):
            continue
    out = []
    for key, row in rows.items():
        row = dict(row)
        data = answers.get(key)
        codes = list(row.get("codes") or [])
        if data and codes:
            code, family = field_code(data)
            top = [c for c, _ in cands.get(key, [])[:10]]
            if (code and code in top and code != codes[0]
                    and codes[0].startswith(family)):
                new = [code] + [c for c in codes[1:] if c != code]
                if listing:
                    g = (gold.get(key) or ["?"])[0]
                    sign = "+" if code == g else "-" if codes[0] == g else "~"
                    print(f" {sign} {ds[0]} {key[:46]:46} gold {g} {codes[0]} -> {code}")
                row["codes"] = new
        out.append(row)
    return out


def main() -> None:
    """Score the variant with and without the step."""
    variant = sys.argv[1]
    listing = "--list" in sys.argv
    tmp = Path(tempfile.mkdtemp())
    real = lab.RESULTS
    name = f"{variant}_fp"
    for v in (variant, "lr1_Q_k1m"):
        shutil.copytree(real / v, tmp / v)
    (tmp / name).mkdir()
    for ds in lab.DATASETS:
        with (tmp / name / f"{ds}_dev.jsonl").open("w", encoding="utf-8") as handle:
            for row in post(variant, ds, listing):
                handle.write(json.dumps(row) + "\n")
    lab.RESULTS = tmp
    try:
        for v in ("lr1_Q_k1m", variant, name):
            g, m = lab.metrics_golden(v, "dev"), lab.metrics_multi(v, "dev")
            pair = lab.paired_primary(v, "lr1_Q_k1m", "dev") if v != "lr1_Q_k1m" else None
            print(f"{v:22} golden " + " ".join(f"{x:5.1%}" for x in g["levels"])
                  + (f" (+{pair['only_a']}/-{pair['only_b']} p={pair['p_sign']:.2f})"
                     if pair else "")
                  + " | multi " + " ".join(f"{x:5.1%}" for x in m["main_levels"])
                  + f" | F1 {m['f1']:.1%} prec {m['precision']:.1%}"
                  f" found {m['recall']:.1%}")
    finally:
        lab.RESULTS = real
        shutil.rmtree(tmp)


if __name__ == "__main__":
    main()
