# Findings

What the WZ 2025 research learned, in order of how much each finding moved
the result. Numbers are measured unless marked otherwise; "golden" is the
adjudicated 397-site set, "test" the held-out half of the lab's split. The
lab's running record, with every leaderboard, is `KNOWLEDGE.md`; the method
is in `METHODOLOGY.md`.

## 1. The judge model mattered most

With retrieval held fixed and the same prompt, swapping the judge moved golden
accuracy at the Unterklasse (L5) by 9 points:

| judge | L5 | L2 | judge $ / 1k sites |
|---|---|---|---|
| gemini-2.5-flash-lite | 66.0 % | 79.6 % | 0.56 |
| gemini-3.5-flash-lite | 71.8 % | 85.4 % | 1.78 |
| gemini-3.1-flash-lite | 73.0 % | 86.1 % | 1.42 |
| gemini-2.5-flash, thinking off | 75.3 % | 86.1 % | 1.94 |

- 2.5-flash beat 2.5-flash-lite on 47 sites and lost 11 (p = 2.0e-6);
  3.1-flash-lite 47 / 20 (p = 0.0013). Between the two leaders, 2.3 points at
  L5 (7 / 16, p = 0.093) and a tie at L2.
- **Newer is not better by default:** 3.5-flash-lite was below 3.1-flash-lite
  at a higher price.
- **Thinking hurt.** gemini-2.5-flash with its default thinking spent about
  2,300 thinking tokens per call — 92.5 % of the billed output, 75 % of the
  cost — and ran into the 4,096-token ceiling on 10 % of documents, which then
  returned cut-off JSON. Off, it was the most accurate judge at a quarter of
  the price.
- Later, with prompt V4, 3.1-flash-lite matched 2.5-flash on the full golden
  (73.3 % against 74.6 %, within noise) at a lower price; the snippet index
  then lifted it to 74.2 % on test. That is the configuration the app ships.

## 2. Retrieval caps everything; one cheap lever lifted it

- With plain embeddings the reference code is in the top 10 on **87.2 %** of
  golden sites; no judge can be right on the rest. Of the original pilot's
  errors, about 40 % were retrieval misses, 60 % the judge choosing another
  offered code.
- **Synthetic website snippets** on the code side (four short "typical
  company website" texts per code, generated once for about $1, scored 0.5 ×
  official description + 0.5 × best snippet) raised the reference among the
  top 10 from 88 % to 95 % on dev and rank 1 from 52 % to 59 %, mostly for
  associations. End to end, gemini-3.1-flash-lite went from 70.1 % to
  **74.2 %** on test (+18 / −10 sites), at no cost per document. Shipped.
- **One query per business activity** (a cheap extraction lists the site's
  areas; each area retrieves its own codes) found more secondary activities in
  another division (45 → 54–57 %), but precision did not rise with it, so
  multi F1 gained 0–2.5 points pooled and nothing on test alone, for about
  $222 more per base. The pool variant's dev F1 of 55–58 % fell to 50–51 % on
  test: dev was tuned on.
- The side codes must reach 3.1-flash-lite as a **separate second pool** that
  the primary code cannot use; merged into one list, precision fell.
- What did not help: division-diverse lists or caps per division; snippets for
  side activities; hybrid BM25 on top of snippets (BM25 helped only at k
  15–20 without them); a stronger extractor (3.1-flash-lite at 2.6 × the
  price, same recall); HyDE instead of the document vector; gemini-embedding-2
  (85.4 % at top 10); 3,072 dimensions; a local cross-encoder reranker (bad
  and slow); local Qwen3 embeddings (8–18 points worse; `embeddings/REPORT.md`).
- The lever left is k: top 15 offers the reference on 96 % of sites, for about
  1,100 more prompt tokens. Not measured end to end.

## 3. Prompt work: rules and notes held, dev-tuned fixes did not

Three rounds on gemini-3.1-flash-lite, then two on 2.5-flash-lite, each
measured on test by the orchestrator (`rounds/`, `KNOWLEDGE.md` round log).

- **Rules written from the errors** ("not a business area of its own":
  an association's member services, add-ons to selling, one house in
  hospitality, the same activity for another object) held on test: multi F1
  +3–4 points against the pool base, golden +2–3 points. They work on the
  second-pool codes; rules aimed at the primary's neighbours cost as many
  right codes as false ones.
- **Short per-code "Abgrenzung" notes** attached to the candidates
  (`rounds/orch/notes_final.json`) fixed neighbour confusions that rule text
  could not: test F1 58–60 % against V4's 52 %. Generic notes over-fire;
  specific, code-bound notes work.
- **Worked examples added nothing** on top of the notes, at +$145 per base.
  More secondary slots (4 instead of 3) added 15 false codes for 1 right one:
  the judge fills the slot.
- After round 3 the stop rule was met (two rounds without a test gain above
  noise). The best 3.1 recipes — snippets + area pool + rules + notes — reach
  74–75 % golden and 53–60 % F1 at about $1,870 per base, against 74.2 % and
  50 % at $1,319 for snippets alone. Equal within noise among themselves.
