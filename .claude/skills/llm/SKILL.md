---
name: llm
description: Use when writing or changing an AI call in this project (Gemini, OpenAI, Claude). Covers the one LLM client in shared/llm, its entry list and failover, Stop/Pause through Gate, the privacy-filter policy every call site names, prompt files and error handling.
---

# LLM calls in Lead Campaign Platform

Every AI call goes through one client in `shared/llm/` (details per file:
`shared/llm/README.md`). Never import `google.genai`, `openai` or
`anthropic` outside `shared/llm/`, and never write a retry loop of your own.

## Settings

- `llm.entries` (`shared/app_config.py`, `LlmEntry`): the ordered AI list.
  Each entry is provider (`gemini`, `openai`, `claude`), API key, model and
  label; `id` is a UUID, never the key. Keys live only there (`config.json`,
  edited in Settings ▸ AI) — never in code, logs or error messages.
- `llm.timeout`: seconds per request. `llm.privacy_filter`: the filter switch
  (on by default).
- Models come from the entry or from a task's own setting
  (`discovery.model`, `wz.contacts_model`); the offered models and their
  prices are data in `shared/llm/catalog.py`. Never hardcode a model in logic.
- `gemini.requests_per_minute`: a per-entry cap; `gemini.prompt_file` and the
  override files: the letter text's prompts.

## Making a call

```python
from shared.llm.client import make_llm
from shared.llm.errors import ErrorKind, LLMError, no_answer_now
from shared.llm.gate import Gate
from shared.llm.pii import MARGIN, Policy, restore

llm = make_llm(config.settings, profile_manager.profile_gemini_keys())
result = llm.generate(
    "prompts/contact_suggest_pages.txt",        # a prompt file, never inline text
    {"html": html[:100_000 + MARGIN]},           # page text: filtered
    task="enrichment",                           # COMMON_TASKS or GEMINI_TASKS
    pii=Policy.FULL_HTML,                        # required: what the filter removes
    fixed={"base_url": url},                     # prompt parts, never filtered
    limit=100_000,
    gate=Gate(lambda: not self._running),        # Stop (and Pause) of the run
    on_event=self._on_llm_event,                 # failover / wait / back, for the status line
)
answer = restore(result.text, result.placeholders)   # in memory only
```

- `make_llm(settings, profile_keys)` returns the process-wide `LLMClient`,
  its `FailoverList` rebuilt from `llm.entries` on every call (each entry's
  cooldown state is kept).
- `generate(prompt_path, values, ...)` fills a prompt file;
  `generate_prompt(prompt, values, ...)` sends a prompt the caller assembled
  from a file. Both take `schema=` (dict or pydantic model) or `as_json=True`
  for a JSON answer; the schema is translated per provider.
- A provider may have its own prompt folder (`PROVIDER_DIRS` in
  `shared/llm/prompts.py`), used if it exists; otherwise the common file in
  `prompts/` is used.
- Gemini-only tasks (`discovery`, `embeddings`, `batch_enrichment`) and calls
  with a Gemini option (`web_search`, `model`, `timeout`, `thinking_budget`)
  use only the Gemini entries.

## Failover and waits

The engine (`shared/llm/retry.py`) owns every wait; callers never sleep or
retry around it.

- Entry 1 runs first. A minute limit, daily quota, spend cap, rejected key,
  missing model or outage moves the call to the next entry; the client goes
  back to entry 1 once it is free.
- Failures are classified from each provider's error structure, never from
  message text (`classify_gemini`, `classify_openai`, `classify_anthropic`).
- A refusal is asked once more of another provider, never a third time.
- `Gate` (`shared/llm/gate.py`) is built from the run's flags:
  `Gate(stopped, paused)` or `Gate.from_event(stop_event)`. Stop inside a
  wait raises `LLMError(ErrorKind.STOPPED)` and sends nothing more.

## Privacy filter

`pii=` is a required keyword: every call site names a `Policy`
(`shared/llm/pii.py`):

| Policy | For | Removes |
|---|---|---|
| `FULL` | page text | names, email addresses, phone numbers, IBANs |
| `FULL_HTML` | page HTML | the same; tags, links and form fields stay |
| `MINIMISE` | CEO and imprint analysis | phone numbers and IBANs only |
| `NONE` | no page text | nothing |

- Only the values are filtered, never the prompt template; pass the firm's
  own name in `keep=`.
- `test/test_pii_enrichment.py` holds the table of call sites and their
  policies: a new call site is added there.
- Fail-closed: when the switch is on and the model cannot load, the call
  raises `LLMError(ErrorKind.PRIVACY_GATE)` and nothing is sent.

## Error handling

```python
try:
    result = llm.generate(...)
except LLMError as exc:
    if exc.kind is ErrorKind.STOPPED:
        return                                   # the user pressed Stop
    if no_answer_now(exc):
        ...                                      # every entry out, stalled, or the filter is
                                                 # out: pause the campaign / stop the run
    else:
        ...                                      # this item failed: record exc.db_message
```

- `AllEntriesOut` carries `earliest_reset`: say when the first entry is back.
- Log the company and `exc.db_message`, never the prompt or the page text.
- An answer is untrusted: check it before use (`workers/paragraph_check.py`
  for the letter text, `pii.has_placeholder()` for a placeholder left in it).

## Tests

- No real requests: build `LLMClient(FailoverList(entries, clock=..., jitter=lambda _s: 0.0), timeout=30)`
  with synthetic keys and stand-in adapters, as `test/test_llm_client.py`
  and `test/test_llm_failover.py` do.
