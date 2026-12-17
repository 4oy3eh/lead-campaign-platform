"""Rebuild the exact judge prompts of ret31_snip10 (golden + multi, all splits).

    python research/wz2025/tokens/build_prompts.py

Writes research/wz2025/tokens/prompts_ret31_snip10.jsonl: key, dataset, the prompt,
the response schema (JSON) and Gemini's measured prompt_tokens / output_tokens
for that document. The other scripts here count tokens on this file.

Historical: needs the site texts (`data/golden_docs.json`,
`data/multi_docs.json`), which are not shipped. Kept as the record of how the
published numbers were produced.
"""
import json
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent / "harness"))
import lab  # noqa: E402 - imported after the sys.path setup above

VARIANT = "ret31_snip10"


def main() -> None:
    """Build every prompt of the variant and save it with Gemini's counts."""
    from enrichment.wz_classifier import judge
    from enrichment.wz_classifier.index import Candidate
    from shared.wz_taxonomy import get_node

    variant = lab.Variant.load(lab.LAB / "variants" / f"{VARIANT}.json") \
        if (lab.LAB / "variants" / f"{VARIANT}.json").exists() \
        else lab.Variant(**json.loads((lab.RESULTS / VARIANT / "variant.json").read_text("utf-8")))
    lab.install_schema(variant)
    template = (lab.LAB / variant.template).read_text(encoding="utf-8")
    out = HERE / f"prompts_{VARIANT}.jsonl"
    rows = 0
    with out.open("w", encoding="utf-8") as handle:
        for dataset in lab.DATASETS:
            candidates = lab.load_candidates(variant.candidates, dataset)
            measured = {}
            for split in ("dev", "test"):
                measured.update(lab.load_results(VARIANT, dataset, split))
            for item in lab.load_items(dataset, "all"):
                cands = [Candidate(c, get_node(c).title, float(s))
                         for c, s in candidates.get(item.key, [])[:variant.top_k] if get_node(c)]
                prompt = judge.build_prompt(item.text, cands, item.language,
                                            template=template, detailed=variant.detailed)
                gemini = measured.get(item.key, {})
                handle.write(json.dumps({
                    "key": item.key, "dataset": dataset, "prompt": prompt,
                    "schema": judge.response_schema(cands),
                    "gemini_prompt_tokens": gemini.get("prompt_tokens"),
                    "gemini_output_tokens": gemini.get("output_tokens"),
                    "codes": gemini.get("codes")}, ensure_ascii=False) + "\n")
                rows += 1
    print(f"{rows} prompts -> {out}")


if __name__ == "__main__":
    main()
