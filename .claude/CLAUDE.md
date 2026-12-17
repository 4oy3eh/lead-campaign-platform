# Lead Campaign Platform — Project Context

Public showcase project: a desktop app for B2B lead campaigns. Overview, quality
gates and architecture: `README.md` and `docs/ARCHITECTURE.md`.

## Stack
- Python 3.11 + PyQt6 (desktop application)
- MVC pattern in layers: `ui → controllers → workers → enrichment | discovery → validators
  → database → shared` (checked by import-linter, see Architecture Rules)
- PostgreSQL — the only database backend
- Gemini API for AI personalization and WZ classification (model per task, set in config)
- i18n via `shared/i18n.py` — all UI text must use translation keys, named through the
  generated `shared/i18n_keys.K` (`tr(K.section.name)`); after editing `translations/*.json`
  run `python scripts/gen_i18n_keys.py`

## Key Commands
```bash
python main.py              # Run app
mise run db-up              # PostgreSQL test server (Docker, 127.0.0.1:55432)
python -m pytest test/ -q   # Tests (PG tests need db-up; they never read config.json)
mise run check              # Quality gate: lint, import contracts, secrets, OSV audit, tests with
                            # coverage, timing tests, diff-cover >= 90 % on changed lines
mise run test-fast          # All tests without coverage (what the pre-push hook runs)
mise run imports            # Import contracts only (import-linter)
mise run fix                # Ruff autofixes
```

## Quality gates
- `mise run check` must pass before every commit and every PR. Tool versions are
  pinned in `mise.toml`; git hooks live in `hk.pkl` (`hk install --mise`).
- Generated files are never edited by hand — change the generator and regenerate.
- Linter rules are never disabled to get green: no new `noqa` without a rule code
  and a reason comment, no rule dropped from `pyproject.toml` to pass.
- The import contracts (`[tool.importlinter]` in `pyproject.toml`) are never loosened:
  no `ignore_imports`, no baseline, no contract removed. A violation is fixed by moving
  the code to the layer it belongs to.
- The ty include list (`[tool.ty.src]`, `mise run types`) only grows; a package joins only when clean.
- Every allowlist entry in `.betterleaks.toml` and every override in
  `osv-scanner.toml` carries its reason. A real secret is rotated, never allowlisted.

## Git Workflow
- Every change = its own branch + **draft** PR into `main`; nothing deploys from `main`.
- One tool or one topic per commit.

## Architecture Rules (NEVER violate)
- Layers, top to bottom: `ui → controllers → workers → enrichment | discovery → validators
  → database → shared`. A package imports only the layers below it; `enrichment` and
  `discovery` never import each other. `database` and `shared` never import
  `config_manager` (path helpers: `shared/paths.py`); no app package imports `main`,
  `eval`, `research`, `scripts` or `test`. `mise run check` enforces all three contracts.
- Workers communicate with UI ONLY via Qt signals — no direct UI access from threads
- QThread workers live in `workers/` — no business logic in UI files
- Database access goes through `database.connection.Database` and its repositories
  (`database/repositories/`, WZ in `database/wz/`)
- UI never calls a repository (`db.<domain>.…`) or runs SQL itself — it goes through a
  controller (enforced by `test/test_ui_db_boundary.py`)
- All user-visible strings go through `shared/i18n.py` — no hardcoded UI text
- Settings are typed (`shared/app_config.py`). Read them where they are used:
  `config.settings.smtp.port`. Never store a value that must stay live.
- Change them in the GUI thread: assign the attribute, then `save_settings(self, config)`.
  Only `config_manager.py` and `shared/backup_manager.py` open `config.json`
  (`test/test_config_file_access.py`).

## Database Rules (MANDATORY — read before touching any DB code)
- DB access goes through `database.connection.Database` and its repositories
  (`database/repositories/`, WZ in `database/wz/`). SQL lives only in `database/`;
  a schema change is an Alembic revision in `migrations/versions/` (hand-written SQL,
  idempotent, never drops); per-profile tables change in the revision AND
  `database/profile_tables.py`. PostgreSQL is the only backend.
- `database/schema/baseline.sql` is a schema dump, applied only to an empty database —
  never edit it by hand. `migrations/archive/` is history only.
- Tests reach PostgreSQL only through the `test/conftest.py` fixtures (`LCP_TEST_PG_*`,
  default: the compose server) — never through `config.json`.
- **NEVER touch `is_excluded`** — this is a LEGACY column written by old data-collection scripts (`junk_domain_chain`, `Duplicate`). It must NEVER be used in new queries, filters, or logic. Do not filter by it, do not reference it, do not add WHERE conditions on it.
- Legacy columns: `is_excluded`, `exclude_reason` — read-only archaeology, never write or filter
- Active junk flag: `junk_website` (boolean) — set by `JunkWebsiteValidator`, use this instead

## Data Safety
- Never commit real customer data: company exports, sent logs, profiles, `config.json`.
- Tests and fixtures use synthetic domains and pseudonymized names.

## Code Style
- Ruff for linting and formatting
- Google-style docstrings in English
- Type annotations on all public functions
- Comments in English only

## File Organization
- One controller per domain (campaign, email, stats)
- One file per UI tab in `ui/tabs/`
- Workers are stateless where possible — receive data, emit results

## Documentation Requirements
- Every folder must have README.md describing its purpose and classes
- All changes logged in CHANGELOG.md at project root
- Format: `## [date] — [brief description]` followed by bullet points

## LLM (AI) calls
- AI keys live in `config.json` under `llm.entries` (provider, key, model, label) — never hardcode
- Every call goes through `shared/llm` (`make_llm`: failover between entries, privacy filter)
- Model names come from config — never hardcode a model in logic
- All prompts live in `prompts/` folder — no inline prompt strings in code
- Timeouts and rate limits are handled by the LLM client — no retry loops of your own

## After Every Code Change
After editing any .py file:
1. Run `ruff check <file>` and fix all issues before continuing
2. If public classes or function signatures changed — update README.md in that folder
3. Add entry to CHANGELOG.md at project root in format:
   `## YYYY-MM-DD — [filename]: what changed and why`
