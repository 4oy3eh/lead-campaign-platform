"""Count the judge prompts with OpenAI's o200k_base (GPT-5.x and GPT-6, tiktoken).

    python research/wz2025/tokens/count_openai.py

Exact for the prompt text. The chat envelope adds a few tokens per message
and a strict json_schema response format is billed as input too, so both
are reported separately.
"""
import json
import statistics
from pathlib import Path

import tiktoken

HERE = Path(__file__).resolve().parent


def main() -> None:
    """Print per-document o200k counts against Gemini's measured counts."""
    enc = tiktoken.get_encoding("o200k_base")
    rows = [json.loads(line) for line in
            (HERE / "prompts_ret31_snip10.jsonl").read_text("utf-8").splitlines()]
    out = []
    for row in rows:
        prompt = len(enc.encode(row["prompt"]))
        schema = len(enc.encode(json.dumps(row["schema"], ensure_ascii=False)))
        out.append({"key": row["key"], "chars": len(row["prompt"]), "o200k_prompt": prompt,
                    "o200k_schema": schema, "gemini": row["gemini_prompt_tokens"]})
    (HERE / "counts_openai.jsonl").write_text(
        "\n".join(json.dumps(r) for r in out) + "\n", encoding="utf-8")
    paired = [r for r in out if r["gemini"]]
    ratio = [r["o200k_prompt"] / r["gemini"] for r in paired]
    print(f"documents {len(out)}, with a Gemini count {len(paired)}")
    print(f"chars/doc          {statistics.mean(r['chars'] for r in out):8.0f}")
    print(f"gemini tokens/doc  {statistics.mean(r['gemini'] for r in paired):8.0f}")
    print(f"o200k prompt/doc   {statistics.mean(r['o200k_prompt'] for r in out):8.0f}")
    print(f"o200k schema/doc   {statistics.mean(r['o200k_schema'] for r in out):8.0f}")
    print(f"o200k/gemini ratio mean {statistics.mean(ratio):.3f}  median "
          f"{statistics.median(ratio):.3f}  p10 {sorted(ratio)[len(ratio)//10]:.3f}"
          f"  p90 {sorted(ratio)[len(ratio)*9//10]:.3f}")
    total_o = sum(r["o200k_prompt"] for r in paired)
    total_g = sum(r["gemini"] for r in paired)
    print(f"token-weighted ratio {total_o / total_g:.3f}")


if __name__ == "__main__":
    main()
