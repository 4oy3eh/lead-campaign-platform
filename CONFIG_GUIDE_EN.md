# Configuration Guide — config.json

This file contains all the settings for the application: email account, sending schedule, database, AI, and more.

> **Important:** Restart the application after making any changes for them to take effect.
> Most settings (SMTP, sender info, terminlink, subject) can be changed directly in the app's **Company** tab without editing this file.
> Save the file as UTF-8. A setting that is missing or `null` uses its default. If the file is damaged or a value has the wrong type, the app says where when it starts.

---

## 📧 Section `smtp` — Email Account for Sending

This is the email account the application will use to send emails to companies.

| Setting | What it means | Example |
|---|---|---|
| `host` | Mail server address. | `smtp.strato.de` |
| `port` | Port for sending. `587` = STARTTLS, `465` = SSL. | `587` |
| `imap_port` | Port for checking replies (IMAP SSL). Do not change. | `993` |
| `user` | Email login (usually the email address itself). | `your@email.com` |
| `password` | App password or email password. | |
| `from_email` | The address recipients see in the "From" field. | `your@email.com` |
| `from_name` | The sender name recipients see. | `Your Name` |

> **Note:** For Gmail, generate an App Password under Security → 2-Step Verification → App Passwords. For other providers, use your regular email password.

---

## 📥 Section `mail` — Mailbox for Replies

| Setting | What it means | Default |
|---|---|---|
| `imap_host` / `imap_user` / `imap_password` | Mailbox the **replies** of all firms arrive in. Empty = each firm's own mailbox. A firm's own reply mailbox (**Company** tab) takes precedence. | |
| `watch_enabled` | `true` = check the mailbox for replies regularly. | `true` |
| `watch_interval_minutes` | Minutes between two checks. | `15` |

---

## 📅 Section `campaign` — Sending Schedule and Rules

| Setting | What it means | Default |
|---|---|---|
| `delay_between_emails` | Pause between two consecutive emails (seconds). | `120` |
| `letter_1_days_before` | Days before today the first letter was dated. | `14` |
| `letter_2_days_before` | Days before today the second letter was dated. | `7` |
| `followup_reminder_days` | After how many days to send a followup. | `7` |
| `email_subject` | Subject line for outgoing emails. | `Zusammenarbeit und...` |
| `terminlink` | Calendly or booking link inserted into templates. | `https://calendly.com/...` |

---

## 🗄️ Section `database` — Database

The PostgreSQL database stores all company data, sending history, and more.
PostgreSQL is the only supported database; older `type` and `sqlite_path`
entries are removed automatically on start.

| Setting | What it means | Current value |
|---|---|---|
| `postgres_host` | Address of the PostgreSQL server. `localhost` means it's on the same computer. | `localhost` |
| `postgres_port` | Technical port for PostgreSQL. Do not change. | `5432` |
| `postgres_database` | Name of the database. | `lead_campaign` |
| `postgres_user` | Database login username. | `postgres` |
| `postgres_password` | Database password. | |

> **Tip:** If the application runs on the same computer as the database, `postgres_host` should be `localhost`. If the database is on another machine, enter its IP address.

---

## 📁 Section `output` — File Storage Folders

These paths tell the application where to save its output files.

| Setting | What it means | Current value |
|---|---|---|
| `pdf_directory` | Folder to save generated PDF letters. | `data/pdfs` |

> Folders are created automatically. These paths generally do not need to be changed.

---

## 🧪 Section `test_mode` — Test Mode

**Very important!** When test mode is on, all emails go to the test address below — not to real companies. Use this to verify everything works correctly before going live.

| Setting | What it means | Current value |
|---|---|---|
| `enabled` | `true` = test mode on, `false` = live mode. | ⚠️ Default: `true` |
| `test_email` | Address that receives all emails in test mode. | |

> ⚠️ Always start with test mode **on** (`true`). Switch to `false` only when ready for the real campaign.

---

## 🤖 Sections `llm` and `gemini` — Artificial Intelligence

The app uses an AI (Google Gemini, OpenAI or Anthropic Claude) to personalize each email for the recipient company. The entries are edited under Settings ▸ AI.

| Setting | What it means | Current value |
|---|---|---|
| `llm.entries` | Ordered list of AI entries: `provider` (`gemini`, `openai`, `claude`), `api_key` (secret, keep private!), `model`, `label`. The AI always uses the first entry and the next one on a limit or an outage. The old `gemini.api_key`, `gemini.api_keys` and `gemini.model` are moved here once on the first start. | empty |
| `llm.timeout` | Seconds to wait for an AI response. | `60` |
| `gemini.prompt_file` | File with AI instructions. | `prompts/ki_personalization.txt` |

---

## 📝 Section `contact_forms` — Filling Out Web Contact Forms

In addition to email, the app can fill in contact forms directly on company websites.

| Setting | What it means | Default |
|---|---|---|
| `delay_between_forms` | Pause between form submissions (seconds). | `120` |
| `request_timeout` | Seconds to wait for a website to respond. | `30` |

**Sender details** filled into contact forms (also editable in the Company tab):

| Setting | What it means |
|---|---|
| `name` | Sender's full name |
| `email` | Sender's email address |
| `phone` | Sender's phone number |
| `company` | Sender's company name |
| `website` | Sender's company website |

---

## 🌐 Section `ui` — Application Language

| Setting | What it means | Options |
|---|---|---|
| `language` | Display language of the app. | `en` (English), `de` (German) or `null` (the language of Windows, default) |

---

## ⚙️ Setting `first_run_completed`

A technical flag. The app sets this to `true` after the initial setup is complete so that the setup wizard does not appear again. Do not change manually.

---

## Most Common Changes

1. **Start the real campaign** → `test_mode.enabled`: `true` → `false`
2. **Change the sending email account** → use the **Company** tab, or edit `smtp` section: `user`, `password`, `from_email`, `from_name`
3. **Update sender details in contact forms** → use the **Company** tab, or edit `contact_forms.sender`
4. **Adjust email timing** → `campaign`: `letter_1_days_before`, `letter_2_days_before`
5. **Change the app language** → `ui.language`: `en` or `de`
