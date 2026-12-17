# ui/ — User Interface

PyQt6 interface layer. All user-facing windows, tabs, and widgets live here.

## Structure

```
ui/
├── main_window.py      # MainWindow: tab container, toolbar, signal hub
├── setup_wizard.py     # First-run wizard (SMTP, PostgreSQL connection, campaign settings)
├── tabs/               # One class per tab (see below)
├── dialogs/            # Modal dialogs (schedule details, reschedule, profile manager)
└── widgets/            # Reusable components (stat cards, language selector)
```

## Dialogs

| Dialog | File | Responsibility |
|--------|------|----------------|
| Profile Manager | `dialogs/profile_manager_dialog.py` | Table overview of all profiles — **# · Active · Profile · Sender · From address · SMTP · SES · Replies · Sent · Queued**. The **SES** column answers "which profiles can actually send?" before a campaign runs: SES accepts a From address only when that address or its domain is a verified identity, and profiles send from many domains. One `ListEmailIdentities` call fills the whole column (`shared/ses_identities.py`), run off the GUI thread through `widgets/async_probe.start_probe` — the dialog paints immediately from the cache, shows `…` while a fetch is in flight, `—` with the reason in the tooltip when there are no credentials or the call failed, and never blocks or raises. The async result repaints **only** that column (`_fill_ses_column`, selection restored by profile name): a `_reload_table()` would be four filesystem reads per profile and would throw the sort and the selection away, so each cell carries its own From address under `_ROLE_FROM_EMAIL`. Under SES the **SMTP** column is hidden, because there those credentials no longer send anything — they are only the reply mailbox, which the Replies column already reports on — so the grid does not grow a column per backend. A banner line above the table carries what no per-row verdict can see: identity count, region, sandbox state and an enforcement hold, plus "{ready} of {total} profiles can send". **Copy missing domains** puts the unverified domains of the rows currently shown on the clipboard, one per line — the input a domain verification script takes. **DKIM details** is the only per-identity call (234 ms) and is offered for a single selected row with an identity to ask about; a domain that is not an identity at all has no DKIM to report, which is what the copy button is for. The name gets the width; SMTP internals collapse into one "configured" tick; **Wartet / Antwort** shows waiting / answered counts from one `GROUP BY` over `sent_log` (`get_reply_counts_by_profile`), so with many profiles it is visible where answers are piling up. Since every firm with SMTP credentials has a reply mailbox, the column shows counts rather than a "has a mailbox" tick; a profile that cannot be checked at all shows ⚠, because that one stops its own followups; sent/queued come from two indexed read-only aggregates (one query each, not one per row). Dropped columns stay searchable via a hidden per-row payload. Live search, numeric sorting, activate, rename, and multi-select delete. Opened from the CompanyTab profile bar; announces mutations via signals that CompanyTab re-emits (`profile_switched`, `profile_list_changed`, `profile_renamed`) |
| Schedule Detail | `dialogs/schedule_detail_dialog.py` | Per-campaign company list and status |
| Schedule Campaign | `dialogs/schedule_campaign_dialog.py` | Confirmation step before a campaign becomes real: asks for the **name** and shows back what is about to be created (mode, date, time window, letter dates, Test/Production banner, and how many of the loaded companies another campaign already reserved — read fresh at open). Holds **no editable date or time field**: everything is configured in the Email Campaign tab, so no value can be set in two places and silently overwritten in one of them. `get_name()` is its only output |
| Reschedule | `dialogs/reschedule_dialog.py` | Move remaining reserved companies to a new date |
| Followup Detail | `dialogs/followup_detail_dialog.py` | Reply/followup details |
| E-mail-only Warning | `dialogs/email_only_warning_dialog.py` | The last look before a plain-mailing campaign is created, on the single launch path both "start now" and "scheduled" take. Says what the mode turns off (KI-Text, contact forms, the website requirement) and counts, over the rows already loaded into **this** run rather than over the database: how many have no website, how many will be addressed as "Sehr geehrte Damen und Herren", how many get a letter without a postal address. It also names the templates that still contain `{ki_url_text}` and warns that while `email_1` is one of them, follow-ups quote neither the original mail nor its PDFs. Counting is the Qt-free `summarise_email_only_run()`, so it is testable on its own. No "do not show again": forgetting is the failure this prevents |
| Retag Sources | `dialogs/retag_sources_dialog.py` | After an e-mail import: which companies the list names that were **already** in the DB move to the import's source. Without it they keep their old source and the campaign filter for the list never finds them. One checkbox per current source with its count; `osm*` and `overture` pre-ticked, every other source the user's call, because `companies.source` holds one value and is replaced. `chosen_groups()` returns the ticked groups |
| Org Group Preview | `dialogs/org_group_preview_dialog.py` | Review companies grouped by a shared name prefix before excluding any. Implements the "first N words match" rule as a confirmation step, never a silent filter — at N=3 that key merges 205 unrelated societies in a 9,507-row association list (see `database/README.md`). Ticked groups return company IDs, which the filter widget hands to `EngineParams.manual_excluded_ids`. Opened via `CampaignFilterWidget.review_groups_requested` |
| WZ 2025 group | `widgets/wz_pipeline_group.py` | `WZPipelineGroup`, `service_error_text(exc)` (known controller / launch errors translated, others as they are; also used by the status bar's resume), `reason_text(reason)` (the service's known `last_error` reasons — budget spent, jobs held, crawl interrupted — translated, others as they are), `state_text(state)` (a `display_state` value translated, others as they are; also used by the status bar), in the AI Enricher tab's Enrichment page (PostgreSQL only). Classifier dropdown (`wz.judge_profile`: standard 3.1-flash-lite + snippets, or the short prompt on 2.5-flash-lite), budget, Start / Stop and the state of the WZ analysis process (read every 10 s while visible). When the last request did not finish (`unfinished_request`), Start first asks: continue it (`resume`, its selection, classifier and budget kept, "$X of $Y spent"; not offered when its budget is spent) or start a new request (its spending starts again at $0, said in the confirmation too). Start confirms selection, judge and budget (and says when the classifier, i.e. the run identity `pipeline.app_run_key()`, differs from the last run's: only websites not classified yet are analysed), then starts the analysis process over the tab's **shared filter** (`EnrichmentTab._shared_filter`) through `WZServiceController`. Closing the window or the app does not stop it |
| Campaign filter, WZ row | `widgets/campaign_filter_widget.py` | `set_locked_wz(codes, match, error="")`: the active profile's WZ 2025 target industries as a read-only row (with `error`, a red translated notice instead, `get_filters()["wz_invalid"]` and the rule excludes every company) ("WZ-Branchen 🔒", codes + match mode, titles in the tooltip) with a "Bearbeiten…" button (`wz_edit_requested`). The codes go into `get_filters()` (`filter_wz_codes`, `wz_match`) but never into `get_state()`; the marginal line says how many companies have no matching code and how many of those are not analysed yet. `MainWindow._apply_wz_assignment()` pushes them into the e-mail filter on every profile switch and save. The contact-forms filter is built with `CampaignFilterWidget(show_wz=False)`: no WZ row and no WZ rule, because its load takes the companies this profile already e-mailed (chosen through the e-mail filter, WZ included) and ignores the widget's filters; `_start_wz_codes_load()` reads the codes at startup, on refresh / enrichment / reconnect and when `should_reload_wz_codes` says so (signal `state_read`) |
| WZ tree model | `widgets/wz_tree_model.py` | `WZTreeModel(QAbstractItemModel)`: the 2,030 catalog nodes as rows, pass-through chains collapsed into one row (`70.2 › 70.20 › 70.20.0`); columns Code/Titel · Firmen · Profile; roles `CodeRole`, `CountRole`, `SitesRole`, `SiblingMaxRole`, `CoverageRole`, `UncoveredRole`, `ChainRole`, `SortRole`. Check state for the selected profile: checked = assigned, checked + grey + not toggleable = covered by an ancestor, partial = something below is assigned. `set_counts` / `set_assignments` emit `dataChanged` only (no reset: expansion and selection survive). A check click emits `toggle_requested(code, on)`; the model never saves |
| WZ tree proxy | `widgets/wz_tree_proxy.py` | `WZTreeProxy(QSortFilterProxyModel)`: recursive filtering (ancestors of matches stay), search via `fold()` (case + umlauts + ae/oe/ue), digit queries match code prefixes of every chain member, a single letter matches a section; modes all / unassigned / profile; bold matches; `first_match()` |
| WZ tree delegates | `widgets/wz_tree_delegates.py` | `WZCountBarDelegate`: bar relative to the largest sibling + number, animated from old to new value (400 ms) with a fading "+n" badge (`start_transition`); `WZProfileDotsDelegate`: status marker (red outline = companies but no profile, green = one, amber = several) + one dot per covering profile in a colour stable per UUID (crc32) |
| WZ matrix model | `widgets/wz_matrix_model.py` | `WZMatrixModel(QAbstractTableModel)`: the WZ tab's Matrix sub-tab. Rows = the nodes of one level (Abschnitte 22 … Unterklassen 983) or `ASSIGNED_ONLY`; columns = code/title, companies (current count mode), one tri-state check column per profile (checked = assigned, grey checked = covered by an ancestor, partial = something below assigned). A click emits `toggle_requested(profile_id, code, on)`; never saves |
| WZ breadcrumb | `widgets/wz_breadcrumb.py` | `WZBreadcrumb`: clickable "Alle › N › 70 › 70.2" path of the drill-down root; `node_clicked(code)` ("" = root) |
| WZ node detail | `widgets/wz_node_detail.py` | `WZNodeDetail`: title, level, chain, counts (main / any / websites), the catalog's Einschlüsse / Umfasst ferner / Ausschlüsse, and one check box per profile (`assign_requested(profile_id, code, on)`; disabled when an ancestor covers it) |
| WZ status | `widgets/wz_service_status.py` | `WZServiceStatus`, a status-bar label of the main window: the WZ analysis' state every 30 s (`is_service_alive()`: what the last read said, False after a failed, empty or idle read and when that read is older than 90 s — the DB-switch lock asks it), hidden when there is none; on the first read after the app starts it offers to resume an analysis that has no process. Signal `state_read(dict)`: `MainWindow._on_wz_state` reloads the campaign data (`_refresh_filter_engine_after_enrichment`) once the analysis filled `wz.refresh_after_companies` (10 000) companies, or any after `wz.refresh_minutes` (30), never while a reload or a modal dialog is open |
| Campaign Preview | `widgets/campaign_preview_dialog.py` | Pre-start, view-only preview for one sample company: rendered email 1 (`QTextBrowser`), generated PDF letter(s) honoring `pdf_count` (`QPdfView`), and the firm's static attachments (open on double-click). Opened from the Email Campaign tab's 👁 Preview button (`SendingTab.preview_requested` → `MainWindow.preview_email_campaign`); reuses the real content pipeline (`orchestrator.prepare_email_content`) so it reflects actual templates/dates/pdf_count |

