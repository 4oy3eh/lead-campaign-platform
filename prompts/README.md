# prompts/ — Gemini Prompt Templates

Every prompt the app sends to Gemini lives here as a `.txt` file — no inline
prompt strings in code. Files are loaded at runtime through
`shared.paths.get_resource_path()`, so they resolve both in development and
inside a frozen PyInstaller build (`_internal/prompts/`).

Editing a file changes the prompt on the next run; no rebuild needed in
development. The Enrichment tab's per-task **Edit Prompt** button opens some of
them in the OS default editor.

## Files

| File | Used by | Purpose |
|------|---------|---------|
| `ki_personalization.txt` | `workers/gemini_service.py` | **The KI-Text prompt.** Generates the personalization paragraph that `{ki_url_text}` renders into letters and emails. Configured via `gemini.prompt_file` |
| `ki_intro_override.txt` | `workers/gemini_service.py` | High-priority block appended **only** when the opening phrase is not the default. Configured via `gemini.intro_override_file` |
| `ki_language_override.txt` | `workers/gemini_service.py` | High-priority block appended when a `{ki_url_text:LANG}` token asks for a non-German paragraph. Configured via `gemini.language_override_file` |
| `homepage_analyzer.txt` | `workers/unified_enrichment_worker.py`, `workers/batch_enrichment_worker.py` | Unified homepage enrichment |
| `impressum_analyzer.txt`, `impressum_contact_analyzer.txt` | `workers/unified_enrichment_worker.py` | Imprint parsing |
| `ceo_extraction.txt`, `ceo_validation.txt`, `ceo_from_page.txt`, `ceo_page_finder.txt` | `enrichment/ceo_finder.py`, `enrichment/ceo_gemini_client.py`, `workers/enrichment_worker.py` | CEO-name pipeline |
| `wz_classify.txt` | `enrichment/wz_classifier/judge.py` | The WZ 2025 judge: picks one code from the retrieved candidates with a verbatim quote as evidence (no free-text reasoning since 2026-10-11), plus one secondary code per further business area the site explicitly offers, up to three (V4, 2026-10-12). Its sha256 is part of a run's key, so any edit starts a new run. Placeholders `{candidate_count}`, `{language}`, `{candidates}`, `{document}` |
| `wz_classify_short.txt` | `enrichment/wz_classifier/batch.py` (`JUDGE_PROFILES["short"]`) | The switchable "short" WZ judge prompt for gemini-2.5-flash-lite (WZ lab, round lr1, role Q): one sentence on who runs the site first, five Merksätze, eight invented examples, instructions after the document. Its answer schema (`judge.response_schema(..., "short")`) adds `wer` and a quote per secondary code; secondaries the model marks `niedrig` are dropped. Same placeholders as `wz_classify.txt` |
| `wz_contacts.txt` | `enrichment/wz_classifier/contacts.py` | The contacts stage, a call of its own per distinct Impressum: CEO (Geschäftsführer first), gender, e-mail and address. `{impressum}` is the placeholder |
| `contact_analyze_form.txt`, `contact_suggest_pages.txt` | `enrichment/contact_form_analyzer.py` | Contact-form analysis |
| `industry_classification.txt` | `workers/enrichment_worker.py` | Industry taxonomy classification |
| `website_finder.txt` | `workers/enrichment_worker.py` | Website discovery |
| `discovery_search.txt`, `discovery_refine.txt` | `discovery/llm_client.py` | Discovery tab |

## Placeholders

Prompt files carry `{TOKEN}` slots that the loading code substitutes. They are
**not** template-engine tags — `workers/template_engine.py` never sees these
files.

| Token | File | Substituted with |
|-------|------|------------------|
| `{KI_INTRO}` | `ki_personalization.txt`, `ki_language_override.txt` | The configured opening phrase (`shared/ki_intro.py`), by `GeminiService._apply_intro()` at load time |
| `{INTRO_PHRASE}` | `ki_intro_override.txt` | The same phrase, by `GeminiService._intro_override()` per call |
| `{LANGUAGE}` | `ki_language_override.txt` | The language from a `{ki_url_text:LANG}` template token |
| `{industry_categories}` | `industry_classification.txt`, `homepage_analyzer.txt` | The taxonomy guide built by `shared/industry_taxonomy.py` |

## How the KI-Text prompt is assembled

`GeminiService._build_prompt()` concatenates, in this order:

1. `ki_personalization.txt` with `{KI_INTRO}` substituted
2. the URL list and a `{page_N}` slot per website; the LLM client fills
   the slots with the fetched text after the privacy filter removed names,
   email addresses and phone numbers (`shared/llm/pii.py`). The prompt's
   rule „KATEGORIE 1b - PLATZHALTER“ tells the model never to copy a
   placeholder such as `[PERSON_1]`.
3. `ki_intro_override.txt` — only when the phrase is **not** the default
4. `ki_language_override.txt` — only when a non-German language was requested

Later blocks outrank earlier ones, which is the whole point of the ordering:
the language block comes last so that when both overrides are active the
opening phrase is translated rather than pasted in German.

### Editing the opening phrase

`ki_personalization.txt` uses `{KI_INTRO}` at its four **rule** sites (the
mandatory structure, the list of natural openings, the JSON schema example and
the self-check step). The four worked example paragraphs deliberately keep the
default German wording: rewriting their opening mechanically would produce
ungrammatical German, because the lead-in governs the word order of the clause
that follows it. `ki_intro_override.txt` tells the model to take only style and
detail depth from those examples, not their word order.

With the default phrase configured, no override block is appended and the
assembled prompt is identical to the one that shipped before the phrase became
configurable — `test/test_ki_intro.py` guards this.
