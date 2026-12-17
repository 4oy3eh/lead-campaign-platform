# workers/ — Background Tasks and Services

All long-running and I/O-bound operations run here, off the main UI thread.

## Threading Model

Workers that need to run continuously inherit from `QThread` and communicate with the UI through Qt signals only — never accessing widgets directly.

```
┌─────────────┐     signals      ┌──────────────┐
│  UI Thread   │◄───────────────│  QThread      │
│  (main_window)│               │  (worker)     │
│              │────────────────►│              │
│              │  start/stop     │  run()       │
└─────────────┘                 └──────────────┘
```

### QThread Workers

**Worker lifecycle rule:** a worker must NOT define a signal named `finished`
— that shadows the built-in `QThread.finished` and makes safe disposal
impossible. Name the completion signal something else (`finished_stats`,
`export_finished`, …) and wire `workers.worker_base.wait_and_release(worker,
on_released=…)` so the owner drops its reference only after the thread has
truly stopped. Workers that write to the DB from their own thread open a
dedicated connection via `WorkerBase.open_dedicated_db(shared_db)` (a shared
connection is not safe across threads). When the server refuses,
`open_dedicated_db` ignores `connect()`'s False and returns a manager without a
connection (`conn` is None), so the worker fails on its first query; it hands
back the shared connection only for a manager without settings (test
stand-ins). `WorkerBase.open_own_db(shared_db)` checks the connect: it returns
a connected `Database` of its own or raises `OwnConnectionError` (the server's
reason as message, else `settings.own_db_no_settings` / `settings.own_db_refused`), and the caller stops before any query.
It is used by `read_service`, the dashboard stats job, the CSV export and
`EnrichmentWorker`; the other workers use `open_dedicated_db`.
The write-path workers marked ✅ below follow the lifecycle rule (see
CHANGELOG 2026-06-13).

**Send-once rule:** delivery and bookkeeping are separate failure domains.
Once SMTP has accepted a message it cannot be un-sent, so the DB write that
records it must never run inside a retry loop around the send, and must never
raise into a caller that would react by sending again. Every send path records
its result through `WorkerBase.record_delivery(db, write, journal_entry)`,
which retries once (reconnecting first when the connection died) and, failing
that, appends the record to `logs/unrecorded_sends.jsonl` rather than losing
it. See CHANGELOG 2026-08-13.

**Config rule:** a worker gets the app's `ConfigManager` from whoever creates it
and neither builds its own nor opens `config.json`. Before every mail the followup
workers read the follow-up brake from `config.settings`, and the scheduled one Test
Mode as well: neither may be stored. A campaign and a manual followup keep the Test
Mode they started with. No thread reads SMTP or sender data from `config.settings`:
another profile may be applied meanwhile. The three mail workers read their profile
through `ProfileManager.load_profile_for_sending()`: one that cannot be read stops the
run before the first mail, because the mails would lack the signature.

