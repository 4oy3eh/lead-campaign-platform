# test/fixtures/pii_de/

Synthetic German website texts for the privacy filter (`shared/llm/pii.py`).
Every firm, person, address, email address, phone number and IBAN is invented;
every domain ends in `.example` (RFC 2606), so none can be a real one. The
obfuscated forms (`(at)`, `[at]`, `{at}`, ` at `, `(ät)` with a plain or bracketed
dot) are all present.

| File | Class / Function | Purpose |
|------|-----------------|---------|
| `docs.py` | `Doc`, `Span`, `DOCS`, `generated_docs()`, `all_docs()` | Texts with their personal data marked: `[[P:..]]` a person, `[[E:..]]` an email address, `[[T:..]]` a phone number, `[[I:..]]` an IBAN (all must be removed), `[[K:..]]` text that must stay (firm, street, city, product; the firm's own name even when it is a person's name). `Doc.firm` is the firm's own name as the database holds it, passed as `keep`. `DOCS` holds 29 hand-written texts (Impressum, team, contact, about); `generated_docs()` builds 80 more from ten templates (Impressum, sole trader, team, prose, contact with `Herr`/`Frau`, capitals, Austria/Switzerland, description, practice, bank details), the same on every run. `Doc.parse()` returns the plain text and the spans |
| `html_pages.py` | `TEAM`, `IMPRESSUM`, `CONTACT`, `MARKUP_NAMES`, `HTML_DOCS`, `FIRM`, `STRUCTURE`, `big_page()`, `text_page()` | Three HTML pages in the same markup: a team page (JSON-LD script, image `alt`, `mailto:`/`tel:` links, an umlaut address, a name split by two inline tags), an Impressum (a name written with character references, IBAN, written-out address) and a contact page (a form with a hidden recipient address, field names, a written-out address and one unbroken token of 20,000 characters). `MARKUP_NAMES` (not in `HTML_DOCS`) has its visible names also in JSON-LD, a `data-` attribute, an entity-encoded `title`, a hidden form value and link slugs (`thomas-berger`, `juergen-weiss`, `jurgen_weiss`). `STRUCTURE` lists the markup the analysers need: it must reach the AI unchanged. `big_page()` builds a 100,000-character page in page-builder markup (about 45 % visible text), `text_page()` one that is nearly all text (the worst case) |

`test/test_pii_metrics.py` measures recall and hits on it; `test/test_llm_pii_gate.py`
uses the hand-written texts; `test/test_pii_enrichment.py` the HTML pages.