- **2.5-flash-lite's only gain that survived test was a whole-prompt
  rewrite**: a compact prompt written for a small model (a one-sentence "who
  is this" first, five rules of thumb, eight examples, instructions after the
  document). Golden L5 64.9 → 68.0 %, L1 80.4 → 82.5 %, 14 % cheaper. Every
  selective fix — routes, filters, notes, gates, confidence floors, caps —
  gained on dev and vanished on test: dev holds too few documents per error
  family for fixes aimed at specific families.
- 2.5-flash-lite's multi F1 stayed at 37–42 % whatever it was offered: it adds
  about 2.7 codes per site at about 30 % precision. Its limit is the judge,
  not the candidates.

## 4. Associations are the weak spot

- 39 % of the pilot's errors were inside Abschnitt T, almost all 94.x against
  94.x (Wirtschafts- vs Berufsverband vs sonstige Vereinigung). Recall@10 for
  associations was 74 %, L5 51 %; 10 of 96 association sites had no 94.x
  candidate at all.
- Small models code an association by its members' trade, even when the 94
  code is offered. The snippets helped most here.
- Neighbouring codes are decided by the catalog's "umfasst / umfasst nicht"
  notes, not by the titles.

## 5. Signals that carry no information

- **Self-reported confidence:** 2.5-flash-lite answered `hoch` on 387 of 387
  coded documents. In the lab, the judge's mean confidence was 0.92 when right
  and 0.84 when wrong. Cascades keyed on it do not pay.
- **Retriever–judge agreement** is not independent evidence: both read the
  same text and fail on the same vocabulary.
- **A small pilot's secondary-code finding** (−3.6 F1 points on 60 documents,
  interval excluding zero) did not replicate on 400 (−0.4 [−2.3, +1.4]
  against the strict set, +1.9 [+0.2, +3.6] against the permissive one) and
  was retracted. Measured on the multi set, the V4 prompt with up to three
  secondary codes found 57 % of further activities against 41 % before, at
  unchanged primary accuracy.

## 6. What the annotation taught

- **No single reader is an oracle.** Over the 56 disputes, Opus was right on
  38, Sonnet on 13; "Opus is always right" would have set the wrong reference
  on 18. The blind third reader and the operator were load-bearing.
- Two failure modes models and readers share:
  - **name anchoring** — a firm called "…schlachthof" coded as slaughtering
    while its product list is overwhelmingly sausages and hams (processing);
  - **asset anchoring** — a castle coded as accommodation while customers pay
    for seminars and weddings with catering (venue rental).
  The prompt should ask what the customer pays for, not what the firm owns or
  is called.
- **The fifth digit is not decoration:** on one adult-education provider three
  readers gave three different codes, all wrong; the right one turned on a
  funding detail in the text.
- **Country selectors crawl to empty shells** on multinational sites; such a
  document is an extraction failure, excluded rather than scored.
- Agreement is the ceiling: two annotators agreed on the main code of
  88–98 % of multi sites, on the whole code set of 68–82 %.

## 7. Live pilot (aggregates)

On a copy of a production database, 2026-10:
- 500 sites (half association members, half map entries with a named
  contact), gemini-2.5-flash with thinking off through the Batch API: 95.8 %
  crawled into a usable document; 459 coded, 15 refused, 5 failed on runaway
  answers over whitespace runs (fixed by normalising whitespace before
  judging); 17.6 % got two or more codes; $0.0014 per verdict.
- A 100-site interactive re-run gave the same primary code on 96 of 96: the
  Batch API is a pure cost saving.
- A second 500-site sample judged by both lite models: the same primary code
  on 67 % of the 458 sites both coded — 55 % for associations, 78 % for map
  entries.
- A crawler filter rework raised usable documents from 74.4 % to 79.0 % on
  2,715 live sites.

## 8. Cost

- Per base of 1.9M crawlable sites at batch list prices: 3.1-flash-lite with
  V4 and snippets about $1,320; 2.5-flash-lite with the compact prompt about
  $545; the best quality recipe about $1,870.
- The ten candidate descriptions are about half of every judge prompt. With
  the variable parts moved below the static text and a fixed response schema,
  provider-side prompt caching would cut the judge bill by roughly a fifth
  (estimate, `tokens/REPORT.md`).
- Other providers (token counts on the same prompts, `tokens/REPORT.md`):
  OpenAI's o200k tokenizer needs 0.93 × Gemini's tokens; Claude Haiku 5.5's
  needs 1.89 × (German text costs about twice the tokens there). Not measured
  for accuracy.
- Implicit caching made repeated lab runs look up to 35 % cheaper than
  production would be; the lab compares list prices from tokens.

## 9. Process lessons

- **Measure paired, on a held-out half.** Test was harder than dev (78.8 %
  against 70.1 % for the same variant), and dev gains of 4–7 points
  repeatedly vanished on test.
- **Build the reference once, as a generated file with a byte-for-byte test**,
  instead of recounting votes at scoring time.
- **Refuse what cannot be compared:** undocumented model settings, a label
  join that matches nothing, a "consensus" of one reader.
- **A replay with retrieval fixed is faithful** for a temperature-0 model (399
  of 399 identical answers), so judges can be compared for about $1 each.
- **Change the model before the prompt; tune the prompt only with a holdout.**
  An early prompt rule gained 4.5 points on the calibration half and lost 9.6
  on the holdout.