## Signal Flow

Tabs do not talk to each other directly. All inter-tab communication goes through `MainWindow` signals:

```
CampaignTab                           SendingTab
  ├─ companies_loaded ──────────────► receives company list
  └─ campaign_settings_changed ─────► receives updated config

SettingsTab                           All tabs
  ├─ database_reconnect_requested(dict) ► MainWindow reconnects to PostgreSQL
  ├─ settings_saved ────────────────► MainWindow reloads config
  ├─ release_test_sends_requested ─► MainWindow deletes sends to that address
  └─ test_mode_changed ────────────► SendingTab.set_test_mode (locks contact forms), ContactFormsTab

CompanyTab                            MainWindow
  ├─ smtp_settings_saved ──────────► on_smtp_settings_saved (window title)
  ├─ profile_list_changed ─────────► on_profile_list_changed (header combo refresh)
  └─ profile_renamed(old, new) ────► on_profile_renamed (combo + company tab refresh)

SendingTab                            MainWindow
  ├─ launch_requested(instant) ─────► _on_launch_requested → _create_scheduled_campaign
  ├─ preview_requested ─────────────► preview_email_campaign
  └─ email_sent / campaign_finished ► DashboardTab.refresh_stats()

ContactFormsTab                       DashboardTab
  └─ form_submitted ────────────────► refresh_stats()
```

