# Konfigurationsanleitung — config.json

Diese Datei enthält alle Einstellungen der Anwendung: E-Mail-Konto, Versandplanung, Datenbank, KI und mehr.

> **Wichtig:** Starten Sie die Anwendung nach jeder Änderung neu, damit die Einstellungen übernommen werden.
> Die meisten Einstellungen (SMTP, Absenderdaten, Terminlink, Betreff) können direkt im **Unternehmen**-Tab der App geändert werden, ohne diese Datei zu bearbeiten.
> Speichern Sie die Datei als UTF-8. Fehlt eine Einstellung oder steht dort `null`, gilt der Standardwert. Ist die Datei beschädigt oder hat ein Wert den falschen Typ, nennt die App beim Start die Stelle.

---

## 📧 Abschnitt `smtp` — E-Mail-Konto für den Versand

Hier wird das E-Mail-Konto eingerichtet, **von dem** die Anwendung E-Mails an Unternehmen sendet.

| Einstellung | Bedeutung | Beispiel |
|---|---|---|
| `host` | Adresse des Mailservers. | `smtp.strato.de` |
| `port` | Port für den Versand. `587` = STARTTLS, `465` = SSL. | `587` |
| `imap_port` | Port für den E-Mail-Empfang (IMAP SSL). Nicht ändern. | `993` |
| `user` | E-Mail-Anmeldename (in der Regel die E-Mail-Adresse selbst). | `ihre@email.de` |
| `password` | App-Passwort oder E-Mail-Passwort. | |
| `from_email` | Die E-Mail-Adresse, die der Empfänger im Feld „Von" sieht. | `ihre@email.de` |
| `from_name` | Der Name des Absenders, den der Empfänger sieht. | `Ihr Name` |

> **Hinweis:** Bei Gmail muss ein App-Passwort erstellt werden: Sicherheit → Bestätigung in zwei Schritten → App-Passwörter. Bei anderen Anbietern verwenden Sie Ihr normales E-Mail-Passwort.

---

## 📥 Abschnitt `mail` — Postfach für Antworten

| Einstellung | Bedeutung | Standard |
|---|---|---|
| `imap_host` / `imap_user` / `imap_password` | Postfach, in dem die **Antworten** aller Firmen ankommen. Leer = das eigene Postfach jeder Firma. Ein eigenes Antwort-Postfach der Firma (**Unternehmen**-Tab) hat Vorrang. | |
| `watch_enabled` | `true` = das Postfach regelmäßig auf Antworten prüfen. | `true` |
| `watch_interval_minutes` | Minuten zwischen zwei Prüfungen. | `15` |

---

## 📅 Abschnitt `campaign` — Versandplan und Regeln

| Einstellung | Bedeutung | Standard |
|---|---|---|
| `delay_between_emails` | Pause zwischen zwei aufeinanderfolgenden E-Mails (Sekunden). | `120` |
| `letter_1_days_before` | Vor wie vielen Tagen das erste Schreiben datiert wurde. | `14` |
| `letter_2_days_before` | Vor wie vielen Tagen das zweite Schreiben datiert wurde. | `7` |
| `followup_reminder_days` | Nach wie vielen Tagen eine Erinnerung versandt wird. | `7` |
| `email_subject` | Betreffzeile der ausgehenden E-Mails. | `Zusammenarbeit und...` |
| `terminlink` | Calendly- oder Buchungslink, der in Vorlagen eingefügt wird. | `https://calendly.com/...` |

---

## 🗄️ Abschnitt `database` — Datenbank

In der PostgreSQL-Datenbank werden alle Unternehmensdaten, der Versandverlauf und weitere Informationen gespeichert.
PostgreSQL ist die einzige unterstützte Datenbank; ältere Einträge `type` und
`sqlite_path` entfernt die App beim Start automatisch.

| Einstellung | Bedeutung | Standard |
|---|---|---|
| `postgres_host` | Adresse des PostgreSQL-Servers. `localhost` = auf diesem Computer. | `localhost` |
| `postgres_port` | Technischer Port für PostgreSQL. Nicht ändern. | `5432` |
| `postgres_database` | Name der Datenbank. | `lead_campaign` |
| `postgres_user` | Anmeldename für die Datenbank. | `postgres` |
| `postgres_password` | Passwort für die Datenbank. | |

> **Tipp:** Wenn die Anwendung auf demselben Computer wie die Datenbank läuft, bleibt `postgres_host` auf `localhost`. Befindet sich die Datenbank auf einem anderen Gerät, tragen Sie dessen IP-Adresse ein.

