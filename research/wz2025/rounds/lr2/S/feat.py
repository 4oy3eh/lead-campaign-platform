"""Free analysis: precision of lite's secondaries by feature, from raw logs.

    python research/wz2025/rounds/lr2/S/feat.py RAW.jsonl [...]

RAW paths may be given relative to research/wz2025/. Only multi dev keys are read.

Historical: needs the site texts (`data/golden_docs.json`,
`data/multi_docs.json`), which are not shipped; the raw model answers in
`raw/`, which are not shipped. Kept as the record of how the published numbers
were produced.
"""
import json
import re
import sys
from collections import Counter, defaultdict
from pathlib import Path

HERE = Path(__file__).resolve().parent
LAB_DIR = HERE.parents[2]
sys.path.insert(0, str(LAB_DIR / "harness"))
import lab  # noqa: E402 - imported after the sys.path setup above
from enrichment.wz_classifier import judge  # noqa: E402 - imported after the sys.path setup above
from shared.wz_taxonomy import get_node, path as tpath  # noqa: E402 - imported after the sys.path setup above

LV = {"niedrig": 0, "mittel": 1, "hoch": 2}


def norm(text: str) -> str:
    """Lower-case, letters and digits only, single spaces."""
    return " ".join(re.findall(r"[a-zäöüß0-9]+", (text or "").lower()))


def section(code: str) -> str:
    for c in tpath(code):
        node = get_node(c)
        if node is not None and node.level == 1:
            return c
    return ""


def load_raw(name: str) -> dict:
    p = Path(name)
    if not p.is_absolute():
        p = LAB_DIR / name
    out = {}
    for line in p.read_text("utf-8").splitlines():
        row = json.loads(line)
        out[row["key"]] = judge.parse_json_object(row["raw"] or "") or {}
    return out


def entries(data: dict):
    """(code, conf, zitat) of usable secondaries, as the parser keeps them."""
    primary = str(data.get("primary_code", ""))
    seen = {primary}
    for e in data.get("secondary_codes") or []:
        if not isinstance(e, dict):
            continue
        code = str(e.get("code", ""))
        if not code or code in seen or code == judge.NO_CODE:
            continue
        seen.add(code)
        yield code, e.get("confidence"), e.get("zitat") or ""


def relation(a: str, b: str) -> str:
    if a[:4] == b[:4]:
        return "same group"
    if a[:2] == b[:2]:
        return "same division"
    if section(a) == section(b):
        return "same section"
    return "other section"


def main() -> None:
    items = {i.key: i for i in lab.load_items("multi", "dev") if i.gold}
    for name in sys.argv[1:]:
        raw = load_raw(name)
        stats = defaultdict(Counter)
        for key, item in items.items():
            data = raw.get(key, {})
            primary = str(data.get("primary_code", ""))
            doc = norm(item.text)
            ev = norm(data.get("primary_evidence", ""))
            for rank, (code, conf, zitat) in enumerate(list(entries(data))[:3]):
                ok = code in item.gold
                node = get_node(code)
                cat = norm(" ".join([node.title, node.description or ""])) if node else ""
                z = norm(zitat)
                feats = {
                    "conf": conf,
                    "zitat in doc": z != "" and z in doc,
                    "zitat in catalog text": z != "" and z in cat,
                    "zitat == primary evidence": z != "" and z == ev,
                    "relation": relation(primary, code) if primary and primary != "KEINER" else "-",
                    "slot": rank + 1,
                    "primary right": primary == item.gold[0],
                }
                for f, v in feats.items():
                    stats[(f, v)]["ok" if ok else "fp"] += 1
        print(f"== {name}")
        for (f, v), c in sorted(stats.items(), key=lambda kv: (kv[0][0], str(kv[0][1]))):
            n = c["ok"] + c["fp"]
            print(f"  {f:28} {str(v):14} n {n:3}  ok {c['ok']:3}  prec {c['ok']/n:4.0%}")


if __name__ == "__main__":
    main()
