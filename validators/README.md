# validators/ — Company Validators

Pure-Python checks on one company row: no PyQt6, no database, no side effects.
Each validator takes a company dict and returns a `ValidationResult`; the caller
(`enrichment/run_validators.py`, `workers/enrichment_worker.py`, the WZ pipeline)
decides what to write back.

Layer: `validators` sits below `enrichment` / `discovery` and above `database`
and `shared` (the import-linter layers contract in `pyproject.toml`); the
modules here import only the standard library and each other.

## Files

| File | Class | Purpose |
|------|-------|---------|
| `base_validator.py` | `ValidationResult`, `BaseValidator` | The result dataclass (`valid`, `exclude`, `reason`, `metadata`) and the abstract `validate(company)` every validator implements |
| `website_presence_validator.py` | `WebsitePresenceValidator` | Fails a company without a website; runs first in the chain |
| `junk_website_validator.py` | `JunkWebsiteValidator` | Rejects directory, aggregator, social and big-chain websites (exact domains, chain domains, base domains under any TLD, listing-URL patterns). Its `exclude=True` is what sets the active `junk_website` flag |
| `country_validator.py` | `CountryValidator` | Detects the country from the website TLD, an explicit phone prefix, then foreign-country keywords; tags or rejects non-German companies, passes companies without a signal |
| `germany_validator.py` | `GermanyValidator` | Tags a company as `DE` when its PLZ is in `data/de_plz_cities.json` (city cross-checked); never excludes, skips companies that already have a country |
| `german_address_validator.py` | `GermanAddressValidator` | Older country detector (TLD, PLZ, phone, German street patterns, keywords). No importer; kept until it is either wired in or deleted |

## Order

`enrichment/run_validators.py` runs `WebsitePresenceValidator`,
`JunkWebsiteValidator`, `CountryValidator`, `GermanyValidator` in that order.
