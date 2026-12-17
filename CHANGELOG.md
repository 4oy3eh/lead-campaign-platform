# Changelog

A summary of the project's milestones, newest first. The repository is published as a single
snapshot, so this file is its history: each entry names the business problem, what was built,
and what it does now.

In production, roughly August–November 2026, the app sent more than 500,000 emails with a
reply rate of 3–4 % (a written answer or a booked meeting; auto-replies do not count).

## December 2026 — Safe sending, AI safety and engineering foundations

- **Nothing is sent twice.** A connection lost mid-send can leave it unclear whether a firm got
  the mail. The app resends only when it is certain nothing arrived; an uncertain send is
  recorded as "may have arrived" and never repeated, for SMTP, Amazon SES, follow-ups and forms.
- **AI keeps working when one provider does not.** A quota, spend cap or outage at one AI
  provider no longer stops a campaign: the app works through an ordered list of Gemini,
  OpenAI and Claude, and pauses only when none can answer, naming when the first one is back.
- **A GDPR privacy filter in front of the AI.** Names, email addresses, phone numbers and
  IBANs become placeholders before a request leaves the app and are restored in memory. If the
  filter cannot load, nothing is sent. Tests fail if name recall on a German fixture drops below 90 %.
- **Website text is treated as untrusted.** The personalised paragraph is written from a
  stranger's website and goes out unread, so code checks every AI answer: a paragraph with a
  foreign link, contact data or markup is never sent, and forms are only filled on the firm's own site.
- **A layered, enforced architecture.** The code was organised into layers from UI to database,
  with one repository per data domain, versioned schema migrations and typed settings, on
  PostgreSQL only. Three import contracts check the layering on every change.
- **One quality gate, locally and in CI.** Lint, layer contracts, type checking, secret scanning,
  a dependency audit, and tests against a real PostgreSQL 17 that must cover at least 90 % of
  changed lines. The type checker started with no baseline: all 371 findings were fixed.
- **Mutation testing of the send decisions.** 3,262 deliberate faults were planted in the code
  that decides whether a mail goes out and whom a campaign may contact; 137 new tests raised
  the number caught from 2,068 to 2,773. The run found an edge case with umlaut addresses, now handled.

## November 2026 — Protecting the sending reputation

- **One watch over the shared sending account.** On Amazon SES every sender profile shares one
  account, so one bad list could cost all of them. A single guard checks the account every
  5 minutes and stops all sending on an AWS pause, a used-up quota or hard bounces at 4 %.
- **Dead domains cost nothing.** Before any AI work, a DNS check (about 0.1 s per new domain)
  skips firms whose domain cannot receive mail, saving a page fetch, an AI call and a bounce.

## October 2026 — A second sending route and a cleaner reply cycle

- **Amazon SES as a second sending route.** A classic mail relay authorises a sender by mailbox
  login, which does not fit many profiles sending from their own domains. One app-wide switch
  now moves every profile between SMTP and SES; the send code does not know which is in use.
- **A hard bounce retires the address.** SES accepts a mail and bounces it later, so a dead
  mailbox would otherwise count as contacted. The reply check now reads delivery reports, matches them to the
  original send, and retires the address on a permanent failure, so it gets no follow-up.
- **One switch that holds every follow-up.** A single setting stops all follow-up sending at
  once; due follow-ups move to the next day instead of being lost, so the queue resumes intact.

## September 2026 — Replies and imported leads

- **Replies are recognised however the firm answered.** Mailboxes are checked on a timer for
  every profile; a reply is matched by thread, a hidden reference, the address written to or
  the firm's mail domain, while auto-replies, list mail and bounces do not count as answers.
- **A bought list of addresses becomes campaign-ready leads.** The user pastes email addresses
  and a source; the app checks each website is alive, reads its legal notice and contact form
  with AI, and stores a company only once its name is known, logging why any address was dropped.

## August 2026 — Industry classification and measured data quality

- **Industry classification from a website (WZ 2025).** Each firm gets its official German
  industry code out of 983 subclasses: retrieval proposes candidates, an AI judge picks one.
  On the held-out half of a 400-site reference set: 74.2 % exact subclass, 88.1 % right section.
- **A compact, comparable picture of every website.** A crawler turns a site into one short
  document from its key pages, gets past bot walls with a stealth browser, and never takes an
  error page for content. First run at scale: 1,000 websites in 5.5 minutes on 8 workers.
- **Quality is measured, not argued.** An evaluation toolkit with blind sampling, labelling
  sheets, agreement between an AI judge and hand labels (Cohen's kappa) once sheets are
  filled, bootstrap confidence intervals on headline numbers, and a simulator for threshold changes.
- **Find the suppliers of any product.** The user types a product and a number; an AI with
  Google Search proposes suppliers, the app drops portals, directories, dead sites and
  duplicates, tops the list up once if short, then imports and enriches the rest.
- **A letter that would arrive broken is not sent.** Letter generation checks its own output:
  a missing letterhead, an unknown template field or an address too long for the envelope
  window stops that letter with a sentence naming the fault, and the firm is marked failed.
- **The right name, one contact per organisation.** Map data sometimes names a firm after a
  brand it sells; the name is now corrected from the firm's legal notice. Head offices and
  regional branches on separate websites are recognised as one organisation and contacted once.

## July 2026 — Scale

- **Campaign filters over millions of companies.** The filter engine was rebuilt on columnar
  in-memory storage. On 5 million synthetic rows a full recompute takes 1.6 s and a single
  filter change 150 ms; a disk snapshot spares the full database scan at start.
- **Parallel campaigns for many sender profiles.** Each profile (own templates, letterhead,
  mail account, target industries) runs its own campaign at the same time, with live progress,
  Pause and Stop; preparation runs in the background so the window stays responsive.
- **Settings survive a crash or a bad update.** Every settings file is written atomically; a
  damaged one is recovered from its backup instead of being reset, and each start keeps a
  snapshot of all settings, the last 15 retained.

## June 2026 — Cheaper enrichment, automatic follow-ups

- **Overnight enrichment at batch prices.** A night mode sends enrichment through the Gemini
  Batch API at half the token price; it survives app restarts and keeps itself moving while
  the app is open.
- **One pass per website, fewer AI calls.** Homepage, legal notice and contact page are read in
  one pass, 8 sites in parallel, with 1–2 AI calls per company instead of 3; a site with
  nothing to find is not paid for again for 120 days.
- **Follow-ups that schedule themselves.** When a campaign ends, a follow-up is booked 14 days
  later; on that day the app checks the mailbox, leaves out firms that answered, and sends a
  threaded follow-up to the rest.

## March – May 2026 — Contact forms and letters

- **Website contact forms filled automatically.** A rule-based parser finds the form, its
  fields, consent boxes, honeypots and captchas, with AI only as a fallback (on average one AI
  call per firm instead of two); a browser fills it, also alongside a running email campaign.
- **Letters on the sender's own letterhead.** Emails can carry a PDF letter in DIN 5008
  layout, printed over the sender profile's own letterhead.
- **Leads from OpenStreetMap.** Companies are imported by postal code or for a whole country;
  each keeps its map ID, so a re-import updates instead of duplicating, and validators drop
  directories, aggregators and big-chain sites.

## December 2025 – February 2026 — First version

- **A desktop app for B2B campaigns.** A PyQt6 app on PostgreSQL with a German and English
  interface: email campaigns with an AI-written paragraph about each recipient's website,
  attached PDF letters, reply detection over IMAP and a live dashboard.
