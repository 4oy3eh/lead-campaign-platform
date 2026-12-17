# scripts/ — Developer tools

Scripts run by hand or by the quality gate; the application never imports them.

| File | Purpose |
|------|---------|
| `gen_i18n_keys.py` | Generates `shared/i18n_keys.py` (the `K` translation-key constants) from `translations/en.json`. `--check` exits 1 when the module is stale or `de.json` and `en.json` hold different keys; `test/test_translations.py` runs the same check in `mise run check`. Functions: `render()`, `key_paths()`, `attribute_name()`, `language_mismatch()`. |