---

## 📁 Abschnitt `output` — Speicherorte für Dateien

Hier wird angegeben, wo die Anwendung erstellte Dateien ablegt.

| Einstellung | Bedeutung | Standard |
|---|---|---|
| `pdf_directory` | Ordner zum Speichern der erstellten PDF-Briefe. | `data/pdfs` |

> Die Ordner werden automatisch erstellt. Diese Pfade müssen in der Regel nicht geändert werden.

---

## 🧪 Abschnitt `test_mode` — Testmodus

**Sehr wichtig!** Im Testmodus werden alle E-Mails an die unten angegebene Testadresse geschickt — nicht an echte Unternehmen. Nutzen Sie dies, um vor dem Live-Start zu prüfen, ob alles korrekt funktioniert.

| Einstellung | Bedeutung | Standard |
|---|---|---|
| `enabled` | `true` = Testmodus aktiv, `false` = Live-Betrieb. | ⚠️ Standard: `true` |
| `test_email` | Die Adresse, an die alle E-Mails im Testmodus geschickt werden. | |

> ⚠️ Starten Sie immer mit aktiviertem Testmodus (`true`). Wechseln Sie erst auf `false`, wenn Sie bereit für die echte Kampagne sind.

---

## 🤖 Abschnitte `llm` und `gemini` — Künstliche Intelligenz

Die Anwendung nutzt eine KI (Google Gemini, OpenAI oder Anthropic Claude), um jede E-Mail individuell auf das jeweilige Unternehmen zuzuschneiden. Die Einträge werden unter „Einstellungen ▸ KI“ gepflegt.

| Einstellung | Bedeutung | Standard |
|---|---|---|
| `llm.entries` | Geordnete Liste der KI-Einträge: `provider` (`gemini`, `openai`, `claude`), `api_key` (geheim, niemals weitergeben!), `model`, `label`. Die KI nutzt immer den ersten Eintrag, bei Limit oder Störung den nächsten. Die alten Felder `gemini.api_key`, `gemini.api_keys` und `gemini.model` werden beim ersten Start einmal hierher übernommen. | leer |
| `llm.timeout` | Wie viele Sekunden auf eine Antwort der KI gewartet wird. | `60` |
| `gemini.prompt_file` | Datei mit den Anweisungen für die KI. | `prompts/ki_personalization.txt` |

---

## 📝 Abschnitt `contact_forms` — Ausfüllen von Kontaktformularen

Neben dem E-Mail-Versand kann die Anwendung auch Kontaktformulare direkt auf Unternehmenswebseiten ausfüllen.

| Einstellung | Bedeutung | Standard |
|---|---|---|
| `delay_between_forms` | Pause zwischen zwei ausgefüllten Formularen (Sekunden). | `120` |
| `request_timeout` | Wie viele Sekunden auf eine Antwort der Webseite gewartet wird. | `30` |

**Absenderdaten** (werden in Kontaktformulare eingetragen, auch im Unternehmen-Tab bearbeitbar):

| Einstellung | Bedeutung |
|---|---|
| `name` | Vollständiger Name des Absenders |
| `email` | E-Mail-Adresse des Absenders |
| `phone` | Telefonnummer des Absenders |
| `company` | Name des Unternehmens des Absenders |
| `website` | Webseite des Unternehmens des Absenders |

---

## 🌐 Abschnitt `ui` — Sprache der Anwendung

| Einstellung | Bedeutung | Mögliche Werte |
|---|---|---|
| `language` | Anzeigesprache der Anwendung. | `en` (Englisch), `de` (Deutsch) oder `null` (Sprache von Windows, Standard) |

---

## ⚙️ Einstellung `first_run_completed`

Technisches Flag. Die Anwendung setzt diesen Wert nach dem ersten erfolgreichen Start auf `true`, damit der Einrichtungsassistent nicht erneut erscheint. Bitte nicht manuell ändern.

---

## Die häufigsten Änderungen

1. **Echte Kampagne starten** → `test_mode.enabled`: `true` → `false`
2. **Absender-E-Mail-Konto ändern** → **Unternehmen**-Tab nutzen oder Abschnitt `smtp`: `user`, `password`, `from_email`, `from_name`
3. **Absenderdaten in Kontaktformularen aktualisieren** → **Unternehmen**-Tab nutzen oder `contact_forms.sender`
4. **Zeitliche Abstände der E-Mails anpassen** → `campaign`: `letter_1_days_before`, `letter_2_days_before`
5. **Sprache der Anwendung ändern** → `ui.language`: `en` oder `de`
