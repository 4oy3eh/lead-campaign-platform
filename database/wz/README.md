# database/wz/ — WZ 2025 storage

Every query on the WZ 2025 tables (`wz_runs`, `wz_site_results`,
`wz_site_codes`, `wz_site_current`, `wz_retrieval_cache`, `wz_batch_jobs`,
`wz_batch_requests`, `wz_service`), the named company scopes and the columnar
code store. The classifier itself lives in `enrichment/wz_classifier/`; this
package is the part of it that talks SQL.

**WZ is a plugin of the core schema.** The core `database.connection.Database`
has no WZ attribute: WZ code builds `WzStore(db)` on the `Database` it holds.
Nothing in `database/` imports `enrichment`, `workers`, `ui` or `controllers`
(`test/test_wz_store.py` checks the imports). The one core → WZ edge is
`filter_engine.WZCodeRule`, which reads `code_store`.

## Files

| File | Class / names | Purpose |
|------|---------------|---------|
| `store.py` | `WzStore(db)` | The one class callers build. It is put together from the mixins below; it holds no connection and works through `db.connection` / `db.write_lock` like every repository |
| `base.py` | `WzStoreBase`, `WZBusyError` | `WZ_DDL` (the statements of the Alembic baseline revision, pinned by `test_wz_storage`), `_WZ_ADDED_COLUMNS`, the rank check, outcome / status tuples, attempt caps, the pointer lock key, `WZ_LOCK_TIMEOUT` / `WZ_IDLE_TIMEOUT`; the helpers `_wz_transaction` (lock-bounded write, `55P03` → `WZBusyError`, rollback on `BaseException`), `_wz_read`, `_wz_chunks`, `_wz_scope_sql`, `_wz_selection_sql`; `wz_tables_exist` |
| `queues.py` | `WzQueueReads` | Selection and scope counts (`count_wz_selection`, `count_wz_scope`), what to crawl or classify next (`next_wz_uncrawled`, `get_wz_dead_websites`, `get_wz_selection_queue`, `get_wz_docs_to_classify`, `get_wz_queue_websites`), the contacts queues read from a selection, verdict reuse (`get_wz_reusable_results`), the retrieval cache (`get_wz_retrieval`, `store_wz_retrieval`), `wz_clock` |
| `runs.py` | `WzRunsResults` | Verdicts (`store_wz_results`, `get_wz_results`), runs and their usage (`get_or_create_wz_run`, `add_wz_run_usage`, `finish_wz_run`, `list_wz_runs`, `append_wz_run_notes`, `get_wz_measured_cost`), current pointers (`set_wz_run_published`, `delete_wz_run`, `recompute_wz_current`, `wz_recompute_sql`), reports (`compare_wz_runs`, `get_wz_scope_website_parts`, `get_wz_site_overview`) |
| `codes.py` | `WzCodeReads` | The current codes: `iter_wz_assignments`, `load_wz_code_store` (into a `code_store.WZCodeStore`), `get_wz_fingerprint` (also reads the core store watermark), `get_wz_codes_for_companies`, `get_wz_codes_for_website` |
| `contacts.py` | `WzContacts` | Impressum contacts per verdict: `get_wz_contacts_queue(_websites)`, `store_wz_contacts`, `store_wz_contacts_batch_results`, `get_wz_run_contacts`, `mark_wz_contacts_applied` |
| `batch_jobs.py` | `WzBatchJobs` | Gemini Batch API jobs: `create_wz_batch_job`, `update_wz_batch_job`, `get_wz_batch_jobs`, `get_wz_batch_requests`, `get_wz_open_batch_websites`, `count_wz_server_releases`, `store_wz_batch_results`, `resolve_wz_batch_job`. A job records `key_fp`, the fingerprint of the Gemini key it is created with (revision 0002; `update_wz_batch_job(..., {"key_fp": ...})` before the create) |
| `service.py` | `WzServiceLocks` | Session-level run locks (`try_lock_wz_run`, `unlock_wz_run`, `wz_run_lock_holder`) and the `wz_service` row (`request_wz_service`, `set_wz_service_desired`, `get_wz_service`, `report_wz_service`, `try_lock_wz_service`) |
| `scope.py` | `SCOPES`, `scope_sql`, `scope_parts`, `VERBAENDE_SOURCES` | The named company scopes: fixed SQL predicates picked by name, never built from input (moved from `enrichment/wz_classifier/` so the database layer never imports enrichment) |
| `code_store.py` | `WZCodeStore`, `WZCodeStoreBuilder`, `WZAligned`, `WZNodeIndex`, `load_or_build_wz_store`, ... | Columnar numpy snapshot of every company's current codes, cached on disk; serves the WZ tab's counts and the campaign filter's `wz_codes` rule |

## Rules

- A mixin method that calls a helper of a sibling mixin annotates
  `self: WzStore`: it runs on the composed store only, and ty checks the call
  there (`store_wz_batch_results`, `store_wz_contacts_batch_results`, the
  two contacts queues).
- Method bodies were extracted verbatim from one large database class
  (they reach the connection through `self._db.connection`, the write lock
  through `self._db.write_lock` and the watermark through
  `self._db.filter_data`), so long methods and broad `except` blocks are known debt (see
  `../README.md`).
- Every write that can move a `wz_site_current` pointer takes the pointer
  advisory lock (`_WZ_POINTER_LOCK`) inside `_wz_transaction(pointer_lock=True)`.
- A lock wait past `WZ_LOCK_TIMEOUT` raises `WZBusyError` (retry; nothing was
  written). `enrichment.wz_classifier.batch.retry_busy` retries it.
- `iter_wz_assignments` and `load_wz_code_store` stream through a named
  server-side cursor: run them on a dedicated connection.
- A schema change is an Alembic revision (`../../migrations/versions/`) plus
  `WZ_DDL` / `_WZ_ADDED_COLUMNS` here; `test_wz_storage` pins them together.
