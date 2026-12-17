# tokens/ — token counts and cost per model provider

Whether another provider would make the full classification run cheaper
(2026-10-17). `REPORT.md` holds the result.

| file | what |
|---|---|
| `build_prompts.py` | Rebuilds the exact judge prompts of `ret31_snip10` into `prompts_ret31_snip10.jsonl` |
| `count_openai.py` | Counts them with OpenAI's o200k tokenizer (`tiktoken`) |
| `count_anthropic.py` | Counts them with Anthropic's free token-counting endpoint |
| `counts_openai.jsonl`, `counts_anthropic.jsonl` | The counts per site: key, characters, tokens per tokenizer, Gemini's measured prompt tokens |

`prompts_ret31_snip10.jsonl` is not shipped: the prompts contain the site
texts. `build_prompts.py` rebuilds it from local copies of the texts. The
extra packages are pinned in `../requirements.txt`.

**Not shipped:** `prompts_ret31_snip10.jsonl` (12 MB; it embeds the site texts: privacy, and regenerable). See [`../README.md`, "Historical only"](../README.md#historical-only-needs-data-or-keys-that-are-not-shipped).
