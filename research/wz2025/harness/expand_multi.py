"""Add 120 sites (map data, association members) to the multi-activity set.

Writes blind/site_121.md ... site_240.md (only the document the judge sees)
and appends them to data/multi/key.json. Deterministic (seeded).

Historical: needs the production crawl database (through the app's
`config.json`). Kept as the record of how the published numbers were
produced.
"""
import json
import random
import sys
from pathlib import Path

LAB = Path(__file__).resolve().parents[1]
APP = LAB.parents[1]  # the app root, two levels above research/wz2025
sys.path.insert(0, str(APP))
from enrichment.site_extractor.cache import from_json  # noqa: E402 - imported after the sys.path setup above
from enrichment.wz_classifier import judge  # noqa: E402 - imported after the sys.path setup above
from config_manager import ReadOnlyConfig  # noqa: E402 - imported after the sys.path setup above
from enrichment.wz_classifier.batch import open_database  # noqa: E402 - imported after the sys.path setup above

MULTI = LAB / "data" / "multi"
PLAN = {("osm", True): 40, ("osm", False): 20,
        ("verbaende", True): 30, ("verbaende", False): 30}


def main() -> None:
    db = open_database(ReadOnlyConfig(APP / "config.json"))
    key = json.loads((MULTI / "key.json").read_text("utf-8"))
    if len(key) != 120:
        raise SystemExit("the set was expanded already")
    taken = {r["website"] for r in key}
    taken |= {r["site"] for r in json.loads((LAB / "data" / "golden_docs.json")
                                            .read_text("utf-8"))}
    rows = db.read("""
      SELECT rc.website,
             CASE WHEN bool_or(c.source LIKE 'verbaende%%') THEN 'verbaende'
                  WHEN bool_or(c.source LIKE 'osm%%') THEN 'osm' ELSE 'other' END,
             COALESCE((SELECT max(n) FROM (SELECT count(*) n FROM wz_site_codes k
                       WHERE k.website = rc.website GROUP BY k.run_id) t), 0)
      FROM wz_retrieval_cache rc
      JOIN site_crawl_cache s ON s.website = rc.website AND s.status = 'ok'
      JOIN companies c ON c.website = rc.website
      GROUP BY rc.website ORDER BY rc.website""", ())
    rng = random.Random(20261012)
    picked = []
    for (source, multi), count in PLAN.items():
        pool = [w for w, src, n in rows if w not in taken and src == source
                and (n >= 2) == multi]
        picked += [(w, source) for w in rng.sample(pool, count)]
    rng.shuffle(picked)
    for number, (website, source) in enumerate(picked, 121):
        (compact,) = db.read("SELECT compact_doc FROM site_crawl_cache "
                             "WHERE website = %s", (website,))[0]
        doc = from_json(compact if isinstance(compact, str) else json.dumps(compact))
        text = judge._shorten(judge.normalize_document(doc.assembled_text),
                              judge.DOCUMENT_CHAR_LIMIT)
        (MULTI / "blind" / f"site_{number:03d}.md").write_text(
            f"# Site {number:03d}: {website}\n\n{text}\n", encoding="utf-8")
        key.append({"site": number, "website": website, "source": source,
                    "run10_codes": []})
    (MULTI / "key.json").write_text(json.dumps(key, indent=1), encoding="utf-8")
    print(f"added {len(picked)} sites (121-{120 + len(picked)})")


if __name__ == "__main__":
    main()
