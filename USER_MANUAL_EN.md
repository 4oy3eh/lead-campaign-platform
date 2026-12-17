# Lead Campaign Platform — User Manual (EN)

> **How to use this document**
> Sections marked with `📷  SCREENSHOT: ...` code blocks are placeholders — insert the corresponding screenshot at that location.

---

## Table of Contents

1. [Overview](#1-overview)
2. [Main Window Layout](#2-main-window-layout)
3. [Dashboard Tab](#3-dashboard-tab)
4. [Campaigns Tab](#4-campaigns-tab)
   - 4.1 [Email Campaign](#41-email-campaign)
   - 4.2 [Followup Campaign](#42-followup-campaign)
   - 4.3 [Contact Forms Campaign](#43-contact-forms-campaign)
5. [Active Tab — Campaign Monitor](#5-active-tab--campaign-monitor)
6. [Tracking Tab](#6-tracking-tab)
7. [Company Tab — Profiles, Settings & Templates](#7-company-tab--profiles-settings--templates)
   - 7.1 [Settings Sub-tab](#71-settings-sub-tab)
   - 7.2 [Email & Letters Sub-tab](#72-email--letters-sub-tab)
   - 7.3 [Contact Forms Sub-tab](#73-contact-forms-sub-tab)
8. [Settings Tab](#8-settings-tab)
9. [Logs Tab](#9-logs-tab)
10. [DB Tools Window](#10-db-tools-window)
11. [Workflows (Step-by-Step)](#11-workflows-step-by-step)
    - 11.1 [Create a New Profile (Company)](#111-create-a-new-profile-company)
    - 11.2 [Add a New Country / Import Companies](#112-add-a-new-country--import-companies)
    - 11.3 [Enrich Company Data](#113-enrich-company-data)
    - 11.4 [Run an Email Campaign](#114-run-an-email-campaign)
    - 11.5 [Run a Followup Campaign](#115-run-a-followup-campaign)
    - 11.6 [Run a Contact Forms Campaign](#116-run-a-contact-forms-campaign)
    - 11.7 [Filter and Load Companies](#117-filter-and-load-companies)
12. [Configuration Reference](#12-configuration-reference)

---

## 1. Overview

Lead Campaign Platform is a campaign management tool for sending personalised outreach emails and contact-form submissions to potential leads. It supports multiple company profiles, AI-assisted personalisation (Gemini), and a PostgreSQL database server.

**Key concepts:**

| Term | Meaning |
|---|---|
| **Profile** | One logical "sender company" with its own branding, SMTP, templates, and campaign history |
| **Letter 1 / 2** | First outreach vs. followup (second touch) |
| **Test Mode** | All sends go only to one test address instead of real leads |
| **Junk Website** | A website flagged as invalid/spam by the Junk Validator |

---

## 2. Main Window Layout

```
📷  SCREENSHOT: Full main window with all areas labelled
    [ insert screenshot here ]
```

The main window has three zones:

### Header Bar
| Element | Description |
|---|---|
| **App Title** | Displays the active profile's name (editable in Company tab) |
| **👤 Profile Name** | Shows which profile is currently active (green label) |
| **Language Selector** | Drop-down to switch UI language (EN / DE). Takes effect immediately |
| **🔧 DB Tools** | Opens the DB Tools floating window for enrichment and validation tasks |

### Tab Bar (7 tabs)
Tabs are pinned to the top and scale with window width.

| Tab | Icon | Purpose |
|---|---|---|
| Dashboard | 📊 | Real-time campaign statistics |
| Campaigns | 📤 | Load companies and launch campaigns |
| Tracking | 📊 | History of all sent emails and forms |
| Active | 🔄 | Live monitor and control of running campaigns |
| Settings | ⚙️ | Database connection, test mode |
| Company | 🏢 | Profiles, SMTP, PDF, Gemini settings, and template editors |
| Logs | 📋 | Real-time application log viewer |

### Status Bar
Bottom strip. Shows the current action, errors, or "Ready" when idle.

---

## 3. Dashboard Tab

```
📷  SCREENSHOT: Dashboard tab with stat cards and failure tables
    [ insert screenshot here ]
```

Auto-refreshes every 30 seconds. Shows today's activity at a glance.

### Stat Cards

| Card | What it shows |
|---|---|
| **📧 Sent Today** | Emails sent in the last 24 h |
| **✅ Success Rate** | Percentage of sends that succeeded |
| **💬 Active Campaigns** | Number of campaigns currently running |
| **📨 Total Sent Overall** | Cumulative all-time email count |
| **📝 Forms Sent** | Contact form submissions today |

### Failed Items (tabbed)

- **📧 Email** — table of today's failed email attempts: Time · Company · City · Address · Error
- **📝 Forms** — table of today's failed form submissions: Time · Company · City · Website · Error

Both show "✅ No failures today" when clean.

### Buttons

| Button | Action |
|---|---|
| **🔄 Refresh** | Manual reload from database |

---

## 4. Campaigns Tab

```
📷  SCREENSHOT: Campaigns tab showing the three sub-tab bar
    [ insert screenshot here ]
```

A container with three independent sub-tabs. Choose the campaign type with the sub-tab bar at the top.

---

### 4.1 Email Campaign

```
📷  SCREENSHOT: Email campaign sub-tab, both steps visible
    [ insert screenshot here ]
```

Sends personalised emails from your SMTP account to loaded companies.

#### Step 1 — Load Companies

Use the **Filter Widget** to narrow down targets:

| Control | Description |
|---|---|
| **Country** | Filter by country (e.g., DE, AT, CH) |
| **City / Region** | Optional city or postal area |
| **Industry** | Limit to a specific sector |
| **Company Size** | Filter by employee count range |
| **Limit** | Max number of companies to load |
| **Load** button | Executes the query — shows "Loaded: N" below |

> **Tip:** The system automatically skips companies already contacted recently based on the cutoff dates configured in Step 2.

#### Step 2 — Send Configuration

| Control | Description |
|---|---|
| **Delay between emails** | Seconds to wait between sends (30 – 600 s). Prevents spam detection |
| **Letter 1 cutoff (days)** | Only send Letter 1 to companies first-contacted more than N days ago. Shows the resulting date inline (e.g., "→ 25.03.2026") |
| **Letter 2 cutoff (days)** | Same logic for second letters |
| **Auto-Stop** checkbox | When enabled, campaign stops automatically at the configured time |
| **Auto-Stop time** | Clock picker (HH:MM). After the time passes today, shows "⏹ Auto-stop triggered today" |
| **💾 Save Settings** | Persists delays and dates to `config.json` |
| **📅 Schedule** | Opens the Schedule dialog — reserves the loaded companies and creates the run in the **Scheduled** tab. There is no immediate-start button: every run is scheduled, so it can be followed in **Scheduled** |
| **👁 Preview** | Shows email 1 + PDF + attachments for one company |

> **Note:** While a campaign is running, the Schedule button is disabled and shows "Campaign running — manage in Active tab".

---

### 4.2 Followup Campaign

```
📷  SCREENSHOT: Followup tab with four steps visible
    [ insert screenshot here ]
```

Checks your inbox for replies, then sends a second letter to non-responders.

#### Step 1 — Check Replies (IMAP)

| Control | Description |
|---|---|
| Up-front check | **Check Replies** and **Send Followup** first check whether a reply mailbox is set up. If not, nothing starts and a warning says what to fill in (Company tab or Excel columns `smtp.imap_user` / `smtp.imap_password`) |
| **Check Replies** button | Connects to the reply mailbox (the firm's IMAP settings) and searches **every folder** — subfolders and trash included — for replies. Nothing is marked as read; our own copies (Silent BCC, Sent) and absence notices do not count as replies |
| Progress bar | Shows scan progress |
| Status label | Live feedback ("Checking 500 emails…") |
| Stats box (blue) | After scan: number of new replies found, companies updated |

#### Step 2 — Load Companies

| Control | Description |
|---|---|
| **Days since first contact** | Load companies with status `sent_1` and first contact > N days ago |
| **Refresh** button | Loads the list. Only enabled after IMAP check is done |
| Count label | "X companies ready for followup" |

#### Step 3 — Review Table

Columns: **Company · Email · Status · Letter Date · Notes**

The table is disabled until Refresh is clicked.

#### Step 4 — Send

| Button | Action |
|---|---|
| **Send Followup** (green) | First re-checks the mailbox for replies from the selected firms, then sends the `email_2.txt` template (reply-chain preserved). Firms that answered meanwhile are skipped ("Replied — skipped"). If the mailbox cannot be checked, **nothing** is sent |
| Progress bar | Sent / Total |

---

### 4.3 Contact Forms Campaign

```
📷  SCREENSHOT: Contact forms tab
    [ insert screenshot here ]
```

Finds and fills contact forms on company websites using a headless browser.

#### Step 1 — Load Companies

Same Filter Widget as the Email tab. Additional info shown below the filter:
- Total companies with detected contact forms
- Breakdown by grade (A / B / C)
- Breakdown by current status

#### Step 2 — Send Configuration

Same controls as Email Campaign (delay, cutoffs, auto-stop), plus:

| Button | Description |
|---|---|
| **▶ Start** (green) | Normal speed — uses configured delay |
| **⚡ Fast Send** (orange) | Shorter delays between submissions |

---

## 5. Active Tab — Campaign Monitor

```
📷  SCREENSHOT: Active tab with one running campaign card
    [ insert screenshot here ]
```

Shows all currently running campaigns as individual cards, one per active profile.

### Campaign Card

```
📷  SCREENSHOT: Single campaign card with all elements labelled
    [ insert screenshot here ]
```

| Element | Description |
|---|---|
| **Header** | Profile name + campaign type (e.g., "Default — Email") and start time |
| **Progress bar** | "347 / 1000" — filled proportionally |
| **✅ Sent** | Count of successful sends |
| **❌ Failed** | Count of failures |
| **⏭ Skipped** | Count of skipped companies (already contacted, junk, etc.) |
| **Status text** | Current worker status (e.g., "Sending to ABC GmbH…") |
| **🕐 Next send in MM:SS** | Countdown to the next send (delay timer) |
| **⚠️ Rate limited: MM:SS** | Shows when SMTP rate limit is hit (yellow) |

### Control Buttons

| Button | Action |
|---|---|
| **Pause** | Suspends the campaign after the current send completes |
| **Resume** | Continues a paused campaign |
| **Stop** (red) | Immediately terminates the campaign |

---

## 6. Tracking Tab

```
📷  SCREENSHOT: Tracking tab, both sub-tabs visible
    [ insert screenshot here ]
```

Permanent history of every outbound communication.

### Stats Bar

`Total: N · ✅ Sent: N · ❌ Failed: N` + **🔄 Refresh** button

### Email Tracking Table

Columns: **Company · Email · Sent At · Status · Error**

Status values: `sent_1` (first email sent), `sent_2` (followup sent), `in_process` (reply received — active conversation), `failed`, `replied`

### Forms Tracking Table

Columns: **Company · Website · Sent At · Status · Error**

> Click **Refresh** to reload the latest records from the database.

---

## 7. Company Tab — Profiles, Settings & Templates

```
📷  SCREENSHOT: Company tab showing profile bar and inner tab bar
    [ insert screenshot here ]
```

Manage sender profiles and all per-profile configuration. The tab contains three inner sub-tabs:

| Sub-tab | Contents |
|---|---|
| **Settings** | App title, PDF blanks, margins, SMTP, sender info, Gemini |
| **Email & Letters** | Template editors for Email 1, Email 2, Letter 1, Letter 2 |
| **Contact Forms** | Template editors for Form (Max / Long / Medium / Short) |

### Profile Bar (top, always visible)

```
📷  SCREENSHOT: Profile bar close-up
    [ insert screenshot here ]
```

| Control | Action |
|---|---|
| **Profile dropdown** | Select a profile to switch to it |
| **➕ New Profile** button | Opens a dialog — enter a name to create a new sender profile |
| **✏️ Rename** button | Renames the currently selected profile |
| **🗑 Delete** button | Deletes a chosen profile (asks for confirmation) |

> Each profile is completely independent: its own templates, SMTP credentials, PDF blanks, Gemini API key, and campaign history.

---

### 7.1 Settings Sub-tab

```
📷  SCREENSHOT: Company tab → Settings sub-tab, fully filled
    [ insert screenshot here ]
```

#### Application Title

Free-text field — sets the window title and header label for this profile.
Click **💾 Save** to apply.

#### PDF Blank Templates

| Field | Purpose |
|---|---|
| **Page 1 template** | PDF blank used for the first page of generated letters |
| **Page 2+ template** | PDF blank used for continuation pages |

Click **📁 Browse** to select a PDF file from disk.

#### PDF Margins (mm)

Six numeric spinners:

| Spinner | Default | Description |
|---|---|---|
| **Left** | 25 mm | Left margin for all pages |
| **Right** | 20 mm | Right margin for all pages |
| **Top p.1** | 50 mm | Top margin on page 1 (leaves space for letterhead) |
| **Top p.2+** | 25 mm | Top margin on pages 2 and beyond |
| **Bottom** | 28 mm | Bottom margin for all pages |
| **Address gap** | 28 mm | Gap between letterhead area and address block |

| Button | Action |
|---|---|
| **👁 Preview** | Opens a live preview dialog — updates as you adjust spinners |
| **💾 Save** | Saves margins to profile |

#### SMTP Configuration

| Field | Description |
|---|---|
| **Host** | Outgoing mail server (e.g., `smtp.gmail.com`) |
| **Port** | Usually 587 (STARTTLS) or 465 (SSL) |
| **Username** | Email account login |
| **Password** | Email account password |
| **From Email** | The address that appears in the "From:" header |
| **From Name** | The display name in the "From:" header |
| **IMAP server / user / password (replies)** | Mailbox the recipients' replies arrive in — the From address's mailbox. Empty = same credentials as SMTP. **Fill in when sending through a shared relay account**: otherwise the wrong mailbox is checked, replies are missed and followups also reach firms that already answered |
| Hint below the IMAP fields | "⚠ Reply mailbox not set up" — visible while the firm cannot send followups; disappears once the fields fit. In the **Profile Manager** the **Replies** column (✓/⚠) shows the same for all firms at a glance |
| **🔍 Test IMAP** | Logs in to the reply mailbox and shows which mailbox is checked; warns when it is not the From address's or is completely empty. **In both cases no followups are sent for the firm** until the IMAP fields are filled in (entering the sending account there confirms it — only sensible when replies are forwarded to it) |
| **Email Subject** | Subject line used for all outgoing emails |
| **Terminlink** | Appointment scheduling URL — inserted via `{terminlink}` placeholder in templates |
| **🔍 Test Connection** | Verifies credentials with a live SMTP connection |
| **💾 Save** | Persists all SMTP settings |

#### Sender Info (Contact Forms)

Identity shown when submitting contact forms:

| Field | Description |
|---|---|
| **Name** | Your full name shown in form submissions |
| **Email** | Reply-to email address |
| **Phone** | Phone number (used in form fields) |
| **Company** | Company name shown in form submissions |
| **Website** | Your company website URL |

Click **💾 Save** to persist.

#### Gemini AI

| Field | Description |
|---|---|
| **API Key** | Gemini API key for AI personalisation (stored per profile, hidden by default) |

Click **💾 Save** to store the key.

---

### 7.1.1 Campaign mode (with a website, or e-mail only)

Right under the app title, this says what kind of companies the profile works
with. The setting is per profile and affects the whole chain.

| Mode | Meaning |
|---|---|
| **Companies with a website (normal)** | The default, today's behaviour: a company needs a website, KI-Text is generated, contact forms and enrichment are available |
| **E-mail addresses only (no KI-Text)** | Plain mailing: a website is no longer required, **no KI-Text** is generated and **no contact forms** are submitted |

In "e-mail only" mode:

- The campaign additionally includes every company **without** a website.
  Companies that have one stay in — only the requirement is dropped.
- "Also submit contact forms" is greyed out, as is sending on the Contact
  Forms tab. A contact form is a page on the company website; without one
  there is nothing to fill in.
- A contact person with a salutation is used when the row has one, otherwise
  "Sehr geehrte Damen und Herren". PDF letters are attached as usual.
- Enrichment **cannot** run for companies without a website — it works by
  reading that website. A website can be found later via DB Tools →
  Enrichers → Website Finder.

> **Important — the app does not edit your templates.** If a template still
> contains `{ki_url_text}`, that spot stays blank in every mail, and sentences
> such as "Wir haben uns Ihre Webseite angeschaut" are no longer true. The app
> points this out in three places: in the template editor, when saving such a
> template, and in the dialog before the campaign starts. Please remove the
> placeholder and the website wording yourself.
>
> As long as `email_1` keeps the placeholder, follow-ups will not quote the
> original mail and will not re-attach its PDFs.

Before a campaign starts in this mode, the app also shows how many of the
loaded companies have no website, how many will be addressed neutrally, and
how many get a letter without a postal address.

---

### 7.2 Email & Letters Sub-tab

```
📷  SCREENSHOT: Company tab → Email & Letters sub-tab with editor open
    [ insert screenshot here ]
```

Four template editors — one per inner tab:

| Tab | File | Used for |
|---|---|---|
| 📧 Email 1 | `email_1.txt` | First outreach email body |
| 📧 Email 2 | `email_2.txt` | Followup email body |
| 📄 Letter 1 | `letter_1.txt` | First letter / PDF body |
| 📄 Letter 2 | `letter_2.txt` | Followup letter / PDF body |

Each tab has a monospace text editor, a **💾 Save** button, and a **Reload** button.

**Available placeholders:**

| Placeholder | Inserts |
|---|---|
| `{firma}` | Company name |
| `{ceo_name}` | Full CEO name |
| `{anrede_short}` | Short salutation with surname (e.g., "Herr Müller"; no CEO → "Damen und Herren") |
| `{anrede_line}` | Full salutation line (e.g., "Sehr geehrter Herr Müller,") |
| `{strasse}` | Street address |
| `{plz}` | Postal code |
| `{ort}` | City |
| `{datum_schreiben_1}` | Date of first letter |
| `{datum_schreiben_2}` | Date of second letter |
| `{terminlink}` | Appointment scheduling link |

---

### 7.3 Contact Forms Sub-tab

```
📷  SCREENSHOT: Company tab → Contact Forms sub-tab
    [ insert screenshot here ]
```

Four template editors for contact form messages:

| Tab | File | Used for |
|---|---|---|
| 📝 Form (Max) | `contact_max.txt` | Contact form text — longest version |
| 📝 Form (Long) | `contact_long.txt` | Contact form text — long version |
| 📝 Form (Medium) | `contact_medium.txt` | Contact form text — medium version |
| 📝 Form (Short) | `contact_short.txt` | Contact form text — shortest version |

**Available placeholders:** `{firma}`, `{ceo_name}`, `{anrede_short}`, `{anrede_line}`, `{strasse}`, `{plz}`, `{ort}`, `{phone}`, `{website}`

---

## 8. Settings Tab

```
📷  SCREENSHOT: Settings tab showing database and test mode sections
    [ insert screenshot here ]
```

Application-wide technical settings (not per-profile).

### Database Configuration

The app stores its data in PostgreSQL. The database must exist on the server;
on an empty database the app creates its tables on the first start.

**Fields:** Host · Port · Database Name · Username · Password

| Button | Action |
|---|---|
| **🔍 Test Connection** | Validates the configured connection (shows success/failure dialog) |
| **💾 Save & Reconnect** (blue) | Applies new settings and reconnects the app |

### Test Mode

| Control | Description |
|---|---|
| **Enable Test Mode** checkbox | When ON, ALL emails and form submissions are redirected to a single test address |
| **Test Email Address** | The address that receives all test messages |
| **💾 Save Test Mode** (green) | Persists the setting |

> A yellow warning box appears in the window header while test mode is active.

---

## 9. Logs Tab

```
📷  SCREENSHOT: Logs tab showing coloured log lines and filter bar
    [ insert screenshot here ]
```

Real-time application log viewer.

| Control | Description |
|---|---|
| **🔍 Search box** | Filters displayed lines by text (live filter) |
| **Clear** (red) | Removes all log lines from the display |
| **Export** (green) | Saves current log lines to a `.txt` file |
| **ALL / DEBUG / INFO / WARNING / ERROR** | Radio buttons — show only selected log level |
| **Auto-scroll** checkbox | When checked, display always scrolls to the newest entry |

**Colour coding:**
- INFO → light text
- WARNING → yellow
- ERROR → red
- DEBUG → dimmed grey

Footer shows: `Showing X / Y logs`

---

## 10. DB Tools Window

```
📷  SCREENSHOT: DB Tools window with all tabs visible
    [ insert screenshot here ]
```

Opened with the **🔧 DB Tools** button in the header. Floats independently — you can keep working in the main window while it is open.

Window title: **"🔧 DB Tools — Enrichment & Validators"**

Contains **6 tabs:**

---

### 10.1 Enrichers Tab (AI-powered data enrichment)

```
📷  SCREENSHOT: Enrichers tab with key pool and task buttons
    [ insert screenshot here ]
```

#### Shared Controls (top of tab)

| Control | Description |
|---|---|
| **Filter Countries** | Multi-value tag input — limit enrichment to specific countries |
| **Count label** | "X companies ready to enrich" |
| **Dry-Run** checkbox | Preview what would change without writing to database |
| **Re-validate** checkbox | Forces re-processing of already-enriched records |
| **Progress bar** | X / Y items processed |
| **Log area** | Real-time output of the current task |

#### AI providers and keys (top-right panel)

Shows every AI entry in its order with provider and status (ready, waiting, daily limit reached, …). The entries themselves are added, ordered and removed only under **Settings ▸ AI**.

#### Available Tasks

**Validators sub-tab:**

| Task | What it does |
|---|---|
| **Junk Website Validator** | Flags websites that appear to be spam, parked, or broken |
| **CEO Validator (Germany)** | AI validates CEO name and gender for German companies — has confidence threshold slider |

**Enrichment sub-tab:**

| Task | What it does |
|---|---|
| **Contact Form Finder** | Scans company websites and marks those with contact forms |
| **Website Finder** | Finds missing website URLs for companies |
| **CEO Extractor (Impressum)** | Scrapes the German Impressum page for CEO name and title |
| **CEO Finder (Other Countries)** | Searches `/team`, `/about`, `/management` pages for CEO info |
| **Email Finder** | Extracts contact email addresses from company websites |
| **Industry Enrichment** | Uses AI to classify companies by industry sector |

Each task has **Run** and **Stop** buttons, plus a stats label (e.g., "347 found, 12 updated").

---

### 10.2 Import Tab (OSM)

```
📷  SCREENSHOT: Import tab with country / city fields
    [ insert screenshot here ]
```

Import company data from **OpenStreetMap** (Overpass API).

| Control | Description |
|---|---|
| **Country** dropdown / input | Target country for the import query |
| **City / Region** | Optional area filter |
| **Category** | OSM business category (e.g., `shop`, `office`) |
| **Limit** | Maximum records to import |
| **Import** button | Starts the Overpass query and inserts records |
| Progress bar | Shows import progress |
| Log | Shows inserted / skipped / duplicate counts |

> **Important:** Always run enrichment (CEO, email, contact form) after import — raw OSM data contains only address and category information.

---

### 10.3 Import Tab (E-Mails)

Turn a list of e-mail addresses into finished leads — no SQL, no DBeaver, and no
columns to fill in. You enter two things only: the addresses, and **one** source
for the whole run. Everything else is read off the company's own website.

**What happens to each address**

| Step | What is checked | Discarded when … |
|---|---|---|
| 1. Address | Is it an e-mail address at all? | typo, truncated line |
| 2. Mailbox | Company or private mailbox? | gmail, GMX, t-online, web.de …; `noreply@`, `postmaster@` |
| 3. Domain | Becomes the website: `info@mail.muster-gmbh.de` → `muster-gmbh.de` | portals and marketplaces; the domain appears twice in the list; the company is already in the database |
| 4. Website | Does the site answer? | domain parked, expired, unreachable |
| 5. Scrape (AI) | Impressum and contact form: **company name**, contact, salutation, street, postcode, city, country, industry | no company name on the page (bot wall, no Impressum); the Impressum belongs to another company (a franchise HQ) |
| 6. Save | A complete lead with website, e-mail and source | — |

> **Important:** only what survives **every** step is saved. A lead without a
> company name is not created: the name goes into the letterhead and the address
> block, so a row called "muster-gmbh.de" would not be half a lead but a
> misaddressed letter. The log names every discarded address and its reason,
> which is also how you judge whether a purchased list was worth the money.

| Control | Description |
|---|---|
| **Input box** | Paste addresses — one per line; comma, semicolon and tab work too, as does `"Muster GmbH" <info@muster.de>` |
| **Load addresses from file …** | Reads .xlsx, .xlsm, .csv or .txt and takes the addresses from **every** column and **every** sheet — the file needs no preparation. What it finds lands in the input box, where it can still be edited |
| **Source** (dropdown) | Required, applies to the whole run. The campaign filter matches this word **exactly**, so prefer an existing source from the list over typing a new one |
| **Test run (save nothing)** | Checks and scrapes everything but writes no company. Costs the same AI requests as a real import — useful to judge a new list first |
| **Start import** | Asks first: the run takes a while and consumes AI requests |
| **Stop** | Ends after the address in progress. Everything saved so far is kept |
| **Source for existing companies** (window after the import) | Appears when addresses on the list belong to companies already in the database. One tick per current source: ticked companies get this import's source, so the campaign finds them under it. OpenStreetMap and Overture are preselected; lists such as associations stay unticked. The old source is replaced. A list imported before this existed is simply run again with the same source |
| **Undo the last import** | Deletes the companies of the last import again and gives re-labelled companies their old source back. Companies that have already been contacted are kept |

> **Note:** no separate enrichment run is needed afterwards — it is part of the
> import. But only what the Impressum states can be found: if it names no
> managing director, the **contact** column stays empty and the company is
> skipped by an e-mail campaign while "require CEO" is on. The CEO extractor in
> the Enrichers tab is the tool for those.

---

### 10.4 Validators Tab (standalone)

Quick-access shortcuts to the same validators as in Enrichers tab — useful when you want to run a single validator without configuring key pool.

---

### 10.5 CEO Enrichment Tab

Focused view for CEO-related enrichment tasks (Impressum extractor and worldwide CEO finder).

---

### 10.6 Contact Forms Tab

Focused view for the Contact Form Finder task only.

---

## 11. Workflows (Step-by-Step)

---

### 11.1 Create a New Profile (Company)

A **profile** represents one sender identity (company). Create one for each brand or subsidiary you send from.

1. Go to **Company** tab.
2. In the **Profile Bar** at the top, click **➕ New Profile**.
3. Enter a name in the dialog (e.g., "Consulting GmbH") → click OK.
4. The new profile becomes active immediately.
5. Fill in the **Settings** sub-tab:
   - **Application Title** → the window title shown to you
   - **SMTP Configuration** → the outgoing email account
   - **Gemini AI** → API key for personalisation
   - **PDF Blank Templates** → letterhead PDFs
6. Go to the **Email & Letters** and **Contact Forms** sub-tabs to edit the 8 templates for this profile.
7. Done — the profile is ready for campaigns.

```
📷  SCREENSHOT: New profile dialog
    [ insert screenshot here ]
```

---

### 11.2 Add a New Country / Import Companies

Before you can send campaigns to a new country, you need company data in the database.

1. Click **🔧 DB Tools** in the header.
2. Go to the **Import (OSM)** tab.
3. Set:
   - **Country** — target country code (e.g., `AT` for Austria)
   - **City** — optional city filter (leave blank for whole country)
   - **Category** — OSM category (e.g., `office`, `company`)
   - **Limit** — how many records to import (start with 1000 to test)
4. Click **Import** and wait for the progress bar to complete.
5. After import, run enrichment to fill in CEO names, email addresses, and contact form URLs:
   - Go to **Enrichers** tab
   - Set **Filter Countries** to the new country
   - Run **Website Finder** (if websites are missing)
   - Run **CEO Extractor** or **CEO Finder**
   - Run **Email Finder**
   - Run **Contact Form Finder**

```
📷  SCREENSHOT: Import tab with Austria selected
    [ insert screenshot here ]
```
```
📷  SCREENSHOT: Enrichers tab after import, showing tasks in sequence
    [ insert screenshot here ]
```

---

### 11.3 Enrich Company Data

Use this when you have existing companies with missing data (no email, no CEO, no contact form).

1. Click **🔧 DB Tools** → **Enrichers** tab.
2. Add at least one AI entry under **Settings ▸ AI**.
3. Set **Filter Countries** if you want to restrict to specific countries.
4. (Optional) Check **Dry-Run** to preview without saving.
5. In the **Enrichment** sub-tab, click **Run** next to the desired task:
   - Start with **Website Finder** if websites are missing
   - Then **CEO Extractor / Finder**
   - Then **Email Finder**
   - Finally **Contact Form Finder**
6. Watch the progress bar and log area.
7. Click **Stop** at any time to pause enrichment.
8. Switch to **Validators** sub-tab and run **Junk Website Validator** to clean up bad domains.

```
📷  SCREENSHOT: Key pool with 2 keys, one active one cooling
    [ insert screenshot here ]
```
```
📷  SCREENSHOT: Progress bar mid-enrichment
    [ insert screenshot here ]
```

---

### 11.4 Run an Email Campaign

1. Go to **Campaigns → Email** tab.
2. **Step 1:** Select filters and click **Load**. Confirm the "Loaded: N" count.
3. **Step 2:** Set delay (e.g., 60 s), adjust cutoff days if needed, optionally enable Auto-Stop.
4. Click **💾 Save Settings**.
5. Click **📅 Schedule**, pick date and time window, confirm.
   - The run appears in the **Scheduled** tab and starts when its window opens.
6. Once started, monitor in **Active** tab — Pause / Resume / Stop as needed.
7. When done, check **Dashboard** for success rate and **Tracking → Email** for individual records.

```
📷  SCREENSHOT: Campaigns → Email, filter loaded
    [ insert screenshot here ]
```
```
📷  SCREENSHOT: Active tab with running email card
    [ insert screenshot here ]
```

---

### 11.5 Run a Followup Campaign

Use this 7–14 days after the first email wave.

1. Go to **Campaigns → Followup** tab.
2. Click **Check Replies** — wait for the IMAP scan to finish.
   - Companies that replied are automatically marked `in_process` and excluded from followup.
   - When a scheduled followup becomes due it first checks whether the firm's reply mailbox is set up. If not, nothing is sent: status "failed ⚠" (reason in the tooltip) plus a warning. Start it with **Reschedule** once set up.
   - Scheduled followups check the mailbox themselves before sending. If the check fails, nothing is sent and the followup is marked failed — fix the IMAP settings and start it again via **Reschedule**. A stopped followup is marked failed too, so Reschedule can finish it.
3. Set **Days since first contact** (default 7).
4. Click **Refresh** — review the table of companies ready for followup.
5. Click **Send Followup**.
6. Monitor in **Active** tab.

```
📷  SCREENSHOT: Followup tab after IMAP check with stats box
    [ insert screenshot here ]
```

---

### 11.6 Run a Contact Forms Campaign

1. Go to **Campaigns → Forms** tab.
2. **Step 1:** Filter and click **Load**. Check the DB stats label (shows form-grade breakdown).
3. **Step 2:** Set delay and cutoffs.
4. Choose **▶ Start** (normal) or **⚡ Fast Send** (shorter delays).
5. Monitor in **Active** tab.

> Forms are submitted using a headless browser. Headless mode can be toggled in `config.json` under `[contact_forms]` → `headless_mode`.

```
📷  SCREENSHOT: Forms tab with grade breakdown visible
    [ insert screenshot here ]
```

---

### 11.7 Filter and Load Companies

The **Filter Widget** appears in both Email and Forms campaign tabs. It works the same way in both:

| Filter | Description |
|---|---|
| **Country** | ISO country code (DE, AT, CH, …). Leave blank for all |
| **City** | Partial match (e.g., "Berlin" matches "Berlin Mitte") |
| **Industry** | Sector keyword |
| **Company Size** | Small / Medium / Large |
| **Limit** | Hard cap on the number of companies loaded |

Click **Load** — the system queries the database and applies internal exclusions:
- Companies already contacted within the cutoff window
- Companies with `junk_website = true`
- Companies without a valid email address (email campaigns)
- Companies without a detected contact form (forms campaigns)

The count label updates to `Loaded: N` after the query.

---

## 12. Configuration Reference

The app stores all settings in `config.json` in the application directory.

| Section | Key | Description |
|---|---|---|
| `[company]` | `app_title` | Window title per profile |
| `[database]` | `postgres_*` | PostgreSQL connection fields |
| `[campaign]` | `delay_between_emails` | Seconds between sends |
| `[campaign]` | `letter_1_days_before` | Cutoff days for Letter 1 |
| `[campaign]` | `letter_2_days_before` | Cutoff days for Letter 2 |
| `[campaign]` | `email_subject` | Email subject line |
| `[campaign]` | `terminlink` | Appointment scheduling URL |
| `[contact_forms]` | `delay_between_forms` | Seconds between form submits |
| `[contact_forms]` | `headless_mode` | `true`/`false` |
| `[contact_forms]` | `parallel_submissions` | Number of parallel form workers |
| `[test_mode]` | `enabled` | `true`/`false` |
| `[test_mode]` | `test_email` | Recipient for all test sends |
| `[llm]` | `entries` | The AI entries in order: provider, API key, model, label |
| `[gemini]` | `model` | Model name (default `gemini-3.1-flash-lite`) |
| `[smtp]` | `host` | Outgoing mail server |
| `[smtp]` | `port` | SMTP port (587 / 465) |
| `[smtp]` | `user` | Email login |
| `[smtp]` | `password` | Email password |
| `[smtp]` | `from_email` | From address |
| `[smtp]` | `from_name` | From display name |
| `[ui]` | `language` | `en` or `de` |

> **Never share `config.json`** — it contains SMTP passwords and API keys in plain text.

---

*Document version: 2026-03-31 — insert screenshots at all ````
📷  SCREENSHOT: ...
    [ insert screenshot here ]
```` markers.*
