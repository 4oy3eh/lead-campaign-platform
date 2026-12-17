# Mutation testing, December 2026

A one-off mutation run over the code that decides whether a mail goes out,
whether it is recorded, and which firms a campaign may contact. It is not a
gate: mutmut is not in `requirements-dev.txt`,
and nothing in `mise run check` runs it.

## Run

- **Tool:** mutmut 3.10.0 (released 2026-12-02; native Windows support since
  3.9.0, which uses `spawn`), installed by hand into the project's `.venv`
  (`pip install mutmut==3.10.0`).
- **Date:** full run 2026-12-12 01:23 to 05:09 (226 min), after aborted
  attempts from 2026-12-11 23:41 (the two problems below); then re-runs by
  mutant name after the new tests, 2026-12-12.
- **Code:** the code as of 2026-12-11 23:35. The inline form analysis in
  `email_worker.py` was added afterwards and lies outside the functions this
  run selected.
- **Machine:** Windows 11 Pro, 16 logical cores, Python 3.11.18 (mise), the
  compose PostgreSQL 17.12 on 127.0.0.1:55432 for the database tests. Other
  test runs shared the CPU for part of the full run, so it managed about
  0.24 mutants/s instead of the 1/s of an earlier trial run.
- **Configuration:** `[tool.mutmut]` in `pyproject.toml`:
  - source paths: the six files below;
  - `also_copy`: every package and folder the tests import or read;
  - `pytest_add_cli_args`: `-m "not timing"`, plus one deselected test (see
    below);
  - `timeout_constant = 40`. A spawned worker needs about 15 s to import and
    collect, so with the default timeout nearly every mutant reads as a
    timeout.
- **What was mutated:**
  - `controllers/ses_account_guard.py`, `shared/ses_sender.py`,
    `shared/smtp_sender.py` and `database/filter_engine.py`: every mutant;
  - `workers/worker_base.py`: only the mutants of `record_delivery`,
    `_revive_db` and `_journal_unrecorded`;
  - `workers/email_worker.py`: the whole file is mutated (2,453 mutants), but
    only the send and record functions are run, selected by name pattern:
    `fails_for_every_firm`, `is_transient_send_error`, `EmailWorker.run`,
    `_save_failed`, `_smtp_preflight`, `_skip_dead_domain`, `_deliver`,
    `_pause_for_the_account`, `_pause_when_throttled`, `_pause_in_an_outage`,
    `_send_with_retries`, `_hand_over`, `_out_of_attempts`, `_record_sent`,
    `_outgoing_stand_in` (744 mutants). Composition, PDFs, AI text and contact
    forms are outside this run.

### Command

From the repository root, with `mise run db-up` done:

```bash
.venv/Scripts/python -m pip install mutmut==3.10.0
export QT_QPA_PLATFORM=offscreen PYTHONIOENCODING=utf-8 PYTHONUTF8=1
export PYTHONPATH=<folder holding fast_nodeid_match.py> PYTEST_PLUGINS=fast_nodeid_match
mutmut run 'controllers.ses_account_guard.*' 'shared.ses_sender.*' 'shared.smtp_sender.*' \
  'database.filter_engine.*' \
  'workers.worker_base.*record_delivery__mutmut_*' 'workers.worker_base.*_revive_db__mutmut_*' \
  'workers.worker_base.*_journal_unrecorded__mutmut_*' \
  'workers.email_worker.x_fails_for_every_firm__mutmut_*' \
  'workers.email_worker.x_is_transient_send_error__mutmut_*' \
  'workers.email_worker.*EmailWorker*run__mutmut_*' \
  'workers.email_worker.*_save_failed__mutmut_*' 'workers.email_worker.*_smtp_preflight__mutmut_*' \
  'workers.email_worker.*_skip_dead_domain__mutmut_*' 'workers.email_worker.*_deliver__mutmut_*' \
  'workers.email_worker.*_pause_for_the_account__mutmut_*' \
  'workers.email_worker.*_pause_when_throttled__mutmut_*' \
  'workers.email_worker.*_pause_in_an_outage__mutmut_*' \
  'workers.email_worker.*_send_with_retries__mutmut_*' 'workers.email_worker.*_hand_over__mutmut_*' \
  'workers.email_worker.*_out_of_attempts__mutmut_*' 'workers.email_worker.*_record_sent__mutmut_*' \
  'workers.email_worker.*_outgoing_stand_in__mutmut_*'
mutmut results --all true
```