## Tabs

| Tab | File | Responsibility |
|-----|------|----------------|
| WZ-Branchen | `wz_tab.py` | `WZTab`, main tab after Kampagnen (PostgreSQL only; otherwise a notice). The WZ 2025 tree with the number of analysed companies per node and the profiles that target it; checking a row assigns it to the profile chosen in "Zuordnen für" (`ProfileWZController`, saved in that profile's `profile.json`), and `assignments_changed(profile_id)` makes `MainWindow` re-lock the campaign filters. Top bar: profile, match mode per profile (Haupttätigkeit / inkl. Nebentätigkeiten), search (200 ms debounce, case/umlaut-folded, code prefixes incl. collapsed chain members), filter chips Alle / Nicht zugeordnet (rows holding companies no profile covers) / Dieses Profil, count toggle Haupt / Alle Codes, "Stand hh:mm · aktualisiere…" + refresh (`refresh_requested`), progress line "x von y Firmen analysiert · n nicht zuordenbar · m noch nicht analysiert" with a thin animated bar. A red notice under the top bar says when the selected profile's assignment is broken (`wz_tree.invalid_*`); the match combo is then disabled until a code is assigned. Body: breadcrumb + sub-tabs Baum | Matrix on the left, `WZNodeDetail` on the right. Double-click drills into a row (fade), the breadcrumb goes back; a row just (un)assigned pulses green. The campaign filters' "Bearbeiten…" (`wz_edit_requested`) opens this tab via `MainWindow._open_wz_tab()` on the active profile with the filter "Dieses Profil". Counts arrive from `MainWindow` (`set_result(WZCodeLoadResult)`, `set_not_analysed`, `set_loading`); the tab never touches the database |
| Dashboard | `dashboard_tab.py` | Stat cards, failed-items tables, CSV export |
| Campaign | `campaign_tab.py` | Letter dates, limits, company loading |
| Sending | `sending_tab.py` | Email campaign configuration, launch + progress. Step 2 opens with the **Jetzt / Geplant** mode radio, because that answer decides the send date every other date on the form is measured against; *Geplant* reveals a date and a time window, *Jetzt* uses now → 23:59. One launch button (`launch_requested(instant)`) follows the mode in label and colour; either way a scheduled campaign is created, so every run is tracked in the Scheduled tab and its followups hang off a real campaign record. **Letter dates** count back from the send date, and a date picked by hand is never re-derived when the campaign moves — only its offset is re-read (`_re_derive_letter_dates`, `_letter_touched`). Such a date is also persisted (`letter_date_pins`, `persist_letter_date_pins`, written on Save Settings and on campaign creation, restored by `_restore_letter_date_pins`): the day offsets are measured from today, so without a stored date a hand-picked one came back a day later every morning. `usable_pin()` is the shared rule for reading one back — a pin that no longer precedes the send date is dropped rather than clamped, because `QDateEdit` silently moves a value past its maximum. `campaign_dates` is the single source of those dates for both Preview and the created campaign. **PLZ**: the checkbox under the field fills it with all 1482 postal codes of the 80 % subsidy area (`shared/foerder_plz.py`, the dataset DB-Tools uses too). The codes go into the field, not into a hidden flag, so the run uses what is on screen and the list stays editable — deleting one code unticks the box, restoring them all ticks it again. There is **no email auto-stop**: an instant run works through its list (an estimated finish time is shown, and warns when the list is longer than the day), a scheduled run is stopped by its own `time_end` via the scheduler — one stop mechanism, per campaign, surviving a restart. Stop a running campaign from CampaignManagerTab. `set_test_mode(enabled)` locks the contact-forms checkbox off while Test Mode is on: a form is submitted to the company's real website and has no test address to divert to. Pause/Stop live in CampaignManagerTab |
| Contact Forms | `contact_forms_tab.py` | **Legacy, hidden.** Form submission Start/Pause/Stop + progress. A run is refused for a profile that cannot be read. `CampaignsTab` still builds it (MainWindow wires `contact_forms_tab`) but does not add it to the tab bar: forms are sent from the Email campaign, and one visible entry point keeps users on the right screen |
| Followup | `followup_tab.py` | IMAP reply checking, threaded followup emails. "Send" and "Check replies" first ask `reply_mailbox_problem`: without a reply mailbox nothing starts and a warning says what to fill in. When a run ends early (follow-up sending switched off, profile or account not usable), a message says why and the list is loaded again with the firms still open |
| Tracking | `tracking_tab.py` | In-memory email/forms tracking tables, and the manual **mark as replied** - the hand-operated counterpart to the automatic reply check. Each checkbox carries its record's index into `_filtered_data` (`_DATA_INDEX_ROLE`), never its visual row: row numbers change the moment the table is sorted, so mapping by row would write `in_process` to whichever company happened to sit at that position |

| Company | `company_tab.py` | Per-profile everything. Holds the **campaign mode** combo (`campaign.lead_mode`, first setting under the app title because it changes what several settings below it mean), which emits `lead_mode_changed` so the tabs that lock something hear about it without waiting for a profile switch. In `email_only` the template editors carry a banner, and saving a template that still uses `{ki_url_text}` asks for confirmation — the app never edits the user's texts, so it says so where they are edited. The Gemini box is the one **global** block on this otherwise per-profile tab — API keys, model and the KI-Text opening phrase all live in `config.json` — so its title says »gilt für alle Firmen«; the box under it overrides the opening phrase for the selected firm alone (`ki_intro_phrase` in `profile.json`, empty = inherit), the same precedence the Gemini API key already had. The Settings page has **one Save**, pinned below the scroll area: the page carries one dirty flag, and one button that saves everything says so, where per-group buttons would hide which groups a press touches (`_save_settings_page`, `test/test_company_tab_saving.py`). The Gemini box keeps its own button - one Save per scope. Inner tabs: **Settings** (title, sender, SMTP, PDF margins, Gemini, KI-Text opening, signature), **Email & Letters** (`email_1/2`, `letter_1/2`), **Contact Forms** (`contact_max`), **Address Block** (`address` — the PDF recipient lines). Every editor reads/writes the active profile's directory through `TemplateLoader`; `_build_template_tab(names, kind=…)` builds all three editor tabs, with `kind` selecting the placeholder list, the reference strip, and whether markup buttons apply (email/letters only) |
| Settings | `settings_tab.py` | PostgreSQL connection (test + save, `database_reconnect_requested(dict)` → `MainWindow.on_database_reconnect`; Save and reconnect neither saves nor reconnects while `MainWindow._running_jobs()` names a running job — campaign or its preparation, scheduled followup, reply watch, followup tab send/IMAP, CSV export, WZ codes read, WZ analysis service (`WZServiceStatus.is_service_alive()`), DB Tools import/enrichment/discovery — and says `settings.db_switch_blocked`; the tabs answer through `is_busy()` / `is_exporting()`), test mode incl. **Release test sends** (`release_test_sends_requested` signal → `MainWindow._on_release_test_sends`: count, confirm, delete every `emails_sent_*` row addressed to one recipient), **Replies** — the app-wide **follow-up brake** (`followup.sending_enabled`, saved on click with no Save button, like Test Mode; a failed save is shown, because a brake that waits for one is a brake you think is on) and next to it **Delete all scheduled follow-ups** (`cancel_scheduled_followups_requested` signal → `MainWindow._on_cancel_scheduled_followups`: count + date range, confirm with No as default, `ScheduledFollowupController.cancel_all_pending()`; only `pending` rows become `cancelled`, a running one is left alone), how often replies are checked (`mail.watch_enabled`, `mail.watch_interval_minutes`, default 15 min → `MainWindow.reply_watch_timer`, which scans every profile grouped by mailbox and skips a tick while the previous pass, a followup or the Followup tab's own mailbox check is running) plus the app-wide reply mailbox (`config["mail"]`, `reply_mailbox_saved` signal → `MainWindow.on_reply_mailbox_saved`): an OPTIONAL override, normally left empty. Empty means the reply check opens the SMTP login's own mailbox, which is where the firm addresses' aliases are forwarded. Filling it in redirects reading for every profile at once — for an archive mailbox nobody empties, say, which per profile would mean typing the same login once for every profile — global Silent BCC (`silent_bcc_saved` signal → `MainWindow.on_silent_bcc_saved`), the KI page (the AI entry table `widgets/llm_entry_table.py`, the opening phrase of the AI paragraph, the privacy filter switch `llm.privacy_filter` with its info line, saved with the AI entries, the night batch), browser setup, appearance |
| AI entry table | `widgets/llm_entry_table.py` | `LlmEntryTable(statuses)`, `masked(key)`: the ordered `llm.entries` of Settings ▸ KI (Nr., Anbieter, Bezeichnung, masked key, Modell, Status from `FailoverList.statuses()` every 5 s) with „+ Eintrag hinzufügen“ / „Entfernen“ (asks „Eintrag {nr} ({label}) wirklich entfernen?“) / „Nach oben“ / „Nach unten“ and a row editor: provider combo (Google Gemini, OpenAI, Anthropic Claude), key field (password echo, placeholder per provider), model combo of the provider's catalog models (editable, tooltip), label. It edits a working copy; `problem()` names the first row without key or model or a repeated entry, `entries()` is what Save writes to `llm.entries`. An empty list shows „Es ist kein KI-Eintrag angelegt. …“ |
| Scheduled | `scheduled_campaigns_tab.py` | Every scheduled campaign and followup of every profile, colour-coded per profile. One that cannot start (its profile cannot be read) is marked `missed` and `MainWindow` shows the reason. The **View** filter (`in_view()`, `VIEW_*`): *Active* = `pending`/`running` (what is still going to run), *Scheduled follow-ups* = followups still `pending` (exactly what Settings ▸ Delete all scheduled follow-ups removes), *Missed / failed* = `missed`/`timed_out`/`failed` (each waits for Reschedule), *All* = every non-test row, *Test*. Campaign Total/Sent read `company_count`/`sent_count`. **Sorting** compares a key per cell (`row_sort_keys()` → `_SortItem`, `_SORT_ROLE`), never the text: Date = ISO date + start time (the cell shows DD.MM.YYYY, which as text sorted by day first), Total/Sent as numbers, Status by meaning (running → queued → pending → missed → failed → timed_out → completed → rescheduled → cancelled), Name/Profile case-blind with ä = a and a followup right after its campaign; every key ends in date, time, campaign-before-followup, id, so ties stay in date order, and a blank "—" stays at the bottom in both directions. Opens by Date ascending (Qt's default was the hidden ID column as text); a header click survives refreshes and view switches, a click on Actions puts the previous sort back. Not persisted across restarts |
| Logs | `logs_tab.py` | Level filtering, search, auto-scroll, export |
| Import (E-Mails) | `email_import_tab.py` | Turning a bought address list into complete leads inside the app, without a database client such as DBeaver: the import fills in what the list does not carry. Lives in the DB Tools window like OSM Import and Discovery, and only when the backend supports it (PostgreSQL) **and** an app config was passed (the scrape phase needs the Gemini settings). Two inputs: addresses (pasted, or pulled out of any .xlsx/.csv column) and one `Quelle` for the whole batch — the dropdown is filled from the sources already in the DB, because the campaign filter matches the source exactly and a typo there hides the whole batch. Start confirms first: the run costs AI requests and time, and only complete leads are kept. `Testlauf` scrapes and reports but writes nothing. The log names every dropped address and why (freemail, dead domain, no company name …), which is how the user judges whether a list was worth buying. Companies the list names that were already in the DB are offered for re-labelling afterwards (`RetagSourcesDialog`; never in a test run). The undo record (`data/last_lead_import.json`) survives a restart and holds both the new ids and the re-labelled `[id, old source]` pairs; undo deletes the first and restores the second. Companies already written to are kept |
| Discovery | `discovery_tab.py` | AI market research. Lives in the DB Tools window (`enrichment_window.py`), not the main tab bar — like OSM Import it brings *new* companies in. Query + count → progress/log → per-run review table (approve, exclude, delete junk, hand off to the campaign). All logic sits in `DiscoveryController`; the tab only renders signals. Added only when the backend supports it (PostgreSQL) |
| AI Enricher | `enrichment_tab.py` | The AI tasks of the DB Tools window (`EnrichmentWorker`, `UnifiedEnrichmentWorker`, the night batch). Every run gets the process-wide LLM client (`make_llm(config.settings)`). The group „KI-Anbieter und Schlüssel“ is a read-only list of every AI entry in failover order (the entries of Settings ▸ KI, then old per-profile keys; `workers.llm_status.key_list_rows`: number, label, provider, masked key) and every 5 s what it is doing (`FailoverList.statuses()` → `workers.llm_status.entry_status_text`: „bereit“, „wartet noch {seconds} s“, „Tageslimit erreicht, wieder ab {time} Uhr“, „Ausgabenlimit erreicht, neuer Versuch morgen“, „gestört, neuer Versuch ab {time} Uhr“, „Schlüssel abgelehnt“, „Modell nicht verfügbar“). The entries are edited only in Settings ▸ KI. `EnrichmentDialog(db_manager, parent, config)` takes no Gemini key or model. The Website Finder group has the checkbox „Webseiten über die Google-Suche finden (genauer, aber kostenpflichtig: ca. 14 $ je 1000 Suchen, 5000 Suchen pro Monat frei)“: unchecked whenever the tab opens and again after each website finder run, never saved; it becomes `EnrichmentConfig.web_search` of that run only |

## Settings scopes

**Where you edit a setting says whose it is.** Two surfaces, plus a third for
bulk editing:

| Scope | Stored in | Edited in |
|---|---|---|
| **All firms** | `config.json` | Settings tab — database, test mode, Silent BCC default, browser, theme |
| **This firm** | `profiles/<name>/profile.json` and that profile's files | Company tab — sender, SMTP/IMAP, subject, terminlink, PDF blanks and margins, attachments, signature, templates |
| **All firms at once** | each `profile.json` (`wz` section) / `config.json` | WZ-Branchen tab (target industries of every profile, tree and matrix), and the profile Excel round-trip on the Company tab |

Some settings are a **global default with a per-firm override**. The default
lives on the Settings tab, the override on the Company tab, and the override
field shows the inherited value as its placeholder with a "Use global" button
— an empty field means "follow the global setting", never "nothing at all".
Today: `monitoring.silent_bcc` → `smtp.silent_bcc`, and
`gemini.intro_phrase` → `ki_intro_phrase` (`shared/ki_intro.py`).

One exception: the Gemini box is global but sits on the Company tab (its
title says so).

The Company tab's Settings page is split by **what a block is for**, not by
which file it lands in: **📤 Absender / Amazon SES** (From name, From address,
the verified-domain picker, silent BCC), **✉️ Kampagnentexte**, **📬 Antworten
(IMAP)** and **📧 SMTP (Legacy)**. With two backends the split shows which
fields send mail: under SES the SMTP credentials only open the reply mailbox,
and the note saying so sits in the group it is about. The **Verified domain** combo offers
domains and not addresses because that is what SES verifies — an identity
covers every mailbox on it, so picking one rewrites the part after the `@` and
leaves the name in front to be typed. It is filled from the identity cache
(`shared/ses_identities.cached_index`, warmed at startup, see below) and
`activated` rather than `currentIndexChanged`, because the latter also fires
when the list is rebuilt and would have rewritten the profile's From address
every time the snapshot refreshed. The amber line under the field is the
verdict for the address as typed; **no surface on this tab calls AWS**, so a
cold cache keeps it hidden rather than showing a verdict it cannot support.

Every probe button — **Test SMTP** and **Test IMAP** on the Company tab, **Test SES** on Settings ▸ Delivery — goes through `ui/widgets/async_probe.start_probe()`, which runs the probe on `AsyncRunner`'s thread pool, disables the button until it answers and holds the runner in a set meanwhile (one that goes out of scope takes its pending signal with it, and the result never arrives). It is one function rather than a method per tab because two copies would drift. `button` may be `None` for work nobody started by clicking: `MainWindow._warm_ses_identities()` uses it that way to fill the SES identity cache once at startup — silently, because every surface renders a cold cache honestly, and in the background, because the call is 984 ms and the full socket timeout when AWS cannot be reached. It makes no call at all unless the AWS credentials are complete, so an SMTP install never waits on a socket it has no use for, and it is repeated from `on_delivery_backend_saved` because the region may change with the backend.

A settings group is built from `ui/widgets/settings_group.py` — `SettingsGroup` states its scope in its own title (»all firms« / »this firm only« / »all firms, edited together«, one i18n key each), `hint_label()` is the small explanatory line, `save_button()` the one Save style, `save_settings()` writes `config.json` and shows a message when that fails (how settings are read and changed: docstring of `config_manager.py`). An override field gets its placeholder from `ui/widgets/scoped_field.show_inherited()`, which resolves the app layer through `shared/campaign_settings.py` so the field and the send path can never disagree about what a firm would inherit — empty there means “follow the global setting”, never “nothing at all”.

`config.json` itself is declared in `shared/app_config.py` and guarded
by `test/test_settings_inventory.py`: every declared setting must have a
reader. `test/test_config_file_access.py` keeps the app from opening the file
anywhere but in `config_manager.py` and the settings backup.


### Discovery hand-off

```
DiscoveryTab.load_into_campaign(company_ids)
  └─► EnrichmentWindow.load_into_campaign
        └─► MainWindow.on_discovery_companies_loaded
              └─► _apply_campaign_rules()  → loaded_companies → SendingTab
```

Discovery hands over an explicit ID list rather than a filter, so
`_apply_campaign_rules` re-applies the campaign's *safety* rules (CEO
requirement, sent history, dedup, junk website, reserved and locked IDs) as an
intersection, and reports how many were dropped — silently emailing a company
twice would be far worse than a short list. The user's *scoping* filters
(country / PLZ / city / industry / source) are cleared first: they describe a
different search than the one discovery just ran and would discard the batch.
Companies inserted after the filter engine's snapshot was taken are unknown to
it (`FilterEngine.known_ids`) and pass through untouched — a row created
seconds ago cannot have send history.

## Database access

The UI reads and writes data only through controllers;
it never calls a repository (`db.<domain>.…`) itself.
`test/test_ui_db_boundary.py` enforces it by parsing every file here. The
connection's lifecycle stays in the UI: `is_connected()` / `disconnect()` and
`connect_migrated()` in `main_window.py`, `Database.probe()` in the Settings
tab. The filter engine's sent history is re-read off the GUI thread by
`workers.sent_history_refresher.SentHistoryRefresher` (`MainWindow._request_sent_history`
after a send, a release or a block); `test/test_sent_history_off_gui.py` keeps
`ui/` from calling the engine's history methods itself. While a read is
pending, the email Load, the discovery batch and the group review wait for it
(`when_fresh`), with the status-bar busy bar showing. The controller methods
it uses for that are plain pass-throughs on the GUI thread, so each call site
keeps its own error handling. A UI object that holds a controller refreshes
it wherever it refreshes its `db` (its `set_db`, or the attribute loop in
`MainWindow.on_database_reconnect`). The reconnect also hands the new database
to an open DB Tools window (`EnrichmentWindow.set_db`).

| UI | Controller | Calls |
|----|------------|-------|
| `main_window.py` (failed badge after a load and after a discovery hand-off) | `CampaignController` | `count_failed_companies` |
| `tabs/contact_forms_tab.py` (Load) | `CampaignController` | `get_companies_for_forms_fast` |
| `tabs/tracking_tab.py` (mark as replied) | `CampaignController` (`self.campaign_controller`) | `update_email_status` |
| `dialogs/profile_manager_dialog.py` (Replies, Sent, Queued columns) | `StatsController`, passed in as `stats=` and built by `CompanyTab._open_profile_manager` from its current `_db` on every opening | `get_sent_counts_by_profile`, `get_reply_counts_by_profile`, `get_scheduled_counts_by_profile` |
| `enrichment_dialog.py` (OSM import's duplicate guard), `tabs/enrichment_tab.py` (AI Enricher count) | `CompaniesController` (`self._companies`, swapped in `set_db`: `EnrichmentWindow.set_db`, `EnrichmentTab.set_db`) | `count_companies_with_filters` |
| `tabs/email_import_tab.py` (source list, re-labelling, undo) | `CompaniesController` (`self._companies`, swapped in `set_db`) | `get_distinct_values`, `replace_company_sources`, `delete_imported_companies` |
| `widgets/tag_input_widget.py` (autocomplete) | `CompaniesController`, built or swapped by `set_db(db, column)` | `get_distinct_values` |

## Table conventions

`widgets/copyable_table.py` — `CopyableTableWidget`. Qt's built-in Ctrl+C on an
item view copies **only the current cell**, whatever else is selected; this
copies the whole selection as tab-separated rows, so a multi-cell block pastes
into Excel as a grid. It also outlines the current cell, which row selection
otherwise hides — the whole row highlights and nothing shows which cell a
single-cell copy would take. Used by the Discovery review table and the Profile
Manager.

Two traps come with `setSortingEnabled(True)` on a `QTableWidget`, both handled
in the Discovery table and worth copying elsewhere:

- fill rows with sorting **off**, or rows reshuffle between `setItem` calls and
  cells land in the wrong row;
- never index a backing list by row number — resolve the record through an id
  stored on the row, because view order and model order diverge the moment a
  header is clicked.

Numeric columns need a `QTableWidgetItem` subclass comparing on a stored value;
the default compares display strings, so "12" sorts before "9".

## Styling

Dark theme is applied via QSS in `main_window.py`. Tab bar stretches to fill 100% width.
