"""Count the judge prompts with Claude's token counter (free endpoint).

    pip install anthropic
    set ANTHROPIC_API_KEY=sk-ant-...        (PowerShell: $env:ANTHROPIC_API_KEY="...")
    set ANTHROPIC_WORKSPACE_ID=wrkspc_...   (only for a user-scoped sk-ant-usr- key)
    python research/wz2025/tokens/count_anthropic.py [--model claude-haiku-5-5]

Counting is free; it needs a key from console.anthropic.com. Reads
prompts_ret31_snip10.jsonl (build_prompts.py), writes counts_anthropic.jsonl
and prints the ratio against Gemini's measured prompt tokens. Resumes: keys
already in the output file are skipped.

Historical: needs an Anthropic API key (the free token-counting endpoint). Kept
as the record of how the published numbers were produced.
"""
import argparse
import json
import os
import statistics
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Lock

import anthropic

HERE = Path(__file__).resolve().parent
SCHEMA_SAMPLE = 50


def count(client: anthropic.Anthropic, model: str, text: str) -> int:
    """Input tokens of one user message holding *text*.

    Args:
        client: An Anthropic client.
        model: The model whose tokenizer counts.
        text: The message text.

    Returns:
        The input token count the API reports.
    """
    return client.messages.count_tokens(
        model=model, messages=[{"role": "user", "content": text}]).input_tokens


def main() -> None:
    """Count every prompt (and a sample of schemas) and print the ratios."""
    parser = argparse.ArgumentParser()
    parser.add_argument("--model", default="claude-haiku-5-5")
    parser.add_argument("--workers", type=int, default=4)
    args = parser.parse_args()
    # A user-scoped key (sk-ant-usr-...) must name the workspace per request.
    workspace = os.environ.get("ANTHROPIC_WORKSPACE_ID")
    headers = {"anthropic-workspace-id": workspace} if workspace else None
    client = anthropic.Anthropic(max_retries=8, default_headers=headers)
    rows = [json.loads(line) for line in
            (HERE / "prompts_ret31_snip10.jsonl").read_text("utf-8").splitlines()]
    out = HERE / "counts_anthropic.jsonl"
    done = ({json.loads(line)["key"] for line in out.read_text("utf-8").splitlines()
             if line.strip()} if out.exists() else set())
    lock = Lock()
    baseline = count(client, args.model, "x")  # the message envelope

    def one(index_row: tuple[int, dict]) -> None:
        index, row = index_row
        prompt = count(client, args.model, row["prompt"]) - baseline
        schema = None
        if index < SCHEMA_SAMPLE:
            text = json.dumps(row["schema"], ensure_ascii=False)
            schema = count(client, args.model, text) - baseline
        with lock, out.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps({"key": row["key"], "model": args.model,
                                     "claude_prompt": prompt, "claude_schema": schema,
                                     "gemini": row["gemini_prompt_tokens"]}) + "\n")

    todo = [(i, r) for i, r in enumerate(rows) if r["key"] not in done]
    with ThreadPoolExecutor(max_workers=args.workers) as pool:
        list(pool.map(one, todo))
    counted = [json.loads(line) for line in out.read_text("utf-8").splitlines() if line.strip()]
    ratio = sorted(r["claude_prompt"] / r["gemini"] for r in counted if r["gemini"])
    schemas = [r["claude_schema"] for r in counted if r["claude_schema"] is not None]
    print(f"{args.model}: {len(counted)} documents")
    print(f"claude prompt/doc  {statistics.mean(r['claude_prompt'] for r in counted):8.0f}")
    print(f"gemini prompt/doc  {statistics.mean(r['gemini'] for r in counted):8.0f}")
    if schemas:
        print(f"claude schema/doc  {statistics.mean(schemas):8.0f}  (sample {len(schemas)})")
    print(f"claude/gemini ratio mean {statistics.mean(ratio):.3f}  median "
          f"{statistics.median(ratio):.3f}  p10 {ratio[len(ratio) // 10]:.3f}"
          f"  p90 {ratio[len(ratio) * 9 // 10]:.3f}")


if __name__ == "__main__":
    main()
