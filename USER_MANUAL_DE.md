# Lead Campaign Platform — Benutzerhandbuch (DE)
---

## Inhaltsverzeichnis

1. [Überblick](#1-überblick)
2. [Hauptfenster-Layout](#2-hauptfenster-layout)
3. [Dashboard-Tab](#3-dashboard-tab)
4. [Kampagnen-Tab](#4-kampagnen-tab)
   - 4.1 [E-Mail-Kampagne](#41-e-mail-kampagne)
   - 4.2 [Followup-Kampagne](#42-followup-kampagne)
   - 4.3 [Kontaktformular-Kampagne](#43-kontaktformular-kampagne)
5. [Aktiv-Tab — Kampagnen-Monitor](#5-aktiv-tab--kampagnen-monitor)
6. [Tracking-Tab](#6-tracking-tab)
7. [Unternehmen-Tab — Profile, Einstellungen & Vorlagen](#7-unternehmen-tab--profile-einstellungen--vorlagen)
   - 7.1 [Einstellungen-Unterreiter](#71-einstellungen-unterreiter)
   - 7.2 [E-Mail & Briefe-Unterreiter](#72-e-mail--briefe-unterreiter)
   - 7.3 [Kontaktformulare-Unterreiter](#73-kontaktformulare-unterreiter)
8. [Einstellungen-Tab](#8-einstellungen-tab)
9. [Protokoll-Tab](#9-protokoll-tab)
10. [DB-Tools-Fenster](#10-db-tools-fenster)
11. [Arbeitsabläufe (Schritt für Schritt)](#11-arbeitsabläufe-schritt-für-schritt)
    - 11.1 [Neues Profil (Unternehmen) erstellen](#111-neues-profil-unternehmen-erstellen)
    - 11.2 [Neues Land hinzufügen / Unternehmen importieren](#112-neues-land-hinzufügen--unternehmen-importieren)
    - 11.3 [Unternehmensdaten anreichern](#113-unternehmensdaten-anreichern)
    - 11.4 [E-Mail-Kampagne starten](#114-e-mail-kampagne-starten)
    - 11.5 [Followup-Kampagne starten](#115-followup-kampagne-starten)
    - 11.6 [Kontaktformular-Kampagne starten](#116-kontaktformular-kampagne-starten)
    - 11.7 [Unternehmen filtern und laden](#117-unternehmen-filtern-und-laden)
12. [Konfigurationsreferenz](#12-konfigurationsreferenz)

---

## 1. Überblick

Lead Campaign Platform ist ein Kampagnenverwaltungstool zum Versenden personalisierter Outreach-E-Mails und Kontaktformular-Einreichungen an potenzielle Leads. Die App unterstützt mehrere Unternehmensprofile, KI-gestützte Personalisierung (Gemini) und speichert ihre Daten auf einem PostgreSQL-Datenbankserver.

**Wichtige Begriffe:**

| Begriff | Bedeutung |
|---|---|
| **Profil** | Ein logisches „Absenderunternehmen" mit eigenem Branding, SMTP, Vorlagen und Kampagnenhistorie |
| **Brief 1 / 2** | Erster Kontakt vs. Followup (zweite Kontaktaufnahme) |
| **Testmodus** | Alle Versendungen gehen nur an eine Testadresse statt an echte Leads |
| **Junk-Website** | Eine vom Junk-Validator als ungültig/Spam markierte Website |

---

## 2. Hauptfenster-Layout


![alt text](https://i.imgur.com/H5k1QTk.png)


Das Hauptfenster besteht aus drei Bereichen:

### Kopfzeile
| Element | Beschreibung |
|---|---|
| **App-Titel** | Zeigt den Namen des aktiven Profils (editierbar im Unternehmen-Tab) |
| **👤 Profilname** | Zeigt das aktuell aktive Profil (grüne Schrift) |
| **Sprachauswahl** | Dropdown zum Wechsel der Sprache (DE / EN). Tritt sofort in Kraft |
| **🔧 DB Tools** | Öffnet das schwebende DB-Tools-Fenster für Anreicherungs- und Validierungsaufgaben |

### Tab-Leiste (7 Tabs)
Die Tabs sind oben angeheftet und passen sich der Fensterbreite an.

| Tab | Symbol | Zweck |
|---|---|---|
| Dashboard | 📊 | Echtzeit-Kampagnenstatistiken |
| Kampagnen | 📤 | Unternehmen laden und Kampagnen starten |
| Tracking | 📊 | Verlauf aller gesendeten E-Mails und Formulare |
| Aktiv | 🔄 | Live-Überwachung und Steuerung laufender Kampagnen |
| Einstellungen | ⚙️ | Datenbankverbindung, Testmodus |
| Unternehmen | 🏢 | Profile, SMTP, PDF, Gemini-Einstellungen und Vorlagen-Editoren |
| Protokoll | 📋 | Echtzeit-Anwendungsprotokoll |

### Statusleiste
Unterer Streifen. Zeigt die aktuelle Aktion, Fehler oder „Bereit" im Leerlauf.

---

## 3. Dashboard-Tab

![alt text](https://i.imgur.com/qZqDate.png)

Aktualisiert sich alle 30 Sekunden automatisch. Zeigt die heutige Aktivität auf einen Blick.

### Statistikkarten

| Karte | Was sie anzeigt |
|---|---|
| **📧 Heute gesendet** | In den letzten 24 Stunden gesendete E-Mails |
| **✅ Erfolgsrate** | Anteil erfolgreicher Versendungen in Prozent |
| **💬 Aktive Kampagnen** | Anzahl aktuell laufender Kampagnen |
| **📨 Gesamt gesendet** | Kumulierter Gesamtzähler aller E-Mails |
| **📝 Formulare gesendet** | Heute eingereichte Kontaktformulare |

### Fehlgeschlagene Elemente (als Tabs)

- **📧 E-Mail** — Tabelle mit heutigen E-Mail-Fehlversuchen: Uhrzeit · Unternehmen · Stadt · Adresse · Fehlermeldung
- **📝 Formulare** — Tabelle mit heutigen fehlgeschlagenen Formular-Einreichungen: Uhrzeit · Unternehmen · Stadt · Website · Fehlermeldung

Beide zeigen „✅ Heute keine Fehler", wenn alles sauber ist.

### Schaltflächen

| Schaltfläche | Aktion |
|---|---|
| **🔄 Aktualisieren** | Manuelle Neuladung aus der Datenbank |

---

## 4. Kampagnen-Tab

![alt text](https://i.imgur.com/hWZqkSr.png)

Ein Container mit drei unabhängigen Sub-Tabs. Den Kampagnentyp über die Sub-Tab-Leiste oben auswählen.

---

### 4.1 E-Mail-Kampagne


Sendet personalisierte E-Mails von Ihrem SMTP-Konto an geladene Unternehmen.

#### Schritt 1 — Unternehmen laden

Mit dem **Filter-Widget** die Zielgruppe eingrenzen:

| Steuerelement | Beschreibung |
|---|---|
| **Land** | Nach Land filtern (z. B. DE, AT, CH) |
| **Stadt / Region** | Optionale Stadt oder Postleitzahlbereich |
| **Branche** | Auf einen bestimmten Sektor beschränken |
| **Unternehmensgröße** | Nach Mitarbeiterzahl filtern |
| **Limit** | Maximale Anzahl zu ladender Unternehmen |
| Schaltfläche **Laden** | Führt die Datenbankabfrage aus — zeigt danach „Geladen: N" |

> **Tipp:** Das System überspringt automatisch Unternehmen, die bereits innerhalb des konfigurierten Zeitfensters kontaktiert wurden.

#### Schritt 2 — Versandkonfiguration

| Steuerelement | Beschreibung |
|---|---|
| **Verzögerung zwischen E-Mails** | Wartezeit zwischen Versendungen (30 – 600 s). Verhindert Spam-Erkennung |
| **Brief 1 Stichtag (Tage)** | Brief 1 nur an Unternehmen senden, deren Erstkontakt mehr als N Tage zurückliegt. Zeigt das resultierende Datum inline (z. B. „→ 25.03.2026") |
| **Brief 2 Stichtag (Tage)** | Gleiche Logik für zweite Briefe |
| **Auto-Stop**-Checkbox | Wenn aktiviert, stoppt die Kampagne automatisch zur eingestellten Uhrzeit |
| **Auto-Stop-Zeit** | Uhrzeitauswahl (HH:MM). Nach Auslösen zeigt es „⏹ Auto-Stop heute ausgelöst" |
| **💾 Einstellungen speichern** | Speichert Verzögerungen und Stichtage in `config.json` |
| **📅 Planen** | Öffnet den Planen-Dialog — reserviert die geladenen Unternehmen und legt den Lauf im **Geplant**-Tab an. Es gibt keine Sofortstart-Schaltfläche: jeder Lauf wird geplant und ist damit unter **Geplant** nachvollziehbar |
| **👁 Vorschau** | Zeigt E-Mail 1 + PDF + Anhänge für ein Unternehmen |

> **Hinweis:** Während eine Kampagne läuft, ist die Planen-Schaltfläche deaktiviert und zeigt „Kampagne läuft — im Aktiv-Tab verwalten".

---

### 4.2 Followup-Kampagne

![alt text](https://i.imgur.com/dLDfr2B.png)

Prüft den Posteingang auf Antworten und sendet dann einen zweiten Brief an Nicht-Antworter.

#### Schritt 1 — Antworten prüfen (IMAP)

| Steuerelement | Beschreibung |
|---|---|
| Vorabprüfung | **Antworten prüfen** und **Followup senden** prüfen als Allererstes, ob ein Antwort-Postfach eingerichtet ist. Wenn nicht, startet nichts und ein Hinweis sagt, was auszufüllen ist (Firmen-Tab oder Excel-Spalten `smtp.imap_user` / `smtp.imap_password`) |
| **Antworten prüfen** | Verbindet sich mit dem Antwort-Postfach (IMAP-Einstellungen der Firma) und durchsucht **alle Ordner** — auch Unterordner und Papierkorb — auf Antworten. Nachrichten werden dabei nicht als gelesen markiert; eigene Kopien (Stilles BCC, Gesendet) und Abwesenheitsnotizen zählen nicht als Antwort |
| Fortschrittsbalken | Zeigt den Scan-Fortschritt |
| Statustext | Live-Rückmeldung („Prüfe 500 E-Mails…") |
| Statistikfeld (blau) | Nach dem Scan: Anzahl neuer Antworten, aktualisierte Unternehmen |

#### Schritt 2 — Unternehmen laden

| Steuerelement | Beschreibung |
|---|---|
| **Tage seit Erstkontakt** | Lädt Unternehmen mit Status `sent_1` und Erstkontakt > N Tage |
| **Aktualisieren** | Lädt die Liste. Nur nach abgeschlossenem IMAP-Check aktiv |
| Anzahl-Label | „X Unternehmen bereit für Followup" |

#### Schritt 3 — Tabelle prüfen

Spalten: **Unternehmen · E-Mail · Status · Briefdatum · Notizen**

Die Tabelle ist deaktiviert, bis „Aktualisieren" geklickt wird.

#### Schritt 4 — Versand

| Schaltfläche | Aktion |
|---|---|
| **Followup senden** (grün) | Prüft zuerst erneut das Postfach auf Antworten der ausgewählten Firmen, dann sendet Vorlage `email_2.txt` (E-Mail-Thread bleibt erhalten). Firmen, die inzwischen geantwortet haben, werden übersprungen („Geantwortet — übersprungen"). Kann das Postfach nicht geprüft werden, wird **nichts** gesendet |
| Fortschrittsbalken | Gesendet / Gesamt |

---

### 4.3 Kontaktformular-Kampagne

![alt text](https://i.imgur.com/l50ulrA.png)

Findet und füllt Kontaktformulare auf Unternehmenswebsites mit einem Headless-Browser.

#### Schritt 1 — Unternehmen laden

Gleiches Filter-Widget wie im E-Mail-Tab. Zusätzliche Informationen unterhalb des Filters:
- Gesamtanzahl Unternehmen mit erkannten Kontaktformularen
- Aufschlüsselung nach Grad (A / B / C)
- Aufschlüsselung nach aktuellem Status

#### Schritt 2 — Versandkonfiguration

Gleiche Steuerelemente wie bei der E-Mail-Kampagne (Verzögerung, Stichtage, Auto-Stop), plus:

| Schaltfläche | Beschreibung |
|---|---|
| **▶ Start** (grün) | Normales Tempo — verwendet konfigurierte Verzögerung |
| **⚡ Schnellversand** (orange) | Kürzere Verzögerungen zwischen Einreichungen |

---

## 5. Aktiv-Tab — Kampagnen-Monitor



Zeigt alle aktuell laufenden Kampagnen als individuelle Karten, eine pro aktivem Profil.

### Kampagnenkarte

![alt text](https://i.imgur.com/GEVmxlP.png)

| Element | Beschreibung |
|---|---|
| **Kopfzeile** | Profilname + Kampagnentyp (z. B. „Default — E-Mail") und Startzeit |
| **Fortschrittsbalken** | „347 / 1000" — proportional gefüllt |
| **✅ Gesendet** | Anzahl erfolgreicher Versendungen |
| **❌ Fehlgeschlagen** | Anzahl Fehler |
| **⏭ Übersprungen** | Anzahl übersprungener Unternehmen (bereits kontaktiert, Junk usw.) |
| **Statustext** | Aktueller Worker-Status (z. B. „Sende an ABC GmbH…") |
| **🕐 Nächste Sendung in MM:SS** | Countdown bis zur nächsten Sendung |
| **⚠️ Rate-Limit: MM:SS** | Erscheint beim Erreichen des SMTP-Rate-Limits (gelb) |

### Steuerungsschaltflächen

| Schaltfläche | Aktion |
|---|---|
| **Pause** | Hält die Kampagne nach der aktuellen Sendung an |
| **Fortsetzen** | Setzt eine pausierte Kampagne fort |
| **Stopp** (rot) | Beendet die Kampagne sofort |

---

## 6. Tracking-Tab

![alt text](https://i.imgur.com/4lfu6Sx.png)

Dauerhafte Protokollierung aller ausgehenden Kommunikation.

### Statistikleiste

`Gesamt: N · ✅ Gesendet: N · ❌ Fehlgeschlagen: N` + Schaltfläche **🔄 Aktualisieren**

### E-Mail-Tracking-Tabelle

Spalten: **Unternehmen · E-Mail · Gesendet am · Status · Fehler**

Statuswerte: `sent_1` (erste E-Mail gesendet), `sent_2` (Followup gesendet), `in_process` (Antwort erhalten — aktives Gespräch), `failed`, `replied`

### Formular-Tracking-Tabelle

Spalten: **Unternehmen · Website · Gesendet am · Status · Fehler**

> Auf **Aktualisieren** klicken, um die neuesten Einträge aus der Datenbank zu laden.

---

## 7. Unternehmen-Tab — Profile, Einstellungen & Vorlagen


Absenderprofile und alle profilspezifischen Einstellungen verwalten. Der Tab enthält drei innere Unterreiter:

| Unterreiter | Inhalt |
|---|---|
| **Einstellungen** | App-Titel, PDF-Blanko, Seitenränder, SMTP, Absenderinfo, Gemini |
| **E-Mail & Briefe** | Vorlagen-Editoren für E-Mail 1, E-Mail 2, Brief 1, Brief 2 |
| **Kontaktformulare** | Vorlagen-Editoren für Formular (Max / Lang / Mittel / Kurz) |

### Profilleiste (oben, immer sichtbar)

![alt text](https://i.imgur.com/RJ4ga2a.png)

| Steuerelement | Aktion |
|---|---|
| **Profil-Dropdown** | Profil auswählen, um zu ihm zu wechseln |
| **➕ Neues Profil** | Öffnet einen Dialog — Namen eingeben, um ein neues Absenderprofil zu erstellen |
| **✏️ Umbenennen** | Benennt das aktuell gewählte Profil um |
| **🗑 Löschen** | Löscht ein gewähltes Profil (mit Bestätigungsdialog) |

> Jedes Profil ist vollständig unabhängig: eigene Vorlagen, SMTP-Zugangsdaten, PDF-Blanko-Seiten, Gemini-API-Schlüssel und Kampagnenhistorie.

---

### 7.1 Einstellungen-Unterreiter

![alt text](https://i.imgur.com/M9XuXR4.png)

#### App-Titel

Freitextfeld — legt den Fenstertitel und die Kopfzeile für dieses Profil fest.
Auf **💾 Speichern** klicken, um zu übernehmen.

#### PDF-Blanko-Vorlagen

| Feld | Zweck |
|---|---|
| **Seite-1-Vorlage** | PDF-Blanko für die erste Seite generierter Briefe |
| **Seite-2+-Vorlage** | PDF-Blanko für Folgeseiten |

Auf **📁 Durchsuchen** klicken, um eine PDF-Datei auszuwählen.

#### PDF-Seitenränder (mm)

Sechs Zahleneingaben:

| Feld | Standard | Beschreibung |
|---|---|---|
| **Links** | 25 mm | Linker Rand auf allen Seiten |
| **Rechts** | 20 mm | Rechter Rand auf allen Seiten |
| **Oben S.1** | 50 mm | Oberer Rand auf Seite 1 (Platz für Briefkopf) |
| **Oben S.2+** | 25 mm | Oberer Rand auf Seite 2 und folgende |
| **Unten** | 28 mm | Unterer Rand auf allen Seiten |
| **Adressabstand** | 28 mm | Abstand zwischen Briefkopfbereich und Adressblock |

| Schaltfläche | Aktion |
|---|---|
| **👁 Vorschau** | Öffnet einen Live-Vorschau-Dialog — aktualisiert sich beim Verstellen der Felder |
| **💾 Speichern** | Speichert die Ränder im Profil |

#### SMTP-Konfiguration

| Feld | Beschreibung |
|---|---|
| **Host** | Ausgehender Mailserver (z. B. `smtp.gmail.com`) |
| **Port** | Normalerweise 587 (STARTTLS) oder 465 (SSL) |
| **Benutzername** | E-Mail-Konto-Login |
| **Passwort** | E-Mail-Konto-Passwort |
| **Absender-E-Mail** | Adresse im „Von:"-Header |
| **Absendername** | Anzeigename im „Von:"-Header |
| **IMAP-Server / -Benutzer / -Passwort (Antworten)** | Postfach, in dem die Antworten der Empfänger ankommen — das Postfach der Absender-E-Mail. Leer = dieselben Zugangsdaten wie SMTP. **Ausfüllen, wenn über ein gemeinsames Versandkonto gesendet wird**: sonst wird das falsche Postfach geprüft, Antworten werden nicht erkannt und Follow-ups gehen auch an Firmen, die schon geantwortet haben |
| Hinweis unter den IMAP-Feldern | „⚠ Antwort-Postfach nicht eingerichtet“ — sichtbar, solange die Firma keine Follow-ups senden kann; verschwindet, sobald die Felder passen. Im **Profil-Manager** zeigt die Spalte **Antworten** (✓/⚠) dasselbe für alle Firmen auf einen Blick |
| **🔍 IMAP testen** | Meldet sich am Antwort-Postfach an und zeigt, welches Postfach geprüft wird; warnt, wenn es nicht das der Absender-E-Mail ist oder komplett leer ist. **In beiden Fällen werden für die Firma keine Follow-ups gesendet**, bis die IMAP-Felder ausgefüllt sind (das Versandkonto dort einzutragen bestätigt es — nur sinnvoll, wenn Antworten dorthin weitergeleitet werden) |
| **E-Mail-Betreff** | Betreffzeile für alle ausgehenden E-Mails |
| **Terminlink** | URL zur Terminbuchung — wird über Platzhalter `{terminlink}` in Vorlagen eingefügt |
| **🔍 Verbindung testen** | Überprüft die Zugangsdaten mit einer Live-SMTP-Verbindung |
| **💾 Speichern** | Speichert alle SMTP-Einstellungen |

#### Absenderinfo (Kontaktformulare)

Identität, die beim Einreichen von Kontaktformularen angezeigt wird:

| Feld | Beschreibung |
|---|---|
| **Name** | Vollständiger Name für Formular-Einreichungen |
| **E-Mail** | Antwort-E-Mail-Adresse |
| **Telefon** | Telefonnummer (wird in Formularfeldern verwendet) |
| **Unternehmen** | Unternehmensname für Formular-Einreichungen |
| **Website** | URL Ihrer Unternehmenswebsite |

Auf **💾 Speichern** klicken, um zu übernehmen.

#### Gemini KI

| Feld | Beschreibung |
|---|---|
| **API-Schlüssel** | Gemini-API-Schlüssel für KI-Personalisierung (pro Profil gespeichert, standardmäßig verborgen) |

Auf **💾 Speichern** klicken, um den Schlüssel zu speichern.

---

### 7.1.1 Kampagnen-Modus (Webseite oder nur E-Mail)

Direkt unter dem App-Titel steht, mit welcher Art von Firmen dieses Profil
arbeitet. Die Einstellung gilt pro Profil und wirkt auf die ganze Kette.

| Modus | Bedeutung |
|---|---|
| **Firmen mit Webseite (normal)** | Voreinstellung, unverändertes Verhalten: eine Firma braucht eine Webseite, KI-Text wird erzeugt, Kontaktformulare und Anreicherung stehen zur Verfügung |
| **Nur E-Mail-Adressen (ohne KI-Text)** | Reiner E-Mail-Versand: die Webseite ist keine Bedingung mehr, es wird **kein KI-Text** erzeugt und **keine Kontaktformulare** abgeschickt |

Im Modus „nur E-Mail" gilt:

- In der Kampagne erscheinen zusätzlich alle Firmen **ohne** Webseite. Firmen
  mit Webseite bleiben ebenfalls dabei — die Bedingung entfällt nur.
- Das Häkchen „Kontaktformulare mitsenden" ist ausgegraut, ebenso der
  Formular-Versand im eigenen Reiter. Ein Kontaktformular ist eine Seite auf
  der Firmenwebseite; ohne Webseite gibt es keines.
- Ist ein Ansprechpartner samt Anrede vorhanden, wird er verwendet, sonst
  „Sehr geehrte Damen und Herren". PDF-Briefe werden wie gewohnt angehängt.
- Die Anreicherung kann für Firmen ohne Webseite **nicht** laufen — sie liest
  die Webseite aus. Nachtragen lässt sich eine Webseite über DB Tools →
  Enrichers → Website Finder.

> **Wichtig — die Vorlagen ändert die App nicht.** Enthält eine Vorlage noch
> `{ki_url_text}`, bleibt an dieser Stelle in jeder Mail eine Lücke, und Sätze
> wie „Wir haben uns Ihre Webseite angeschaut" stimmen dann nicht mehr. Die App
> weist an drei Stellen darauf hin: im Vorlagen-Editor, beim Speichern einer
> solchen Vorlage und im Dialog vor dem Kampagnenstart. Bitte den Platzhalter
> und den Webseiten-Text selbst entfernen.
>
> Solange `email_1` den Platzhalter enthält, zitieren Followups die
> ursprüngliche Mail nicht und hängen deren PDFs nicht erneut an.

Vor dem Start einer Kampagne in diesem Modus zeigt die App außerdem, wie viele
der geladenen Firmen keine Webseite haben, wie viele neutral angeschrieben
werden und wie viele einen Brief ohne Postanschrift bekommen.

---

### 7.2 E-Mail & Briefe-Unterreiter

![alt text](https://i.imgur.com/tXtQRwq.png)

Vier Vorlagen-Editoren — einer pro innerem Tab:

| Tab | Datei | Verwendung |
|---|---|---|
| 📧 E-Mail 1 | `email_1.txt` | Erster Outreach-E-Mail-Text |
| 📧 E-Mail 2 | `email_2.txt` | Followup-E-Mail-Text |
| 📄 Brief 1 | `letter_1.txt` | Erster Brief / PDF-Inhalt |
| 📄 Brief 2 | `letter_2.txt` | Followup-Brief / PDF-Inhalt |

Jeder Tab hat einen Monoschrift-Texteditor, eine **💾 Speichern**-Schaltfläche und eine **Neu laden**-Schaltfläche.

**Verfügbare Platzhalter:**

| Platzhalter | Fügt ein |
|---|---|
| `{firma}` | Unternehmensname |
| `{ceo_name}` | Vollständiger CEO-Name |
| `{anrede_short}` | Kurzanrede mit Nachname (z. B. „Herr Müller"; ohne CEO → „Damen und Herren") |
| `{anrede_line}` | Vollständige Anredezeile (z. B. „Sehr geehrter Herr Müller,") |
| `{strasse}` | Straße |
| `{plz}` | Postleitzahl |
| `{ort}` | Ort / Stadt |
| `{datum_schreiben_1}` | Datum des ersten Briefes |
| `{datum_schreiben_2}` | Datum des zweiten Briefes |
| `{terminlink}` | Link zur Terminbuchung |

---

### 7.3 Kontaktformulare-Unterreiter

![alt text](https://i.imgur.com/JzsoNhJ.png)

Vier Vorlagen-Editoren für Kontaktformular-Texte:

| Tab | Datei | Verwendung |
|---|---|---|
| 📝 Formular (Max) | `contact_max.txt` | Kontaktformular-Text — längste Version |
| 📝 Formular (Lang) | `contact_long.txt` | Kontaktformular-Text — lange Version |
| 📝 Formular (Mittel) | `contact_medium.txt` | Kontaktformular-Text — mittlere Version |
| 📝 Formular (Kurz) | `contact_short.txt` | Kontaktformular-Text — kürzeste Version |

**Verfügbare Platzhalter:** `{firma}`, `{ceo_name}`, `{anrede_short}`, `{anrede_line}`, `{strasse}`, `{plz}`, `{ort}`, `{phone}`, `{website}`

---

## 8. Einstellungen-Tab

![alt text](https://i.imgur.com/0iufSDo.png)

Anwendungsweite technische Einstellungen (nicht profilspezifisch).

### Datenbankkonfiguration

Die App speichert ihre Daten in PostgreSQL. Die Datenbank muss auf dem Server
bereits existieren; ist sie leer, legt die App ihre Tabellen beim ersten Start an.

**Felder:** Host · Port · Datenbankname · Benutzername · Passwort

| Schaltfläche | Aktion |
|---|---|
| **🔍 Verbindung testen** | Validiert die konfigurierte Verbindung (zeigt Erfolg/Fehler-Dialog) |
| **💾 Speichern & Neu verbinden** (blau) | Übernimmt neue Einstellungen und verbindet die App neu |

### Testmodus

| Steuerelement | Beschreibung |
|---|---|
| **Testmodus aktivieren** Checkbox | Wenn AN: ALLE E-Mails und Formulareinreichungen gehen nur an eine Testadresse |
| **Test-E-Mail-Adresse** | Die Adresse, die alle Testnachrichten empfängt |
| **💾 Testmodus speichern** (grün) | Speichert die Einstellung |

> Im Hauptfenster erscheint eine gelbe Warnmeldung, solange der Testmodus aktiv ist.

---

## 9. Protokoll-Tab

![alt text](https://i.imgur.com/kQyvzkJ.png)

Echtzeit-Anwendungsprotokoll.

| Steuerelement | Beschreibung |
|---|---|
| **🔍 Suchfeld** | Filtert angezeigte Zeilen nach Text (Live-Filter) |
| **Löschen** (rot) | Entfernt alle Protokollzeilen aus der Anzeige |
| **Exportieren** (grün) | Speichert aktuelle Protokollzeilen in einer `.txt`-Datei |
| **ALLE / DEBUG / INFO / WARNUNG / FEHLER** | Optionsfelder — nur ausgewählte Protokollebene anzeigen |
| **Auto-Scroll** Checkbox | Wenn aktiviert, scrollt die Anzeige immer zum neuesten Eintrag |

**Farbkodierung:**
- INFO → heller Text
- WARNUNG → gelb
- FEHLER → rot
- DEBUG → gedimmtes Grau

Fußzeile zeigt: `Angezeigt: X / Y Einträge`

---

## 10. DB-Tools-Fenster

![alt text](https://i.imgur.com/H5k1QTk.png)

Wird über die **🔧 DB Tools**-Schaltfläche in der Kopfzeile geöffnet. Schwebt unabhängig — Sie können weiter im Hauptfenster arbeiten.

Fenstertitel: **„🔧 DB Tools — Enrichment & Validators"**

Enthält **6 Tabs:**

---

### 10.1 Anreicherungs-Tab (KI-gestützte Datenanreicherung)

![alt text](https://i.imgur.com/g20tWBM.png)


#### Gemeinsame Steuerelemente (oben im Tab)

| Steuerelement | Beschreibung |
|---|---|
| **Länder filtern** | Mehrfacheingabe-Tag-Feld — Anreicherung auf bestimmte Länder beschränken |
| **Anzahl-Label** | „X Unternehmen bereit zur Anreicherung" |
| **Trockenlauf** Checkbox | Vorschau der Änderungen ohne Speichern in der Datenbank |
| **Neu validieren** Checkbox | Erzwingt Neuverarbeitung bereits angereicherter Datensätze |
| **Fortschrittsbalken** | X / Y bearbeitete Einträge |
| **Protokollbereich** | Echtzeit-Ausgabe der aktuellen Aufgabe |

#### KI-Anbieter und Schlüssel (rechtes oberes Panel)

Zeigt alle KI-Einträge in ihrer Reihenfolge mit Anbieter und Status („bereit“, „wartet noch {seconds} s“, „Tageslimit erreicht …“ usw.). Die Einträge selbst werden nur unter **Einstellungen ▸ KI** angelegt, sortiert und entfernt.

#### Verfügbare Aufgaben

**Validatoren-Sub-Tab:**

| Aufgabe | Was sie tut |
|---|---|
| **Junk-Website-Validator** | Markiert Websites, die als Spam, geparkt oder defekt erscheinen |
| **CEO-Validator (Deutschland)** | KI validiert CEO-Name und Geschlecht für deutsche Unternehmen — mit Konfidenz-Schwellenwert-Schieberegler |

**Anreicherungs-Sub-Tab:**

| Aufgabe | Was sie tut |
|---|---|
| **Kontaktformular-Finder** | Scannt Unternehmenswebsites und markiert solche mit Kontaktformularen |
| **Website-Finder** | Findet fehlende Website-URLs für Unternehmen |
| **CEO-Extraktor (Impressum)** | Scrapet die Impressum-Seite nach CEO-Name und Titel |
| **CEO-Finder (andere Länder)** | Durchsucht `/team`, `/about`, `/management`-Seiten nach CEO-Informationen |
| **E-Mail-Finder** | Extrahiert Kontakt-E-Mail-Adressen von Unternehmenswebsites |
| **Branchen-Anreicherung** | Klassifiziert Unternehmen per KI nach Branche |

Jede Aufgabe hat **Starten**- und **Stoppen**-Schaltflächen sowie ein Statistik-Label (z. B. „347 gefunden, 12 aktualisiert").

---

### 10.2 Import-Tab (OSM)

![alt text](https://i.imgur.com/4cJLZwK.png)

Firmendaten aus **OpenStreetMap** (Overpass API) importieren.

| Steuerelement | Beschreibung |
|---|---|
| **Land** Dropdown / Eingabe | Zielland für die Import-Abfrage |
| **Stadt / Region** | Optionaler Gebietsfilter |
| **Kategorie** | OSM-Geschäftskategorie (z. B. `shop`, `office`) |
| **Limit** | Maximale Anzahl zu importierender Datensätze |
| **Importieren** | Startet die Overpass-Abfrage und fügt Datensätze ein |
| Fortschrittsbalken | Zeigt Import-Fortschritt |
| Protokoll | Zeigt eingefügte / übersprungene / doppelte Einträge |

> **Wichtig:** Nach dem Import immer Anreicherung durchführen (CEO, E-Mail, Kontaktformular) — rohe OSM-Daten enthalten nur Adress- und Kategorieinformationen.

---

### 10.3 Import-Tab (E-Mails)

Aus einer Liste von E-Mail-Adressen fertige Leads machen — ohne SQL, ohne
DBeaver und ohne Ausfüllen von Spalten. Eingegeben werden nur zwei Dinge: die
Adressen und **eine** Quelle für den ganzen Durchlauf. Alles andere holt die App
selbst von der Webseite der Firma.

**Was mit jeder Adresse passiert**

| Schritt | Was geprüft wird | Wird verworfen, wenn … |
|---|---|---|
| 1. Adresse | Ist es überhaupt eine E-Mail-Adresse? | Tippfehler, abgeschnittene Zeile |
| 2. Postfach | Firmen- oder Privatpostfach? | gmail, GMX, t-online, web.de …; `noreply@`, `postmaster@` |
| 3. Domain | Wird zur Webseite: `info@mail.muster-gmbh.de` → `muster-gmbh.de` | Portale und Marktplätze; Domain kommt in der Liste doppelt vor; Firma ist schon in der Datenbank |
| 4. Webseite | Antwortet die Seite? | Domain geparkt, abgelaufen, nicht erreichbar |
| 5. Auslesen (KI) | Impressum und Kontaktformular: **Firmenname**, Ansprechpartner, Anrede, Straße, PLZ, Stadt, Land, Branche | kein Firmenname auf der Seite (Bot-Schutz, kein Impressum); Impressum gehört zu einer fremden Firma (Franchise-Zentrale) |
| 6. Speichern | Vollständiger Lead mit Webseite, E-Mail und Quelle | — |

> **Wichtig:** Gespeichert wird **nur, was alle Schritte übersteht.** Ein Lead
> ohne Firmennamen wird nicht angelegt: der Firmenname steht im Briefkopf und im
> Anschriftenfeld — eine Zeile namens „muster-gmbh.de" wäre kein halber Lead,
> sondern ein falsch adressierter Brief. Welche Adresse aus welchem Grund
> verworfen wurde, steht Zeile für Zeile im Protokoll. Daran lässt sich auch
> ablesen, ob eine gekaufte Liste ihr Geld wert war.

| Steuerelement | Beschreibung |
|---|---|
| **Eingabefeld** | Adressen einfügen — eine pro Zeile; Komma, Semikolon und Tabulator gehen auch, ebenso `"Muster GmbH" <info@muster.de>` |
| **Adressen aus Datei laden …** | Liest .xlsx, .xlsm, .csv oder .txt und holt die Adressen aus **jeder** Spalte und **jedem** Tabellenblatt — die Datei muss nicht vorbereitet werden. Die gefundenen Adressen landen im Eingabefeld und können dort noch bearbeitet werden |
| **Quelle** (Auswahl) | Pflicht, gilt für den ganzen Durchlauf. Die Kampagne filtert **exakt** nach diesem Wort — darum möglichst eine bestehende Quelle aus der Liste wählen, nicht neu tippen |
| **Testlauf (nichts speichern)** | Prüft und liest alles aus, schreibt aber keine Firma. Kostet dieselben KI-Anfragen wie ein echter Import — gut, um eine neue Liste erst einmal zu beurteilen |
| **Import starten** | Fragt vorher nach: der Durchlauf dauert und verbraucht KI-Anfragen |
| **Stopp** | Beendet nach der laufenden Adresse. Alles bis dahin Gespeicherte bleibt |
| **Quelle für vorhandene Firmen** (Fenster nach dem Import) | Erscheint, wenn Adressen der Liste zu Firmen gehören, die schon in der Datenbank sind. Pro bisheriger Quelle ein Haken: angehakte Firmen bekommen die Quelle dieses Imports und werden damit in der Kampagne unter ihr gefunden. Vorausgewählt sind OpenStreetMap und Overture; Listen wie Verbände bleiben ohne Haken. Die alte Quelle wird ersetzt. Wer eine Liste schon importiert hat, startet sie einfach noch einmal mit derselben Quelle |
| **Letzten Import rückgängig machen** | Löscht die zuletzt importierten Firmen wieder und gibt umbenannten Firmen ihre alte Quelle zurück. Bereits angeschriebene Firmen bleiben erhalten |

> **Hinweis:** Eine Anreicherung danach ist nicht nötig — sie ist Teil des
> Imports. Gefunden wird aber nur, was im Impressum steht: fehlt dort der
> Geschäftsführer, bleibt die Spalte **Ansprechpartner** leer, und die Firma wird
> von einer E-Mail-Kampagne übersprungen, solange „Geschäftsführer erforderlich"
> aktiv ist. Für solche Firmen hilft der CEO-Extractor im Anreicherungs-Tab.

---

### 10.4 Validatoren-Tab (eigenständig)

Direktzugriff auf dieselben Validatoren wie im Anreicherungs-Tab — nützlich für einzelne Validatoren ohne Schlüsselpool-Konfiguration.

---

### 10.5 CEO-Anreicherungs-Tab

Fokussierte Ansicht für CEO-bezogene Anreicherungsaufgaben (Impressum-Extraktor und weltweiter CEO-Finder).

---

### 10.6 Kontaktformulare-Tab

Fokussierte Ansicht nur für den Kontaktformular-Finder.

---

## 11. Arbeitsabläufe (Schritt für Schritt)

---

### 11.1 Neues Profil (Unternehmen) erstellen

Ein **Profil** repräsentiert eine Absenderidentität (Unternehmen). Für jede Marke oder Tochtergesellschaft, von der Sie versenden, ein eigenes Profil erstellen.

1. **Unternehmen**-Tab öffnen.
2. In der **Profilleiste** oben auf **➕ Neues Profil** klicken.
3. Im Dialog einen Namen eingeben (z. B. „Consulting GmbH") → OK klicken.
4. Das neue Profil wird sofort aktiv.
5. Im **Einstellungen**-Unterreiter folgendes ausfüllen:
   - **App-Titel** → der für Sie angezeigte Fenstertitel
   - **SMTP-Konfiguration** → das ausgehende E-Mail-Konto
   - **Gemini KI** → API-Schlüssel für Personalisierung
   - **PDF-Blanko-Vorlagen** → Briefkopf-PDFs
6. In den Unterreitern **E-Mail & Briefe** und **Kontaktformulare** die 8 Vorlagen für dieses Profil bearbeiten.
7. Fertig — das Profil ist bereit für Kampagnen.

![alt text](https://i.imgur.com/RJ4ga2a.png)

---

### 11.2 Neues Land hinzufügen / Unternehmen importieren

Bevor Kampagnen für ein neues Land gestartet werden können, werden Unternehmensdaten in der Datenbank benötigt.

1. **🔧 DB Tools** in der Kopfzeile klicken.
2. **Import (OSM)**-Tab öffnen.
3. Einstellen:
   - **Land** — Zielländercode (z. B. `CH` für Schweiz)
   - **Stadt** — optionaler Stadtfilter (leer lassen für ganzes Land)
   - **Kategorie** — OSM-Kategorie (z. B. `office`, `company`)
   - **Limit** — Anzahl zu importierender Datensätze (zum Testen mit 1000 beginnen)
4. **Importieren** klicken und auf den Abschluss des Fortschrittsbalkens warten.
5. Nach dem Import Anreicherung durchführen, um CEO-Namen, E-Mail-Adressen und Kontaktformular-URLs zu füllen:
   - **Anreicherungs**-Tab öffnen
   - **Länder filtern** auf das neue Land setzen
   - **Website-Finder** ausführen (falls Websites fehlen)
   - **CEO-Extraktor** oder **CEO-Finder** ausführen
   - **E-Mail-Finder** ausführen
   - **Kontaktformular-Finder** ausführen

![alt text](https://i.imgur.com/4cJLZwK.png)


---

### 11.3 Unternehmensdaten anreichern

Verwenden Sie dies, wenn vorhandene Unternehmen fehlende Daten haben (keine E-Mail, kein CEO, kein Kontaktformular).

1. **🔧 DB Tools** → **Anreicherungs**-Tab.
2. Mindestens einen KI-Eintrag unter **Einstellungen ▸ KI** anlegen.
3. **Länder filtern** setzen, falls auf bestimmte Länder beschränkt werden soll.
4. (Optional) **Trockenlauf** aktivieren, um Vorschau ohne Speichern zu sehen.
5. Im **Anreicherungs**-Sub-Tab auf **Starten** neben der gewünschten Aufgabe klicken:
   - Mit **Website-Finder** beginnen, wenn Websites fehlen
   - Dann **CEO-Extraktor / Finder**
   - Dann **E-Mail-Finder**
   - Zuletzt **Kontaktformular-Finder**
6. Fortschrittsbalken und Protokollbereich beobachten.
7. Jederzeit auf **Stoppen** klicken, um die Anreicherung zu pausieren.
8. Zum **Validatoren**-Sub-Tab wechseln und **Junk-Website-Validator** ausführen, um fehlerhafte Domains zu bereinigen.

![alt text](https://i.imgur.com/U3QG2Z7.png)

---

### 11.4 E-Mail-Kampagne starten

1. **Kampagnen → E-Mail**-Tab öffnen.
2. **Schritt 1:** Filter auswählen und **Laden** klicken. „Geladen: N"-Anzahl bestätigen.
3. **Schritt 2:** Verzögerung einstellen (z. B. 60 s), Stichtagstage anpassen, optional Auto-Stop aktivieren.
4. **💾 Einstellungen speichern** klicken.
5. **📅 Planen** klicken, Datum und Zeitfenster wählen, bestätigen.
   - Der Lauf erscheint im **Geplant**-Tab und startet, sobald sein Fenster öffnet.
6. Nach dem Start im **Aktiv**-Tab überwachen — Pause / Fortsetzen / Stopp nach Bedarf.
7. Nach Abschluss **Dashboard** auf Erfolgsrate prüfen und **Tracking → E-Mail** für einzelne Datensätze.

![alt text](https://i.imgur.com/al8stXG.png)

---

### 11.5 Followup-Kampagne starten

Verwenden Sie dies 7–14 Tage nach der ersten E-Mail-Welle.

1. **Kampagnen → Followup**-Tab öffnen.
2. **Antworten prüfen** klicken — auf Abschluss des IMAP-Scans warten.
   - Unternehmen, die geantwortet haben, werden automatisch als `in_process` markiert und vom Followup ausgeschlossen.
   - Ein geplantes Followup prüft beim Fälligwerden zuerst, ob das Antwort-Postfach der Firma eingerichtet ist. Wenn nicht, wird nichts gesendet: Status „failed ⚠“ (Grund im Tooltip), dazu ein Hinweis. Nach dem Einrichten über **Neu planen** starten.
   - Geplante Followups prüfen das Postfach vor dem Versand selbst. Schlägt die Prüfung fehl, wird nichts gesendet und das Followup als „fehlgeschlagen" markiert — nach Korrektur der IMAP-Einstellungen über **Neu planen** erneut starten. Ein gestopptes Followup wird ebenfalls „fehlgeschlagen" und kann so zu Ende geführt werden.
3. **Tage seit Erstkontakt** einstellen (Standard 7).
4. **Aktualisieren** klicken — Tabelle mit Unternehmen, die für Followup bereit sind, prüfen.
5. **Followup senden** klicken.
6. Im **Aktiv**-Tab überwachen.

![alt text](https://i.imgur.com/1W4Ds1s.png)

---

### 11.6 Kontaktformular-Kampagne starten

1. **Kampagnen → Formulare**-Tab öffnen.
2. **Schritt 1:** Filtern und **Laden** klicken. DB-Statistik-Label prüfen (zeigt Grad-Aufschlüsselung).
3. **Schritt 2:** Verzögerung und Stichtage einstellen.
4. **▶ Start** (normal) oder **⚡ Schnellversand** (kürzere Verzögerungen) wählen.
5. Im **Aktiv**-Tab überwachen.

> Formulare werden über einen Headless-Browser eingereicht. Der Headless-Modus kann in `config.json` unter `[contact_forms]` → `headless_mode` ein- oder ausgeschaltet werden.


---

### 11.7 Unternehmen filtern und laden

Das **Filter-Widget** erscheint in beiden Kampagnen-Tabs (E-Mail und Formulare) und funktioniert überall gleich:

| Filter | Beschreibung |
|---|---|
| **Land** | ISO-Ländercode (DE, AT, CH, …). Leer lassen für alle |
| **Stadt** | Teilübereinstimmung (z. B. „Berlin" findet „Berlin Mitte") |
| **Branche** | Branchenstichwort |
| **Unternehmensgröße** | Klein / Mittel / Groß |
| **Limit** | Harte Obergrenze für geladene Unternehmen |

**Laden** klicken — das System führt die Datenbankabfrage durch und wendet interne Ausschlüsse an:
- Unternehmen, die bereits innerhalb des Zeitfensters kontaktiert wurden
- Unternehmen mit `junk_website = true`
- Unternehmen ohne gültige E-Mail-Adresse (E-Mail-Kampagnen)
- Unternehmen ohne erkanntes Kontaktformular (Formular-Kampagnen)

Das Anzahl-Label aktualisiert sich auf `Geladen: N`.

---

## 12. Konfigurationsreferenz

Die App speichert alle Einstellungen in `config.json` im Anwendungsverzeichnis.

| Abschnitt | Schlüssel | Beschreibung |
|---|---|---|
| `[company]` | `app_title` | Fenstertitel pro Profil |
| `[database]` | `postgres_*` | PostgreSQL-Verbindungsfelder |
| `[campaign]` | `delay_between_emails` | Sekunden zwischen Versendungen |
| `[campaign]` | `letter_1_days_before` | Stichtagstage für Brief 1 |
| `[campaign]` | `letter_2_days_before` | Stichtagstage für Brief 2 |
| `[campaign]` | `email_subject` | E-Mail-Betreffzeile |
| `[campaign]` | `terminlink` | URL zur Terminbuchung |
| `[contact_forms]` | `delay_between_forms` | Sekunden zwischen Formular-Einreichungen |
| `[contact_forms]` | `headless_mode` | `true`/`false` |
| `[contact_forms]` | `parallel_submissions` | Anzahl paralleler Formular-Worker |
| `[test_mode]` | `enabled` | `true`/`false` |
| `[test_mode]` | `test_email` | Empfänger für alle Testversendungen |
| `[llm]` | `entries` | KI-Einträge in Reihenfolge: Anbieter, API-Schlüssel, Modell, Bezeichnung |
| `[llm]` | `timeout` | Sekunden pro KI-Anfrage (Standard 60) |
| `[smtp]` | `host` | Ausgehender Mailserver |
| `[smtp]` | `port` | SMTP-Port (587 / 465) |
| `[smtp]` | `user` | E-Mail-Login |
| `[smtp]` | `password` | E-Mail-Passwort |
| `[smtp]` | `from_email` | Absenderadresse |
| `[smtp]` | `from_name` | Absender-Anzeigename |
| `[ui]` | `language` | `en` oder `de` |

> **`config.json` niemals weitergeben** — sie enthält SMTP-Passwörter und API-Schlüssel im Klartext.