| Worker | Purpose | Key Signals |
|--------|---------|-------------|
| `worker_base.py` | `WorkerBase(QThread)`: cooperative stop, interruptible `_sleep`, `open_dedicated_db()`, `open_own_db()` (raises `OwnConnectionError`, never falls back), `record_delivery()` (persist an already-delivered message: retry → reconnect → journal). `wait_and_release()`: safe disposal on built-in `QThread.finished` | — (base + helper) |
| `wz_code_loader.py` | `WZCodeLoader`: reads the WZ 2025 codes snapshot (`database/wz/code_store.py`, read through `WzStore(db)`) on a `QThread` with its own DB connection: fingerprint → disk cache or streaming SQL → aligned to the filter engine's company rows → counts per tree node (`build_result` → `WZCodeLoadResult`). An outdated cache is emitted first (`stale=True`) while the fresh read runs. One load at a time; a `start()` during a load runs right after it. `cancel()` (the app is closing) cancels the query on the dedicated connection (`conn.cancel()`) and makes the job skip every later step (polled between fetched chunks too); no `loaded`/`failed` follows and no load starts after it; `wait(None)` then waits until the thread has ended (`MainWindow.closeEvent`). `done` reaches `thread.quit` through a direct connection, so the thread can end while the GUI thread blocks in `wait()`. PostgreSQL only | `loaded(object)`, `failed(str)` |
| `sent_history_refresher.py` | `SentHistoryRefresher(engine, current_db)`: re-reads the engine's sent history on the `AsyncRunner` pool with an own connection (`read_sent_history()`, `open_own_db`) and applies it on the GUI thread. Only the newest `request()` counts; a result for a reloaded snapshot is read again; `when_fresh(kind, action)` holds a Load back until the history is applied (one per kind, the last click wins); a failed read keeps it held and emits `failed` (the owner reloads the engine, then `release()`); `idle` when nothing is pending any more (busy bar off) | `applied`, `failed`, `idle` |
| `filter_engine_loader.py` | `FilterEngineLoader`: builds the campaign `FilterEngine` snapshot on a `QThread` with its own DB connection (`FilterEngine.build_context`) and installs it on the GUI thread (`install`); `start()` replaces a running load: every load has a generation, and a replaced one that still ends neither installs nor reports; `is_loading()` tells whether the newest load has not reported yet (the WZ campaign-data reload waits for it); a newest load whose thread ends without a report counts as failed (`load_error`), so `is_loading()` never stays stuck; each load thread quits itself, and `wait(msecs=30_000)` (None: no limit) blocks until every load thread has ended (the main window waits on close) | `finished`, `load_error` |
| `email_worker.py` ✅ (takes `lead_mode`) | Send emails via SMTP with PDF attachments (+ optional parallel contact-form daemons). Sending runs in three phases with different failure rules: `compose_email()` builds an `OutgoingEmail` (never retried — nothing was sent) and refuses a signature that cannot be read or whose profile was renamed (`SignatureUnreadable`: no firm can be mailed, so the run stops without failed rows, `stopped_because`) and, via `_verify_body_is_sendable()`, a body that is empty or still carries `TemplateLoader`'s `[New template - add content here]` seed — the email body has no other gate, since `letter_diagnostics` only opens a report when `pdf_count > 0`, `_send_with_retries()` delivers it and retries only what `is_transient_send_error()` accepts (a 5xx, also for a refused recipient or sender, is attempted once; a 4xx, greylisting at RCPT included, is retried; a rejected login, an exhausted quota, an untrusted certificate, STARTTLS or AUTH no longer offered (`smtp_sender.security_not_offered()`, also a follow-up stop) and a last attempt that is not about this firm (`fails_for_every_firm()`: connect, TLS, EHLO, login, a 4xx at MAIL FROM, SES or its proxy not reached; never once the server had accepted the sender, `smtp_sender.sender_was_accepted()`) pause the campaign, since every company would fail identically, and `_deliver()` mails the same firm again after Resume, without a failed row: nothing went out; `DeliveryUnknownError` is never retried, and after three of them in a row (`UnknownOutcomes`) the campaign pauses with a message; Stop ends the retries and leaves the firm without a failed row; a 4xx at MAIL, RCPT or DATA or an unrecognised error that outlasts the three attempts is about that one mail: `LEFT_SENDABLE`, no failed row, a log line, and the run goes on; such a firm stays reserved by its campaign, `finished_stats` counts it as `left` and the end of the run names Reschedule; three in a row (`NotTakenInARow`) pause the campaign: the server is throttling; the Silent BCC copy goes with the first attempt of a firm only), then `_record_sent()` records it outside the retry loop via `record_delivery` (a delivered mail whose `OutgoingEmail` is unexpectedly missing is still recorded, from the company row and the campaign settings, without a Message-ID, and the error is logged: `_outgoing_stand_in()`). The letter text runs on the process-wide LLM client (`llm`, from the orchestrator; see `shared/llm/README.md`). `_ki_text()` generates it: when no AI entry can answer (`AllEntriesOut`, or `STALLED` after ten minutes of only limits or outages) the campaign pauses with a text that names the time the first entry is back, writes no failed row, and generates the same firm again after Resume, like `_deliver()`; Stop in an AI wait ends the run without a row; the third AI failure in a row (`AIFailuresInARow`; a website failure does not count) pauses the campaign with its reason and keeps that firm for Resume, counting no day for it; after an outage (timeout, server error) the campaign pauses again and keeps it. Any other failure of the firm's text, a website failure included, goes through the three-days rule (`_ki_text_failed()`): `_count_ki_text_day()` records today (Europe/Berlin, `today` clock injectable) via `db.sending.record_ki_text_failure`; before the third distinct day (`KI_TEXT_DAYS`) the firm is left like `LEFT_SENDABLE` — no failed row, no `email_failed`, it stays reserved for Reschedule, `finished_stats` counts it as `ai_left`, and the status line and the end of the run say so —; days older than 30 (`KI_TEXT_WINDOW_DAYS` in `database/repositories/sending.py`) do not count; on the third day it is filed `KI-Text an 3 verschiedenen Tagen fehlgeschlagen: {reason}` (a refusal names the provider), the status line says „⏭️ {company} übersprungen: …“ (`campaign.ki_text_skipped_three_days`). Test Mode records nothing (every failure is a first day). A failed day write leaves the firm instead of filing it; the status line then names no day („Kein KI-Text für {company} ({reason}). Die Firma bleibt sendbar und wird an einem anderen Tag erneut versucht.“, `campaign.ki_text_left_no_day`) and the log has the error. A sent mail, and filing the firm failed once its failed row is written (`_save_failed()` returns whether it was), forget its days (`_forget_ki_text_days()`, not in Test Mode): a firm the user releases later starts again from day 1. After Resume from an AI pause `_refresh_the_ai()` takes the saved AI settings (`make_llm`) and asks entries with a rejected key or a missing model once more (`FailoverList.reprobe()`). The forms analyser gets the run's Stop (`forms_analyzer.gate`). `_on_llm_event()` puts failovers and waits into the status line (German texts in `campaign.ai_*`). The frozen `lead_mode` decides personalisation for the whole run: in `email_only` the campaign-level AI gate turns `ai_enabled` off before the loop, so there is no crawl, no Gemini call and — importantly — no company skipped for a failed crawl; `send_forms` is forced off for the same reason a website is not required, and in Test Mode, where a form would still reach the firm: no `ContactFormEngine` is built then. The send loop reduces `companies.email` to its first address (`shared.email_leads.first_address`) before the dead-domain check, so the check, the mail and every record name one address, also for a row that stored a list. Main thread + each form daemon open their own dedicated DB connection (daemon also builds its own `ContactFormEngine` via `_build_form_engine`), closed per daemon. A daemon whose firm has no ready form analyses it inline (`_analyze_inline`); when the privacy filter is out (`PRIVACY_GATE`) the campaign pauses like the letter text (one status text per pause) and the same firm is analysed again after Resume; on Stop, or when the run ends during that pause, nothing is recorded; once the run has ended the filter error skips the form `analyze_error`, like any other failure. `run()` joins in-flight form daemons (bounded, `_join_form_threads`) before `finished_stats` so their signal emits don't hit a disposed worker; form emits also go through `_safe_emit` | `email_sent`, `email_failed`, `finished_stats` (+ built-in `QThread.finished`) Every email_1 carries the invisible `Ref:` reply marker (`reply_scanner.hidden_ref_html`) so an answer can be traced back to its row even when the client sends no In-Reply-To. |
| `followup_worker.py` ✅ | Send threaded follow-up emails (email_2). First runs `reply_scanner` over the selected emails (a failed check emits `check_failed` and sends nothing), then re-reads each row's status right before its email (`company_skipped` when it was answered meanwhile). Test Mode without a test address refuses instead of mailing the real recipient. Both follow-up workers mail the first address of the recorded recipient only (`shared.email_leads.first_address`) and record the follow-up when they mailed that address; a value without one is not sent, like an empty one. The booking link is the profile's own, read once at the start, even when it is empty. Switching follow-up sending off stops the run between two mails (`stopped_by_brake`); the rest stays at `sent_1`. Reconstructs the original email_1 as a quote and re-attaches the same PDF letters the original carried (0/1/2, from the stored `pdf_count`) via `followup_email_builder`. A followup that may have arrived (`DeliveryUnknownError`) counts as failed, but its row moves to `sent_2` with a note, so it is not sent again; the scheduled worker does the same. After three of them in a row both stop the run (`stopped_because`): the mail server or Amazon SES is not answering, and the rest stays at `sent_1`. Dedicated DB connection | `company_done`, `finished_stats` (+ built-in `QThread.finished`) |
| `followup_scheduled_worker.py` ✅ | Execute one scheduled followup end-to-end (IMAP reply check via `reply_scanner` → send email_2). A reply check that cannot complete raises → `error` → the followup is marked failed with nothing sent. Each row is re-read before its email; `ran_to_completion()` tells MainWindow whether a run was stopped (filed failed, reschedulable; a Stop that ends the wait for the SES sending rate leaves its firm open too), `stopped_by_brake` whether switching follow-up sending off did it. Subject/terminlink come from the parent campaign's frozen settings or the firm's profile, never the global config. Builds the same message as `followup_worker` — email_2 body + regenerated email_1 quote + 2 PDFs — via `followup_email_builder`. Dedicated DB connection covers the inline IMAP + send. Self-contained per profile: DB tables routed by `profile_id` (UUID), SMTP/templates/signature loaded from the resolved profile name (legacy rows storing the UUID in `profile_name` are resolved via `ProfileManager.get_profile_name_by_id`). Supports `pause()`/`resume()`/`stop()` and emits `finished_stats` exactly once on every exit path so MainWindow can show it as a live card in the Active tab (CampaignRegistry) like email_1 | `log`, `phase_changed`, `progress`, `finished_stats`, `error` (+ built-in `QThread.finished`) |
| `email_lead_import_worker.py` | **A list of e-mail addresses becomes real leads.** `EmailLeadImportWorker(EmailLeadImportConfig, db)` + `build_config()`. The user supplies addresses and one source; everything else is derived: address → registrable domain → HTTP liveness probe → the normal enrichment scrape → a complete `companies` row. A candidate that fails **any** stage is dropped, not stored — nothing is written before the company name is known, so there is no cleanup pass and an aborted run leaves no residue. It is a **subclass of `UnifiedEnrichmentWorker`** on purpose: the scrape it needs (homepage → impressum + contact form, 1–2 Gemini calls, redirect dedup, parallel analysis) is the one that already runs over every other lead, and reusing it is what makes an imported address indistinguishable from a company the app has worked with from the start. Only three methods differ — `_run_pipeline_inner` (the batch comes from the user's list and passes `shared/email_leads.py` first, not from a DB query), `_apply_outcome` (INSERT a new company via `insert_email_lead`, then the contact form and the redirect target, instead of UPDATE-ing an existing one) and `_decide_name` (see below). The user's own address wins over the one in the impressum — it is the address the user bought — and the difference is logged. Dedicated DB connection from the base class | inherited: `progress`, `log_line`, `stats_updated`, `finished_stats` (+ `imported`/`ids`/`source`/`read`/`counts`/`report`/`existing` keys — `existing` is `{company_id: current source}` of the companies the list names that the DB already had; the worker only reports them, the tab asks the user) |
| `followup_email_builder.py` | Pure helpers shared by both followup senders: regenerate the original email_1 (`build_quote_html` / `build_quote_plain`), re-render the PDF letters honoring the stored `pdf_count` (`generate_followup_pdfs` → list of 0/1/2 paths), read the templates and the signature, waiting for a file in use (`read_profile_files`), expose `pdf_context()` (the `pdf_count`/`has_pdf_*` template variables), and decide whether to reproduce email_1 at all (`should_reproduce_email1` — by whether the email_1 template uses `{ki_url_text}`, not by `ki_text` presence). The stored paragraph is read through `stored_paragraph()`: one the content check refuses counts as never stored. `make_loader()` gives each mail the templates of the run's own profile and refuses (`TemplatesUnreadable`) when that profile was renamed, deleted or cannot be read. `deliver()` hands one follow-up over, tries again after 30 s and 60 s, without the Silent BCC copy (`wait_unless_stopped()` ends a wait on Stop or the follow-up brake and holds it while paused; the workers pass their `_is_stopped`) and raises `NotDelivered` only when the last of three attempts is not about this firm (`fails_for_every_firm()`); a follow-up the server would not take for a reason of its own stays at sent_1 and the run goes on; `STOP_THE_RUN` lists the failures, this one included, after which no firm can be mailed (an untrusted certificate and `NotDelivered` among them): the run stops with `stopped_because`, worded by `why_the_run_stopped()`, and the firms stay open. `send_counted()` sends one follow-up and says what came of it (sent, failed, stopped by Stop before anything went out, run stopped, outage: three unknown outcomes or three `NotTakenNow` in a row), for both senders alike. `sending_allowed()` reads the follow-up brake. Single source of truth so the manual and scheduled paths cannot drift | — (not a QThread) |
| `contact_form_preparer.py` | Analyse company websites for contact forms | `item_done`, `stats_update`, `finished` |
| `contact_form_sender.py` ✅ | Submit contact forms via HTTP POST. A form is submitted once more only when it was not clicked or the site refused it. After Stop nothing is submitted, not even a form already filled in, and the firm gets no record. A database or analysis error with one firm is logged and the run goes on; a firm whose analysis failed is not submitted. It hands its Stop and Pause to the analyser (`analyzer.gate`); when no AI entry can answer (`AllEntriesOut`, `STALLED`) the run stops with `campaign.forms_stopped_no_ai` and marks neither that firm nor the rest; Stop in an AI wait ends it the same way, without the text. "Form submission complete" is said only when the AI did not end the run, so it never overwrites that text. `ContactFormEngine.submit_form()` refuses a stored contact page that is not on the firm's own site (its `website` or `final_url`, `shared.org_key.same_site`) before a browser is opened: `OFF_SITE`, a `failed` row unless a new analysis finds the firm's own form. Dedicated DB connection (self.db + engine) | `form_sent`, `form_failed`, `form_skipped`, `done` (+ built-in `QThread.finished`) |
| `osm_import_worker.py` ✅ | Import companies from OpenStreetMap (Overpass). Dedicated DB connection; `run()` guarantees `finished_stats` on every exit path | `progress`, `log_line`, `stats_updated`, `finished_stats` (+ built-in `QThread.finished`) |
| `discovery_worker.py` ✅ | One AI market-research run: refine → grounded search → domain filter → HTTP liveness → one top-up round → save as `source='discovery:<slug>'`. Pure logic lives in `discovery/`; enrichment is chained afterwards by `DiscoveryController`, not here. Runs on the Gemini entries of the LLM client (`DiscoveryConfig.llm`) with the run's Stop in every AI wait; when no Gemini entry can answer, or Stop is pressed during a wait, the run ends with `discovery_stop_text()`. Dedicated DB connection; exactly one terminal signal on every exit path (`needs_refinement` when the query was bounced back, otherwise `finished_stats`) | `log_line`, `phase_changed`, `progress`, `needs_refinement`, `finished_stats` (+ built-in `QThread.finished`) |
| `campaign_exporter.py` ✅ | `CampaignExportWorker(fetch_companies, campaign_id, filepath)`: CSV export of scheduled-campaign companies (read-only). `fetch_companies` is a `Callable[[int], list[dict]]` (the tab passes `ScheduledCampaignController.companies_detail_reader()`, which reads on a connection of its own; a failure arrives as `error`), so the worker imports no controller | `export_finished`, `error` (+ built-in `QThread.finished`) |
| ~~`imap_worker.py`~~ | Removed; replaced by `reply_check_worker.py` | — |
| `mailbox_probe_worker.py` | The **Test SMTP** / **Test IMAP** probes on the Company tab and **Test SES** on Settings ▸ Delivery (`probe_smtp`, `probe_imap`, `ProbeResult`), run through `async_runner.AsyncRunner` via `ui/widgets/async_probe.start_probe`. `probe_smtp` goes through `shared.mail_sender.verify`, so the `backend` key in the config it is handed decides whether an SMTP transaction or the SES control plane is interrogated; its `probe_recipient` argument exists because in the SES sandbox the *recipient* must be a verified identity too, so without it a test-mode setup reports a sandbox failure it would never actually hit. The Company tab's SMTP button pins `backend` to SMTP on purpose: under SES those credentials stop being used for sending but stay the mailbox the replies are read from, which makes that button their only live check. Both run off the GUI thread, because each can take as long as the server does - `verify_sender` has a 30 s timeout, `probe_mailbox` logs in and then selects every folder. A probe **never raises**: `AsyncRunner` logs an exception and emits nothing, so a raising probe would leave the user with a button that does nothing at all. A rejected sender is its own result, because the relay answers MAIL FROM with 250 and only refuses at RCPT TO. A certificate the system does not trust is named as such (`settings.untrusted_certificate`, also when wrapped in a `ReplyCheckError`) | — |
| `reply_check.py` | **The reply cycle, once**: load pending → scan → record → advance the watermark (`ReplyCheck`, `CheckReport`). Every caller runs this one cycle, so no two of them can differ. A pass is scoped to a MAILBOX, never to one profile: `ScanState` remembers how far a folder was read per mailbox, so a narrower pass that advanced the mark would hide a co-tenant profile's reply for good. The watermark is advanced only when the pass can be trusted with it — not stopped, no failed write, and no row appearing underneath it (one cheap re-read catches a campaign sending while the scan reads); otherwise the window is simply read again next time. `on_error="raise"` is the pre-send contract (a check that could not run must stop the send), `"collect"` the watch's (one unreachable mailbox must not silence the rest). No Qt | — |
| `reply_check_worker.py` | The one QThread around it (`ReplyCheckWorker`, `groups_for_all_profiles`, `groups_for_profile`), replacing `imap_worker.py` and `reply_watch_worker.py`, so the button and the periodic watch resolve the mailbox the same way. Used by `MainWindow.reply_watch_timer` (all profiles) and the Followup tab's "Check replies" (that profile's mailbox, co-tenants included; the badge still reports only that profile's count). The watch reads the mailboxes every 15 minutes by default (`mail.watch_enabled` / `mail.watch_interval_minutes`) rather than only before a followup, so a reply is found while it is still on the server, and it skips a tick while the previous pass, a followup or the Followup tab's own mailbox check is running; an e-mail campaign does not block it. It covers every profile, not only the active one. Profiles are grouped by the mailbox they read (many profiles typically share a few logins), so a pass is one connection per group, one `UNION ALL` query for the group's pending rows (`get_pending_emails_all_profiles`), and nothing at all for a group with none. `MailboxGroup` carries a profile twice on purpose: `profiles` are display names, for logs; `db_keys` are the **UUIDs** the per-profile tables are named after (`emails_sent_02f1d86b_…`), and every query and status write uses those. Own DB connection | `log`, `reply_found`, `check_done`, `error`, `progress` |
| ~~`reply_watch_worker.py`~~ | Removed; replaced by `reply_check_worker.py` (cycle in `reply_check.py`, mailbox grouping in `shared/reply_mailbox.py`) | — |
| `reply_scanner.py` | IMAP over TLS checks the server's certificate (`_open_imap`, `ssl.create_default_context()`). `MAIL_ID_HEADER` (`X-LCP-Mail-ID`), `ScanResult.bounced` — plain-Python reply detection shared by `reply_check`, `followup_worker` and `followup_scheduled_worker`. It knows nothing about configuration: it opens the `shared.reply_mailbox.MailboxAccount` it is given — it owns BOTH ends of the protocol. Outgoing: `hidden_ref_html(*message_ids)` appends an invisible `Ref: <token>` marker (token = the Message-ID's local part, already stored in `smtp_message_id`) to every email_1/email_2 HTML body. Incoming: `ReplyScanner.scan(pending)` opens every folder read-only (Gmail: `\All` + spam + trash), fetches header fields with `BODY.PEEK` in batches, then reads the BODY of everything it could not decide from headers and matches that marker — the only signal that survives a missing In-Reply-To, a subject a ticket system rewrote and an answer from a colleague's address. `ReplyMatcher` order: our own messages (by **Message-ID** first, so a monitoring copy whose From a forwarder rewrote is still ours, then by From) → bounces (`multipart/report`, MAILER-DAEMON, `X-Failed-Recipients`, null Return-Path — never an answer, the row keeps its status) → auto-replies → In-Reply-To/References → reply-prefixed subject from the recipient address → a NEW mail (no `Re:`, no threading) from exactly the recipient address, addressed to us and dated on or after our send, unless it is list mail (`is_list_mail`: `List-Id` / `List-Unsubscribe`) → body token. Every match closes **all** pending rows of that firm, address or company mail domain (`siblings()`; freemail domains never link, a domain shared by more than `_DOMAIN_SIBLING_LIMIT` = 5 firms is a chain and links nobody, and a hard bounce passes `by_domain=False` because one dead mailbox says nothing about a colleague's): a firm mailed three times must not get two followups after answering once — across profiles too, when one pass covers several, since a followup from another of the sender's brands to someone who just replied is the impression the check exists to avoid. A record's identity is `(profile_name, id)`, never `id` alone (`ReplyMatcher.record_key`): `emails_sent_<profile>` tables each have their own `SERIAL`, so id 5 exists in dozens of them and de-duplicating by id would merge two unrelated firms. The lookups stay unscoped, because a message in a shared mailbox says nothing about which profile it answers. Search window starts at `first_sent_at` (email_1's day, not the followup's). Each folder is first asked one cheap question — `STATUS (MESSAGES UIDNEXT UIDVALIDITY)`, no SELECT and three numbers — and is skipped entirely when it is empty or when `UIDNEXT` has not moved past the watermark (a message MOVED into a folder gets a new UID there, so moves bump it too); those folders are reported in `ScanResult.unchanged_folders` and count as scanned, because the question was asked and answered. On a live mailbox that takes a repeat pass from 923 ms reading one folder to 541 ms reading none — login plus four small commands — which is what makes a 15-minute watch affordable. A server without `STATUS` falls back to reading as before. `ScanState` keeps a per-folder UID watermark in `cache/imap_scan_state.json` so a repeat scan only reads new mail (dropped on UIDVALIDITY change, a wider window, or an unfinished pass). The mark is **persisted only by a pass that matched nothing**: recording a match is the caller's job, so a mark written over an unrecorded match would put that UID below the watermark for good and hide the reply — a matched pass costs one re-read of that window next run, and heals itself once the record leaves the pending set. It writes no scan state itself: a completed folder's mark goes out in `ScanResult.folder_marks` and `reply_check` applies it once the matches are recorded. Saving a mark over a reply nobody wrote down puts that UID below the watermark for good. Raises `ReplyCheckError` when the check cannot complete — followup senders then send nothing; `ScanResult.incomplete_reason()` reports a folder that could not be read instead of implying silence. Which mailbox it opens: the firm's own `imap_user`/`imap_host`/`imap_password` when set, else the app-wide reply mailbox, else — the normal case — the SMTP login's own mailbox, because the firm addresses are aliases forwarded into it. A login that differs from the From address is therefore accepted, and so is an empty mailbox: it is emptied by whoever reads it, and empty means nobody has written yet. A reply removed from the server before the next scan cannot be found at all, which is why the watch reads the mailboxes on a timer. `reply_mailbox_problem(cfg)` is the single up-front decision before a followup, and asks one thing only: are there credentials to open a mailbox with (followup tab buttons, MainWindow when a scheduled followup becomes due, Company tab hint, Profile Manager column). `probe_mailbox()` backs the Company tab's "Test IMAP" button | — (no Qt) |
| `enrichment_worker.py` | The AI Enricher's single tasks (`EnrichmentWorker(EnrichmentConfig, db)`; `run()` works on a connection of its own from `WorkerBase.open_own_db(db)` and closes it at the end; without one the run does not start, logs `enrichment.not_started_no_own_db` and touches neither the DB nor the AI): validators, CEO validation / extraction / the two fixes, CEO finder, contact forms, e-mail finder, website finder (by default from the model's knowledge over the common entry list; with `EnrichmentConfig.web_search`, ticked per run in the UI and never saved, Google search grounding over the Gemini entries, and the used-up search quota ends the run with `enrichment.website_finder_search_quota_day`; in both modes `website_from_answer()` accepts only an answer that is one URL and refuses Google's grounding redirect links and the directories of `discovery/denylist.json`, but accepts a firm's own subdomain on the website builders of that list, `WEBSITE_BUILDERS`: jimdofree.com, wixsite.com, wordpress.com, blogspot.com; discovery still refuses them), industry, OSM-id backfill. Every AI call goes through `EnrichmentConfig.llm` (the process-wide `LLMClient`) with the run's Stop (`Gate`); waits and failovers go to the log. A firm's own failure (bad request, timeout, unusable answer) counts for that firm; when no AI entry can answer (`AllEntriesOut`, `STALLED`) the run ends with `enrichment.ai_stopped_*`, Stop in an AI wait with `campaign.ai_stopped_in_wait`, and the firms not reached stay as they were. Every run first calls `FailoverList.reprobe()`, so a key or model fixed since a rejection is tried again (the unified enrichment and the night batch's Submit and Collect too) | `progress`, `log_line`, `stats_updated`, `finished_stats` (+ `error` when the AI ended the run) |
| `llm_status.py` | `event_text(event, company)` (the German status line of an LLM client failover, return to entry 1 or wait; a refusal handed to another provider names the firm, and is "" without one), `enrichment_stop_text()` / `discovery_stop_text()` (why an enrichment or discovery run ended without an AI answer; for the enrichment also the privacy filter being unavailable), `needs_gemini_text()` (a task needs a Google Gemini entry), `search_reset_time()` (when the daily Google search quota is reset), `key_list_rows()` (the AI Enricher's read-only status list: the display text of every entry in failover order with its provider; no key), `provider_name()` (Google Gemini, OpenAI, Anthropic Claude) and `entry_status_text()` (what an AI entry is doing: „bereit“, „wartet noch {seconds} s“, „Tageslimit erreicht, wieder ab {time} Uhr“, …). Shared by the e-mail campaign and the enrichers | — |
| `unified_enrichment_worker.py` | Single-pass pipeline: homepage → impressum + contact form (1–2 AI calls/company, parallel analysis). Every call goes through `UnifiedEnrichmentConfig.llm` (the process-wide `LLMClient`, JSON answers, the homepage with the industry schema) under the run's Stop. The page text is a value of the call, never spliced into the prompt: the homepage and the form page `FULL_HTML`, the Impressum analysers (single and combined with the form) `MINIMISE`; the firm's name from the database is `keep`; the URLs are spliced in, unfiltered; each answer gets the originals back (`pii.restore_exact`: only the exact `[E-MAIL_1]` spelling, so a form field named `email_1` or `telefon-1` stays a field name). The AI's Impressum and contact form URLs count only on the firm's own site, its website or the homepage it redirects to (`_homepage_links`, `shared.org_key.same_site`); otherwise the heuristic's link is taken, else none. With the privacy filter on and unavailable the run stops with `enrichment.ai_stopped_privacy_filter`. When no AI entry can answer, the first thread that sees it stops the run: the firms not reached are neither written nor stamped `unified_checked_at`, and the run ends with `enrichment.ai_stopped_*` (`error` in the stats). Used as is by the e-mail import (`build_config`) and by the discovery auto-enrichment | `progress`, `log_message`, `stats_updated`, `finished_stats` (+ built-in `QThread.finished`) |
| `batch_enrichment_worker.py` | Night-batch unified enrichment via the Gemini Batch API (−50 % token cost). `BatchSubmitWorker` scrapes in parallel and queues one batch job; `BatchCollectWorker` downloads results, writes to DB, auto-submits a round-2 job for Gemini-discovered URLs | `progress`, `log_line`, `stats_updated`, `finished_stats` (+ built-in `QThread.finished`) |

#### UnifiedEnrichmentWorker internals

| Class / Method | Purpose |
|----------------|---------|
| `UnifiedEnrichmentConfig` | Dataclass: limit, dry_run, overwrite, filters, Gemini config, `parallel_workers` (companies analysed concurrently; 1 = sequential), `filter_ids` (restrict the run to specific company IDs — used by discovery to enrich exactly the batch it just imported; passed to the DB only when non-empty) |
| `_CompanyOutcome` | Result of the network/Gemini phase for one company; consumed by `_apply_outcome` on the worker thread (which owns the DB connection — pool threads never touch the DB) |
| `_call_impressum_and_form(...)` | Combined Gemini call analysing impressum text + contact form HTML in one request (`prompts/impressum_contact_analyzer.txt`); the call itself is `_ask_combined()`, None when its answer is unusable; then it falls back to the two single-page prompts |
| `_decide_name(...)` | The **only** extension point of the company-name rules — calls `enrichment/company_name.decide_company_name` with this run's context. Subclasses that CREATE companies instead of correcting them (`email_lead_import_worker`) override it to relax the gates that exist to protect a name already in the database: no legal form is required when there is no stored name to lose, and attribution is judged on registrable domains rather than hosts. Every other veto (bot walls, a foreign impressum, the model's branch flag) is untouched |

> Pure pipeline helpers (HTML distillation, result→DB mapping, redirect dedup,
> bounded-window concurrency) were extracted to `enrichment/page_distill.py`,
> `enrichment/result_mapping.py`, `enrichment/redirect_cache.py` and
> `shared/concurrency.py` — single source of truth shared with the batch
> worker. Both workers import from there; neither reaches into the other.

Gemini calls use JSON response mode (`response_mime_type: application/json`,
`temperature: 0`) — no markdown fences, deterministic extraction.

#### Night-batch enrichment (batch_enrichment_worker.py)

Two-phase flow built on the Gemini Batch API (50 % token discount, ≤24 h turnaround):

| Class / Function | Purpose |
|------------------|---------|
| `BatchSubmitWorker` | Evening phase: queries companies, scrapes homepages (+ heuristic impressum/contact pages) in parallel, streams 1–2 requests per company into company-atomic JSONL chunks (`_ChunkWriter`, default 150 req / 4 MB — keeps each job under the Batch API enqueued-tokens quota), saves the session FIRST, then creates one batch job per chunk. A 429 (enqueued-tokens quota) keeps remaining chunks pending — nothing is lost. Refuses to run while a session is still open |
| `BatchCollectWorker` | Morning phase: re-submits pending chunks first, then polls all jobs once. When EVERY job of the round finished: downloads results, writes industry/CEO/email/address/forms to the DB, propagates redirect duplicates, and auto-submits round-2 chunks for companies whose URLs were only discovered by Gemini in round 1; an Impressum or contact form URL counts only on the firm's own site (`_take_ai_links`, `shared.org_key.same_site`) |
| `build_jsonl_line` / `parse_result_line` | Pure JSONL request/result (de)serialisation; `parse_result_line` hands the answer through `without_placeholders` |
| `without_placeholders` | An answer without the values that hold a privacy-filter placeholder (exact `[TELEFON_1]` spelling only): a homepage value or an Impressum field is dropped, a contact form with one anywhere is dropped whole. The batch keeps no placeholder mapping, so it never restores |
| `impressum_to_result` / `form_to_payload` | Pure result-validation helpers — mirror `UnifiedEnrichmentWorker._collect_impressum_fields`; keep in sync |
| `save_session` / `load_open_session` | Session persistence in `<app_data>/data/batch_sessions/session_*.json` — survives app restarts; phases: `round1_submitted` → (`round2_submitted`) → `done`/`failed`. On load, stale pending-chunk paths (app folder moved since submit) are rebased by filename onto the current sessions dir |
| `cleanup_stale_chunks` | Housekeeping at Submit/Collect start: deletes every `requests_*.jsonl` not referenced by the open session's `pending_files` (submitted jobs live with Gemini; terminal sessions need no chunks). Session JSONs are kept |
| `reset_all_sessions` | Hard reset: deletes ALL `session_*.json` and `requests_*.jsonl` files (any phase) → `(files_deleted, mb_freed)`. Backs the DB-Tools "Delete old batch builds" button — the way out for an install stuck on leftover chunks; un-collected results of an open session are discarded |

Batch jobs and uploaded files belong to the key's project. Jobs are created with
the first Gemini entry of the AI list (`UnifiedEnrichmentConfig.llm`); each job in the
session stores `key_fp` (sha256 of the key, 12 hex) and is polled and downloaded with
that entry, wherever it stands in the list by then. A job of a session written
before key fingerprints is looked for with each Gemini entry in list order (a 403/404
means another project) and the entry that has it is stored as its `key_fp`. A job no
entry of the list has counts as running and is named in the log. The Batch API clients have a timeout
(`shared.llm.gemini.batch_client`, 300 s).

Privacy filter: Submit and Collect read `llm.privacy_filter` once at their
start (`_filter_ready`). While it is on, every request is filtered before its line is
written to a JSONL chunk, so no chunk on disk holds the removed values: the homepage
request (`hp-`) under `Policy.FULL_HTML`, the Impressum and form request (`ic-`, and
`ic2-` in round 2) under `Policy.MINIMISE` (names and emails stay), the firm's name as
`keep`; the URLs are spliced in unfiltered. With the switch on and the filter unavailable,
nothing is scraped or submitted and the run stops with
`enrichment.batch_stopped_privacy_filter`; an open session stays as it is. The
placeholder mapping is never stored: an answer value built from a removed one is dropped at
collect (`without_placeholders`). Chunks written before the update (or while the switch was
off) and still pending are submitted as they are.

`batches.create` is sent once, never through `api_call_with_retry`. Before the call
the chunk is parked in `session["create_unknown"]` under its unique display name and
the session is saved, so a create cut off by closing the app is looked up, not sent
again. A job moves it to `jobs`; a 4xx answer (`refused_by_server`) means nothing was
created and the chunk goes back to its place in `pending_files`; a 5xx or a transport
failure leaves it parked. The next Collect (`_resolve_unknown_creates`) looks it up with
`find_batch_job`: found → a job of the session, provably absent → pending again, a
failed or truncated listing → still unknown (its chunk is kept by
`cleanup_stale_chunks`). `api_call_with_retry` (upload, get, download) retries only
5xx and connect errors, read from the error type, and sends nothing more after a Stop
in its wait. Reuses `UnifiedEnrichmentConfig` and the static scraping/distilling
helpers from `UnifiedEnrichmentWorker`.

All workers support `stop()` and a threading flag checked at each loop iteration.
`EmailWorker`, `ContactFormPreparer`, and `ContactFormSender` also support `pause()` / `resume()`.

### Profile Isolation

Every worker accepts a `profile_name: str = None` constructor parameter. This is forwarded
to all DB calls so reads and writes go to the correct per-profile tables
(`emails_sent_<profile>`, `contact_forms_sent_<profile>`).

`MainWindow` always passes `self._get_active_profile()` when constructing workers.

### Types (ty)

`workers` is in the ty include list (`pyproject.toml`). State a worker has only
while it runs is read through a typed accessor that raises `RuntimeError`
outside the run: `EnrichmentWorker._own_db` (its own connection) and `._llm`,
`UnifiedEnrichmentWorker._llm`, `OsmImportWorker._overpass`. The configs type
`llm` as `LLMClient`.

The contact-form sender applies playwright-stealth set up for German pages
(`shared.playwright_setup.german_stealth()`: navigator languages `de-DE`, `de`,
like its context's locale) to its browser context before the page opens, the
same as the form analyser, so both see the same page. Without the package it
logs a warning and goes on without stealth. `test/test_form_stealth.py` guards this.

## Services (non-threaded)

| File | Purpose |
|------|---------|
| `gemini_service.py` | The AI paragraph (KI-Text): fetches the website, assembles the prompt and sends it with `LLMClient.generate_prompt(task="ki_text", pii=Policy.FULL)` under the run's Stop and Pause. The page texts are values (`{page_1}` …), each handed over as a slice of `PAGE_CHARS` + `pii.MARGIN` (5,000 + 200) characters and cut by the LLM client at original offset `PAGE_CHARS` between two words once the filter knows its spans (`limit=`), so an address or name across the cut is whole when it is filtered and dropped whole, and nothing past the cut is sent, so the privacy filter removes names, email addresses and phone numbers from them and never touches the template or the URLs; the firm's name from the database is `keep`. The answer gets the removed values back (`pii.restore`) and passes the content check of `paragraph_check.py`; one that still holds a placeholder or is refused is asked again, `PARAGRAPH_ATTEMPTS` (3) attempts in all. After the third, a placeholder fails `AI_PLACEHOLDER_LEFT` (1007), an unusable answer under the three-days rule, and a refusal raises `TextRefusedError` (1008): `email_worker` then sends the mail without a paragraph, as for a firm without a website. The refusal is an answer of the AI: it ends the row of failures that pauses the campaign at three, like a written text, records no failed day and nothing of the text is stored; the log names the reason, never the text. An `LLMError` from the client propagates unchanged; a website or answer failure carries `user_message` and `db_message` (structured `STATUS (code): detail` for DB persistence). Without an `llm` it builds a private client from `config['llm']` (tools, tests). Assembles the prompt from `prompts/ki_personalization.txt`, substituting the configured opening phrase for `{KI_INTRO}` (`shared/ki_intro.py`). A non-default phrase appends `prompts/ki_intro_override.txt` and a non-German `{ki_url_text:LANG}` appends `prompts/ki_language_override.txt`, in that order, so the language block has the last word and the phrase gets translated. With the default phrase neither block is appended and the prompt is the one that shipped before the phrase became configurable |
| `paragraph_check.py` | What an AI paragraph must not contain before it is stored or sent: `refusal(paragraph, own_urls)` returns a `Refusal` (or None) for a link or a bare domain that is not on the firm's own site, an e-mail address, a phone number or an IBAN (`shared.llm.pii.contact_data_kind`), an HTML tag, a brace, or more than `MAX_WORDS` (150) words. Invisible characters are dropped and full-width letters folded first; for links and domains a dot written another way counts as a dot (`[.]`, `(.)`, `(dot)`, ` dot ` between two labels, `。`, `｡`, `%2E`), while the word „Punkt“ does not. A bare domain needs a known top-level domain written as one, so `Qualität.Wir`, `z.B.` and `Co.KG` pass; `mobile.de` does not. On a host many firms share (`shared.org_key`) only the firm's own subdomain counts as its site. Content only: neither the style nor the truth of a sentence is judged. A paragraph stored with an earlier mail is checked again where it is used: `ContactFormEngine.prepare_template_variables` empties a refused `ki_url_text` of the form campaign, and `followup_email_builder.stored_paragraph()` treats a refused `ki_text` like none; both log the reason only |
| `validation.py` | Style rules, not run by `gemini_service`: post-processing validation of AI-generated text. `PersonalizationValidator(strict_mode=True, intro_phrase=DEFAULT_KI_INTRO)` — the opening check honours the configured phrase; pass `intro_phrase=None` to skip it, which is right for a foreign-language paragraph whose opening the model translated |

## Template System

| File | Purpose |
|------|---------|
| `template_loader.py` | Loads template sets from `templates/` directory, caches them |
| `template_engine.py` | Renders templates: `{variables}`, `{if}...{endif}`, filters. Resolves `{ki_url_text:LANG}` to the `ki_url_text` value (the `:LANG` suffix is a generation-time hint, not a render variable). `render_template(name, …)` renders a named template: a letter (`LETTER_TEMPLATES`) becomes PDF markup, so `escape_pdf_markup()` turns `&`, `<`, `>` and braces of every inserted value into character references and a company name or paragraph prints literally, while the template's own formatting stays; mails and contact forms get the values as they are. The address block escapes its finished lines with the same function, after they were measured |
| `ki_text.py` | Single source of truth for the `{ki_url_text}` token: `uses_ki_token()` (detection), `ki_language()` (parse `{ki_url_text:LANG}` suffix), `is_german()` (default-prompt check). Used by `email_worker` (language → Gemini prompt) and `followup_email_builder` (quote decision) |
| `content_generator.py` | Orchestrates template loading + rendering |
| `modular_generators.py` | One generator class per message type (letter, email, form) |
| `desktop_app_adapter.py` | Adapts the template system to the desktop app's existing API |

## PDF Generation

`pdf_generator.py` creates DIN 5008-compliant German business letters using ReportLab.
Architecture: `PDFConfig` → `PDFLayoutCalculator` → `PDFContentRenderer` → `PDFGenerator`.
The recipient address block is rendered from `address.txt`, which each profile
owns like every other template and which is edited in the Company tab's
**Address Block** editor. `_build_address` → `_load_recipient_template` uses the
file verbatim — every line prints as written, so placeholders are optional: a
line may hold fixed wording (`Marketing Team`) instead of
`{ceo_gender} {ceo_name}`, and only the remaining placeholders fill per-company.
The return address belongs to the PDF blank letterhead, not to this file;
profiles that still carried it as a header are corrected once on startup by
`ProfileManager._migrate_address_templates`. `_build_address_fallback` is the
built-in layout used when the file is empty. Fitting the block is
`address_block.py`'s job; `_clamp_address_lines` is a one-line delegate to it.

### `letter_diagnostics.py` — why a letter may refuse to be sent

Generation runs in stages: resources resolved in `PDFConfig.__post_init__`,
the block built in `PDFGenerator`, lines fitted in `address_block`, pages
merged with the letterhead at the very end. A stage that only logged its
trouble and carried on could let a letter go out with no letterhead, with the
recipient's city dropped, or with a literal `{firma}` on the page.

So every stage records into one `LetterReport`, and
`generate_pdf_letters(..., report=…)` **raises `LetterDefect` instead of
returning a defective letter**. `EmailWorker` lets it through to `_save_failed`,
so the company is marked failed with the reason in `error_message` — visible in
the campaign log and the Dashboard's failed-items table. A finding about the
profile's letterhead (`PROFILE_DEFECTS`: `blank_1_missing`, `blank_1_unreadable`,
`blank_has_own_address`; `LetterDefect.about_the_profile`) stops the run instead:
no letter of the profile can be built, so no firm is filed failed, and the user
is told why (`campaign.stopped_text`; every e-mail campaign, one started with
„Starten“ too, runs as a scheduled campaign). Both followup workers
re-raise it too: a followup exists to re-attach the original letters, and
sending it without them is the silent downgrade this refusal exists to stop.

| Severity | Meaning | Effect |
|---|---|---|
| `ERROR` | The recipient would receive something wrong | Send blocked |
| `WARNING` | Correct but degraded (a name that had to be shortened) | Sent, surfaced in the campaign log |
| `INFO` | Only interesting while diagnosing | — |

Blocking findings: `blank_has_own_address` (the letterhead already prints text
where the recipient block goes, so the letter would show two addressees — a
scanned invoice used as a blank, say, that still carries its own recipient; a
DIN 5008 Absenderzeile above the block and the right-hand
contact column are not collisions), `blank_1_missing` / `blank_1_unreadable`
(no letterhead —
the letter would print on white paper), `page_without_letterhead` (the letter
grew onto a page the profile has no blank for), `body_empty`,
`address_empty`, `address_placeholder_unknown` (address.txt names a field the
data never has, so that line silently vanishes from every letter),
`address_placeholder_unresolved`, `address_lines_dropped` (part of the postal
address would be missing), `address_space_too_small`. Warnings:
`address_line_shortened`, `address_placeholder_empty` (a data gap for this one
company, not a template fault), `blank_2_unreadable`, `font_fallback`.

`PDFConfig.validate(report)` covers the resource fallbacks; `PDFGenerator`
checks the rendered address and the finished document. Pass `strict=False` for
previews, where showing the flawed result is the point.

### `address_block.py` — the recipient block

Its own module because the address has its own rules, worth reading and testing
without a PDF in the loop. `AddressField` carries the geometry; `pdf_generator`
builds one from `PDFConfig.address_field`.

| Function | Purpose |
|---|---|
| `fit_company_name(name, field)` | Lay a long company name over 1–`max_name_lines` (**2**) lines |
| `fit_address_lines(lines, field)` | Fit a whole rendered block: wrap over-wide lines, cap the count |
| `clamp_to_one_line(text, field)` | Last resort — drop whole words until it fits |

Names are laid out over **two lines at most, never three** — a name over three
lines reads as a paragraph rather than an addressee. Lines are measured against
`AddressField.width` (80mm, the DIN 5008 address field less its left inset), not
against a character count. Only the address block is fitted; letter and email
bodies always keep the full name.

**Two widths.** A line is fitted to `AddressField.width` (80mm) first. Only if
that would cost it text does it borrow `overflow_width` (the full text width) —
past ~85mm the
line reaches beyond the envelope window, so this is a deliberate trade: a
complete company name that may clip in a window envelope beats one that is
certainly cut short. A name that fits the DIN field never borrows it, and the
overflow is capped at the text frame, since a line wider than that would be
wrapped by ReportLab itself and silently add a row to the block. Borrowing is
recorded as `address_line_overflow`.

Measured over the 9507-row corpus:

| | share |
|---|---|
| printed in full, inside the DIN field | 74.9% |
| printed in full, using the overflow | 24.9% |
| **printed in full** | **99.8%** |
| truncated | 0.2% |

Overflowing lines run to a median of 122mm, p90 145mm.

**No width makes every name fit two lines.** Even at the text frame — the
physical ceiling, past which ReportLab wraps the line itself — 23 names (0.24%)
of 113+ characters cannot. Coverage by cap: 80mm → 74.9%, 95mm → 88.5%,
110mm → 95.5%, frame → 99.8%. Narrow `PDFConfig.address_overflow_width` to trade
completeness for staying inside the envelope window; 0 disables it. A name that
must be cut anyway is packed at the normal width, so its cut falls on a word
boundary inside the window rather than at the window edge.

`fit_company_name` scores every candidate arrangement rather than taking the
first that fits. The shape is a **wedge**: each line runs longer than the one
above it, "not 50/50" — a long line over a short one leaves a widow and reads
top-heavy. Secondary rules follow German setting practice: no line ends on a
preposition or a suspended compound (`Haltungs-` keeps its hyphen — stripping it
corrupts the name rather than reshaping it), no line opens with a bare legal form
(`e.V.`, `GmbH`), and a real separator (`" - "`, `" / "`) beats a plain space.
All are weighted penalties, not filters, so a name with no ideal break gets the
least-bad arrangement instead of being truncated. The module docstring carries
the priority order for when they conflict — on an 80mm field they regularly do,
and the wedge wins.

**Two independent height limits.** `AddressField.max_lines` is the tighter of:

* `lines_by_reserve` — what the reserved height holds, which protects **where
  the body starts** (below);
* `lines_by_window` — what still falls above 90mm, the bottom of the DIN 5008
  Form B address field, which decides whether the address is **readable through
  the envelope window** at all.

With the shipped margins the window is the tighter one: **6 lines, not 9**. The
reserve alone would have let a 7-line block onto the page looking fine and
invisible in the envelope. Measured over the corpus with real name + CEO +
street + city: 23.9% of companies need 4 lines, 42.8% need 5, 33.2% need 6, and
6 companies (0.06%) cannot fit at all and are blocked rather than posted with
half an address.

**The block occupies a fixed height**, which is what actually holds the body in
place. `PDFConfig.address_block_reserved_height`
(`ADDRESS_BLOCK_DESIGN_LINES × recipient_leading + address_block_gap`) is
reserved for block *and* gap together and the gap absorbs the difference, so the
body starts at the DIN 5008 position however many lines `address.txt` holds —
necessary because the file is user-editable. A fixed *gap* instead shifts the
whole letter down by one leading per extra line and spills the closing onto
page 2: under the continuation letterhead, or onto a **white page** for a profile
with no `pdf_blank_2.pdf`. Lines beyond `PDFConfig.max_address_lines` (what the
reserved height holds, leaving one blank line) are dropped with a warning.

Helper: `pdf_footer_helper.py` handles footer layout.

## CEO validation

CEO validation and extraction are tasks of `EnrichmentWorker`, asked through
`enrichment/ceo_gemini_client.py` (`CeoClient`; see `enrichment/README.md`).