After the new tests, each module's decision survivors were run again by
name (`mutmut run <name> ...`). mutmut then also re-tests the mutants that
the changed test files touch. The "after" numbers are the full run's results,
updated by the result of every re-run.

### Two mutmut-on-Windows problems, and what the run did about them

The real suite is unchanged by both fixes. They apply only to this mutmut run.

1. **A static test fails on the mutated copy.**
   `test/test_translations.py::test_translation_calls_take_key_constants`
   scans the source for `tr("...")` calls with a string literal. In
   `mutants/` the generated mutant functions trip it (22 findings in
   `email_worker.py` and `worker_base.py`), so mutmut's stats run stopped on
   it. It checks source text, not behaviour, and it is deselected through
   `pytest_add_cli_args` for the mutmut run only. It still runs in
   `mise run check`.
2. **pytest 9 on Windows with thousands of node ids.** mutmut passes the
   selected tests as node ids, in shuffled order, and calls `pytest.main()`
   several times in one process. Two consequences:
   - Collection took about an hour for the clean run: for every id, pytest
     compares each collected module with `samefile()`, which costs two
     `lstat` calls at about 0.2 ms each here (pytest #11895).
   - After an earlier `pytest.main()` in the same process, a re-collected
     module escapes `ids=str` and non-ASCII parametrize ids a second time.
     The ids recorded by the stats run were then "not found" (exit code 4)
     for `test_smtp_outcome.py` and `test_ki_text_privacy.py`.

   The run therefore loads a small pytest plugin through `PYTEST_PLUGINS`. It
   lives outside the repository, so `mise run check` and CI never load it.
   Its full source:

```python
"""pytest plugin for the mutmut run only (loaded through PYTEST_PLUGINS)."""

import sys
from pathlib import Path

import _pytest.main


def _same_path(left, right):
    # Under mutants/ every path is the same long path: equality is enough.
    return left == right


_pytest.main.samefile_nofollow = _same_path


def pytest_configure(config):
    # Import the test modules fresh in every pytest session of the process,
    # so their parametrize ids are built (and escaped) once.
    tests_dir = Path(config.rootpath, "test").resolve()
    for name, module in list(sys.modules.items()):
        file = getattr(module, "__file__", None)
        if file and Path(file).resolve().is_relative_to(tests_dir):
            del sys.modules[name]
```

## Results

| Module | Mutants | Before: killed / survived / other | After: killed / survived / other |
|---|---|---|---|
| `controllers/ses_account_guard.py` | 123 | 99 / 24 / 0 | 109 / 14 / 0 |
| `shared/ses_sender.py` | 686 | 437 / 246 / 3 (1 timeout, 2 suspicious) | 533 / 148 / 5 (3 timeouts, 2 suspicious) |
| `shared/smtp_sender.py` | 497 | 354 / 142 / 1 (timeout) | 433 / 63 / 1 (timeout) |
| `database/filter_engine.py` | 1130 | 789 / 314 / 27 (no tests) | 1056 / 74 / 0 |
| `workers/worker_base.py` (3 functions) | 82 | 47 / 35 / 0 | 62 / 20 / 0 |
| `workers/email_worker.py` (send functions) | 744 | 342 / 373 / 29 (23 timeouts, 6 segfaults) | 580 / 148 / 16 (timeouts) |
| **Total** | **3262** | **2068 / 1134 / 60** | **2773 / 467 / 22** |

- A timeout, segfault or "suspicious" result means the tests did not pass
  with that mutant: they hung, crashed or failed in an unexpected way. Such a
  mutant is detected, not a survivor. Most are pause and stop mutants that
  leave the worker waiting for ever (for example `status_changed.emit(None)`,
  or a cause loop in `_causes`).
- The 27 "no tests" mutants were `FilterEngine.excluding_rules`, `known_ids`
  and `set_data_cache`: no test reached them at all. All 27 are killed now.
- 971 mutants were re-run by name after the new tests: 705 killed, 19
  timeouts, 2 suspicious, 245 survived. All 245 are in the accepted groups
  below.
- **Every survivor in decision code is killed.** Decision code means
  thresholds, guards, limits, filter rules, the send-once and record logic,
  bounce and complaint handling, and retry and backoff decisions. The 467
  that remain are log or status text, exception or stored-reason text,
  finished-stats reporting, or equivalent mutants. They are listed one by one
  below.

## Tests added

137 test functions, 205 test cases with the parametrization; all synthetic
(`.example` domains), with no database except where a test already used the
compose server, and no access to `config.json` or `profiles/`. One commit per
module, each before this report:

| Commit | Module | File(s) | Functions |
|---|---|---|---|
| `tests: ses_account_guard survivors ...` | ses_account_guard | `test_ses_account_guard.py` | 10 |
| `tests: worker_base survivors ...` | worker_base | `test_send_once.py` | 4 |
| `tests: smtp_sender survivors ...` | smtp_sender | `test_smtp_outcome.py`, `test_smtp_sender_edges.py` | 16 |
| `tests: ses_sender survivors ...` | ses_sender | `test_ses_sender_edges.py` | 31 |
| `tests: filter_engine survivors ...` | filter_engine | `test_filter_engine_edges.py`, `test_filter_engine_wz.py` | 35 |
| `tests: email_worker survivors ...` | email_worker | `test_email_worker_edges.py` | 41 |

What they pin, by module:

- **ses_account_guard:**
  - the bounce share just under 4 % (4 of 101) does not stop;
  - an empty bounce pass decides nothing;
  - after going on, and in a new stretch of sending, the sends and the
    bounces count from zero;
  - a stop ends with the sending;
  - an accepted review and the quota warning come back in the next stretch;
  - a queue that exactly fits the quota does not warn;
  - a missing `EnforcementStatus` is healthy.
- **worker_base:**
  - `record_delivery` reconnects only between tries;
  - the unrecorded-sends journal is created under a new data folder, keeps
    every entry, and is readable UTF-8 with its time, a null error, and
    non-JSON values written as text.
- **smtp_sender:**
  - after the text, 400 is a refusal and 600 an unknown outcome;
  - the MAIL FROM options reach the server;
  - one unusable Silent BCC entry or envelope header does not drop the next
    address, and Cc counts as an addressee;
  - Resent-Bcc and `>From` mangling never reach the wire;
  - the plain alternative carries the plain text;
  - the HTML head, every markup tag, and tags that span lines render;
  - the session uses the configured port (587 when unset), the 30 s timeout
    and the configured login;
  - the sender probe uses `from_email`, falls back to `smtp_user`, and
    accepts 251.
- **ses_sender:**
  - `read_account_state` is read field by field: no quota means unlimited,
    no switch means sending is off;
  - each translated AWS error carries its reply code (535, 550, 451), and 429
    and 5xx fall back correctly;
  - the envelope sender comes from the message, or from the profile;
  - a response without an id returns an empty id;
  - a message of exactly 40 MB is sent;
  - each set of credentials gets its own client;
  - the real client carries the region, the keys and the timeouts;
  - the rate gate:
    - spaces sends to 0.9 of the account rate, two slots for a mail with a
      copy;
    - also paces rates under 1/s, waits short waits too, and waits nothing
      while the rate is unknown;
    - reads the rate again after 60 s;
  - a looping cause chain ends;
  - only the proxy's own refusal means nothing was sent;
  - the preflight's lookups:
    - the identity is looked up in lower case, and the recipient domain in
      the sandbox;
    - a failed lookup is translated and names the sender;
    - a missing sending switch is refused, and missing production access is
      the sandbox.
- **filter_engine:**
  - the filter widget's dict maps every field, with safe defaults;
  - a change a rule reads changes its cache key;
  - the active rule names;
  - each rule, switched off, excludes nobody;
  - dedup windows:
    - a contact before the window does not count, and a contact exactly at
      the cutoff does;
    - the pair keeps the member no other rule drops;
    - a forms campaign keeps the organisation member with a form;
    - rows without priorities keep the first row;
  - weeks cutoffs;
  - the engine's own state:
    - a new engine, a failed load and a reload;
    - the sent history is read for the loaded profile and applied;
    - the data cache serves the load, also as records;
    - a failing rule excludes nobody;
    - dropped masks count as nothing, and a mask removed from outside is
      noticed;
  - `excluding_rules` and `known_ids`;
  - WZ:
    - forgetting the codes;
    - pre-aligned snapshots used for their own rows only;
    - new codes drop the old result at once;
    - the marginal counts only what WZ alone excludes, and is all
      not-analysed without WZ data.
- **email_worker:**
  - the 4xx/5xx retry verdict;
  - failed rows: the recipient in test mode, the name, the 500-character
    reason, the written flag and the journal entry;
  - dead domains;
  - the preflight probes the test address only in test mode;
  - Stop during an account pause;
  - a per-firm composition failure does not stop the run;
  - the hand-over's stop signal and results;
  - the full record of a delivered mail, its journal entry, and the stand-in
    record;
  - `run()`:
    - finished stats on every way out of the loop;
    - the 120 s default delay with ±15 % jitter, minus the time already
      spent;
    - no wait after the last firm, and only when time is left;
    - a dead domain is skipped and the next firm mailed;
    - Silent BCC sampling in small and large runs;
    - failure reasons are kept;
    - the outage and throttle counters;
    - contact forms only after a delivered mail;
    - the four AI gates.

## A real bug found (now fixed)

Found while killing the `smtp_sender._watch` survivor. The mutation run
itself changed no production code; the fix is `_Compat32WithSmtpUtf8` in
`shared/smtp_sender.py`.

The scenario:

- A firm's address is not ASCII: an umlaut domain that is not in punycode
  (`info@bäckerei-müller.de`), or a non-ASCII local part.
- It is sent over SMTP to a server that advertises SMTPUTF8, as Postfix 3.x
  does by default.

What happened before the fix:

- `smtplib.send_message` builds `msg.policy.clone(utf8=True)`. The campaign
  messages are `MIMEMultipart` with the default compat32 policy, so this
  raised `TypeError: 'utf8' is an invalid keyword argument for Compat32`.
  That is not an SMTP error.
- In `EmailWorker._hand_over` it was treated as unknown, which means
  transient. The firm was tried three times with the retry waits and then
  left sendable: no failed row, so every later campaign tried it again.
- Against a server without SMTPUTF8 the same firm gets a permanent
  `SMTPNotSupportedError`, as the comment in `smtp_sender.py` expects. That
  is unchanged.

With the fix such a firm is delivered in one attempt. The new test
`test_the_mail_options_reach_the_server` sends a plain compat32
`MIMEMultipart`, as the campaign builds it. The fix's own tests in
`test/test_smtp_outcome.py` cover the delivery itself.

## Remaining survivors

Every survivor that is left, by module and reason. The numbers are mutmut's
mutant numbers per function (`mutmut show <module>.<x...>__mutmut_<n>` prints
the diff).

### controllers/ses_account_guard.py (14 left)

- **Equivalent mutant (same behaviour): 8**
  - None for False in a flag only read as a boolean (5): `SesAccountGuard.__init__` 6, 13, 15; `SesAccountGuard._reset` 6, 8
  - Qt parent None: ownership and lifetime only (3): `SesAccountGuard.__init__` 1, 18, 21
- **Log or status-bar text only: 6**
  - log or status-bar text (6): `SesAccountGuard._on_state` 4, 5, 6, 11; `SesAccountGuard._raise_stop` 2; `SesAccountGuard._warn_about_quota` 8

### shared/ses_sender.py (148 left)

- **Equivalent mutant (same behaviour): 40**
  - the message falls back to str(exc), which carries the same AWS message; only the detail text changes (8): `_translate` 22, 24, 25, 26, 27, 28, 29, 30
  - rsplit/split/maxsplit/[+1] on an address with a single @: the same domain (8): `_require_verified_sender` 6, 7, 9, 10; `verify_ses` 100, 101, 103, 104
  - get(key, None) or {} / get(key) or {}: the same dict (6): `_identity_status` 9, 11; `_translate` 7, 9, 37, 39
  - None or no default for False: falsy either way (6): `read_account_state` 35, 37; `verify_ses` 20, 22, 67, 69
  - default for a missing value never compared equal to anything that matters (empty and missing map to the same key / code) (3): `_client_for` 6; `_identity_status` 18; `_translate` 20
  - parseaddr(None) and parseaddr('') both give no address (2): `ses_send` 59, 61
  - header name in another case: case-insensitive (2): `ses_send` 63, 64
  - 1.0 instead of 0.0 against time.monotonic(), which is far above 1 s on a running machine (1): `_SendRateGate.__init__` 6
  - status 1 instead of 0 when AWS sends none: neither is 429 or >= 500 (1): `_translate` 46
  - no From header and no from_email: SES refuses '' and 'XXXX' alike (1): `ses_send` 72
  - a missing from_email is refused as 'no @' whether it reads '' or 'XXXX' (1): `verify_ses` 7
  - the sender only matters for MessageRejected, which GetAccount never returns (1): `read_account_state` 5
- **Exception or stored-reason text only: 63**
  - exception message text (35): `_build_client` 15; `_require_verified_sender` 26, 27, 28, 29, 30, 31, 32, 33, 35; `read_account_state` 8; `ses_send` 18, 19, 20, 21, 47, 48, 49, 50, 51, 52, 53, 54; `verify_ses` 28, 29, 31, 32, 33, 79, 80, 82, 83, 84, 85, 86
  - the detail text of the translated exception; type and reply code are unchanged (14): `_translate` 51, 56, 64, 71, 82, 92, 98, 103, 108, 112, 113, 114, 115, 116
  - text of the NoRecipientsError (13): `ses_send` 4, 6, 7, 8, 9, 10, 11, 12, 13, 14, 15, 16, 17
  - text of the boto3-missing error (1): `_build_client` 16
- **Log or status-bar text only: 45**
  - log or status-bar text (35): `_require_verified_sender` 21; `_wait_for_send_slot` 16; `ses_send` 100, 102, 122, 123, 124, 125; `verify_ses` 47, 112, 122, 123, 124, 125, 126, 127, 128, 129, 130, 131, 132, 133, 134, 135, 136, 137, 138, 139, 140, 141, 142, 143, 144, 145, 146
  - the quota is read only for the closing log line (7): `verify_ses` 114, 115, 116, 118, 119, 120, 121
  - the enforcement status here only decides a warning log line; only SHUTDOWN stops, and that check is killed (3): `verify_ses` 42, 45, 46

### shared/smtp_sender.py (63 left)

- **Equivalent mutant (same behaviour): 21**
  - header name in another case: email header lookups are case-insensitive (8): `flatten_for_wire` 4, 5, 7, 8; `intended_recipients` 6, 7, 9, 10
  - argument equal to the default, or a default no caller relies on (both callers of text_part pass the subtype) (4): `build_body_node` 9; `escape_html` 6; `text_part` 1, 2
  - MIME type in capitals: case-insensitive (RFC 2045) (3): `build_body_node` 4, 11, 26
  - policy None or omitted: the generator falls back to the message's own policy (2): `flatten_for_wire` 16, 19
  - at exactly 100 mails both branches return 100 (1): `bcc_copy_target` 1
  - target > total never holds; for target == total every position gets a copy on both paths (1): `bcc_copy_due` 4
  - quote=True escapes " and ' as entities, which render the same in a mail body (1): `markdown_to_html` 5
  - the following replace('\n', '<br>') turns \n\n into <br><br> anyway (1): `markdown_to_html` 108
- **Exception or stored-reason text only: 25**
  - exception message text (16): `smtp_send` 9, 10, 11, 12; `verify_sender` 19, 20, 21, 22, 23, 24, 25, 26, 36, 38, 39, 40
  - text of the NoRecipientsError, the refusal log line, or the SenderRejectedError (7): `smtp_send` 4, 6, 7, 8, 24, 26; `verify_sender` 18
  - detail of DeliveryUnknownError; its may-have-arrived prefix stays (2): `_hand_over` 17, 18
- **Log or status-bar text only: 17**
  - log or status-bar text (17): `_addresses_in` 10, 11, 15; `_connect_and_login` 19; `_hand_over` 22; `normalize_bcc` 7, 8, 18; `smtp_send` 13, 15, 27, 37, 39, 40, 41, 42; `verify_sender` 41

### database/filter_engine.py (74 left)

- **Equivalent mutant (same behaviour): 44**
  - "" for None in the coverage or its stamp: the stamp check rebuilds the coverage either way (12): `FilterEngine.__init__` 7, 8; `FilterEngine.apply_sent_history` 7, 16, 17; `FilterEngine.install` 8, 9; `FilterEngine.invalidate` 3, 4; `FilterEngine.set_wz_store` 17, 22, 23
  - rank shift 41 for 40, priority x3 for x2, or the dtype left to numpy: the same order of winners (4): `_dedup_masks` 35, 47; `_dedup_priority` 5, 6
  - base_forms reads no parameter, and unknown rule names never occur: the key is constant either way (4): `_rule_params_hash` 7, 8, 9, 95
  - branch for a missing snapshot that the callers already exclude (no coverage without a snapshot) (4): `FilterEngine._union_of` 3, 4; `FilterEngine.count_included` 2; `FilterEngine.get_included` 2
  - np.fromiter without count=: the same array (3): `GeoRule.compute` 18, 40; `_match_uniques` 6
  - a failed or unknown rule ends with no mask either way; excluded_elsewhere is only read by dedup rules, which are inactive on that path (3): `FilterEngine._compute_rule` 3, 25; `FilterEngine.recompute_all` 35
  - dt_to_epoch(datetime.min) is -inf already; float('-INF') is float('-inf') (2): `_cutoff_epoch` 6, 10
  - the sent dicts are not read after the load: the rules read the aligned timestamp arrays (2): `FilterEngine.apply_sent_history` 6; `FilterEngine.read_sent_history` 17
  - the cached wz_codes mask is popped as well, which forces a recompute without the hash (2): `FilterEngine.set_wz_store` 20, 21
  - float coverage instead of uint8: the same == 0 and == 1 counts (2): `FilterEngine._rebuild_coverage` 5, 7
  - the coverage is rebuilt more often: performance only (2): `FilterEngine._ensure_coverage` 3; `FilterEngine._rebuild_coverage` 14
  - mask = ~x for mask |= ~x on the first filter, when mask is still all False (1): `GeoRule.compute` 21
  - _active is only read once a load has replaced it (1): `FilterEngine.__init__` 4
  - a website hash of exactly 1 does not occur (1): `FilterEngine.wz_not_analysed` 9
  - only a replacement of _cache by another dict of the same length would differ; invalidate() also resets the coverage (1): `FilterEngine._stamp` 1
- **Log or status-bar text only: 30**
  - log or status-bar text (21): `FilterEngine._compute_rule` 24; `FilterEngine.apply_sent_history` 18, 19, 20, 21; `FilterEngine.install` 12, 13, 14; `FilterEngine.load` 6; `FilterEngine.recompute_all` 2, 3, 4, 5, 36, 37, 38, 39, 40, 41, 42, 43
  - the skipped-rule count only feeds a debug log line (9): `FilterEngine._compute_rule` 6, 17, 30; `FilterEngine.recompute_all` 9, 14, 15, 22, 27, 28

### workers/worker_base.py (20 left)

- **Equivalent mutant (same behaviour): 6**
  - encoding omitted: the run used Python's UTF-8 mode (PYTHONUTF8=1), so the default is UTF-8 too (2): `WorkerBase._journal_unrecorded` 24, 27
  - the initial last_error is overwritten by every failed write before it is read (1): `WorkerBase.record_delivery` 2
  - "LOGS" for "logs": the same folder on a case-insensitive Windows file system (1): `WorkerBase._journal_unrecorded` 15
  - "UTF-8" for "utf-8": the same codec (1): `WorkerBase._journal_unrecorded` 32
  - ensure_ascii=None for False: falsy either way (1): `WorkerBase._journal_unrecorded` 36
- **Log or status-bar text only: 14**
  - log or status-bar text (12): `WorkerBase._journal_unrecorded` 43; `WorkerBase._revive_db` 3, 4, 5, 6, 7; `WorkerBase.record_delivery` 4, 5, 6, 9, 10, 11
  - quiet only chooses DEBUG or INFO for the connect log line (2): `WorkerBase._revive_db` 1, 2

### workers/email_worker.py (148 left)

- **Equivalent mutant (same behaviour): 8**
  - header name in another case: case-insensitive (3): `EmailWorker._hand_over` 39; `EmailWorker._record_sent` 7, 8
  - every path assigns stats before finished_stats reads it (1): `EmailWorker.run` 17
  - the template check can only switch AI off, so running it with AI already off changes nothing (1): `EmailWorker.run` 112
  - unreachable: the last attempt always returns (1): `EmailWorker._hand_over` 43
  - the write closes over self.db; _revive_db(None) swallows its own failure (1): `EmailWorker._record_sent` 14
  - a delivered mail always had a recipient, so the '' fallback is not reached (1): `EmailWorker._outgoing_stand_in` 33
- **Reporting only (finished_stats figures): 24**
  - the AI counters in the stats of a run that crashed; gemini_stats always holds the three keys (18): `EmailWorker.run` 328, 329, 331, 332, 333, 334, 337, 338, 340, 341, 342, 343, 346, 347, 349, 350, 351, 352
  - the run's duration in minutes in finished_stats (/61, *60) (6): `EmailWorker.run` 79, 81, 287, 289, 323, 325
- **Exception or stored-reason text only: 10**
  - the text of the stored failure reason (10): `EmailWorker._skip_dead_domain` 7, 11, 14, 15, 16, 17, 18; `EmailWorker.run` 210, 211, 212
- **Log or status-bar text only: 106**
  - log or status-bar text (67): `EmailWorker._hand_over` 22, 32, 33, 34, 35, 36, 37; `EmailWorker._outgoing_stand_in` 3, 5, 8, 9; `EmailWorker._pause_for_the_account` 7; `EmailWorker._pause_in_an_outage` 10; `EmailWorker._pause_when_throttled` 7; `EmailWorker._record_sent` 10, 11, 12, 13; `EmailWorker._save_failed` 60; `EmailWorker._send_with_retries` 12; `EmailWorker._skip_dead_domain` 20, 21, 22, 23, 24, 25, 26, 27, 28, 32; `EmailWorker._smtp_preflight` 10; `EmailWorker.run` 57, 58, 59, 60, 61, 62, 63, 65, 66, 67, 108, 109, 110, 111, 115, 121, 122, 123, 124, 125, 126, 127, 145, 189, 204, 268, 273, 305, 306, 307, 308, 309, 356, 357, 358, 359
  - the letter dates are read here only for the start log line (26): `EmailWorker.run` 21, 22, 23, 24, 25, 26, 27, 28, 29, 30, 33, 34, 35, 36, 40, 41, 42, 43, 44, 47, 48, 49, 50, 54, 55, 56
  - firm name or transport only used in a log or status line (13): `EmailWorker._hand_over` 28; `EmailWorker._record_sent` 9; `EmailWorker._send_with_retries` 3, 5, 8, 9; `EmailWorker._smtp_preflight` 1; `EmailWorker.run` 137, 139, 142, 143, 271, 272

