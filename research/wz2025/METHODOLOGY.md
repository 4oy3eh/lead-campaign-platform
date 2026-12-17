# Methodology

How the WZ 2025 classifier was measured: which sites, how the reference labels
were made, how a run is scored, and how the lab kept tuning and measuring
apart. Edited from the research branch's documentation; the commands point at
this folder.

## 1. What is measured

The classifier under test has two stages.

1. **Retrieval.** The crawled site document (title, meta, headings, home,
   services, about and Impressum pages) is embedded with gemini-embedding-001
   at 1,536 dimensions. Each of the 983 Unterklassen has one vector, embedded
   from its title, its breadcrumb of ancestors, the official Erläuterung and
   the official Stichwörter (the Ausschlüsse are not embedded). The cosine top
   10 are the candidates. Later the code side also mixes in four synthetic
   website snippets per code (0.5 × official + 0.5 × best snippet).
2. **Judge.** A Gemini model reads the document (at most 12,000 characters)
   and the candidates and answers in a JSON schema whose code fields are enums
   of the candidates: one primary code, up to three secondary codes, or
   `KEINER` (none). It cannot invent a code.

Two questions follow: is the right code among the candidates at all
(retrieval recall), and does the judge pick it when it is (judge accuracy)?
Every report separates the two.

## 2. Which sites

The pilot is measured on the companies the product actually writes to: the
members listed in an association directory, and companies from public map
data whose record already names a contact person. An association member has
a real organisation behind the website, and a map entry with a named contact
is a lead a campaign can personalise. The rest of the map data may not be a
business at all; scoring the classifier on rows nobody will ever write to
would describe a corpus the product does not sell into.

The eligibility rule is one definition, pinned by a test. That mattered: on a
later database the association directory's records carried different source
labels, and the research's rule matched none of them. A rule that silently
stops matching does not fail; it quietly measures a different corpus.

**The pool had to be crawled before it could be sampled.** Only 116 eligible
sites had a usable crawl when the pilot started; 522 more were crawled (2.0–2.3
sites/s, 96 % usable, no API cost) to reach 618. The crawl queue was drawn at
random under a fixed seed, not taken off the top: the alphabetical head of the
pool is almost pure association domains, and a `LIMIT` would have built a
corpus of associations that the stratified draw afterwards would have
inherited while looking clean.

**The 400-document pack** is a stratified sample (seed 20260824) drawn with
the app's extractor sampler (`eval/sampler.py`): strata by the crawl's
current status, a band of its content-signal score, and whether the document
sits near a junk-filter threshold (`golden/manifest.jsonl`: `stratum`,
`weight`). It is split into a calibration and a holdout half. The documents were rendered into eight files of 50 for the
readers, numbered continuously across files, because four readers' labels for
`DOC 007` must name the same company: the join is on number *and* id, and a
chunk that restarted at 1 would disagree on the id and be refused.

## 3. The golden: protocol

1. **Two independent readers** (Claude Opus and Claude Sonnet sessions, each
   from a clean context) labelled all 400 documents with the brief in
   `golden/ANNOTATOR_BRIEF.md`: WZ 2025 codes only, from the attached list of
   983 Unterklassen (WZ 2008 has the same code shape and different meanings,
   and it dominates the web); one primary, up to two secondaries, a verbatim
   quote as evidence, `null` only when no code fits. They saw no candidate
   list, no score and no verdict. Zero off-catalog codes in 800 labels.
2. **The disputes** — 56 documents where the two primaries differ (a refusal
   against a code counts) — went to a **blind third reader** (Claude Fable),
   who saw the documents only.
3. **The operator** decided the 6 disputes the vote could not settle, against
   the live sites. That decision is final.

`tools/golden.py` turns this record into one file, `golden/golden.jsonl`,
once and deterministically:

| decided_by | when | primary | strict set (`majority`) | permissive set (`union`) |
|---|---|---|---|---|
| `agreed` | both readers gave the same answer | the shared code | codes both named | codes either named |
| `operator` | they disagreed and the operator decided | the operator's | the operator's primary + secondaries | the same |
| `majority3` | they disagreed, no operator decision, and strictly more than half of the three gave one answer (a refusal is a vote) | the 2-of-3 code | codes ≥ 2 of 3 named | every code any of the three named |

Excluded, with the reason in the row: an empty operator decision
(`extraction_failure`: the crawl returned a country-selector shell, and
scoring it would charge the classifier for not inventing what the document
never held), both readers refusing (`no_code`), and a dispute with neither a
majority nor an operator decision (`unresolved`, logged loudly, because
quietly dropping hard documents flatters the classifier).

**Why not just count every label file as a vote.** On this pack that makes the
third reader and the operator voters three and four: the operator's decision
becomes one vote of four (5 of its 6 documents end with no majority at all),
and on the excluded country-selector document one reader's lone guess became
the "consensus". The "annotator ceiling" over that mixture is 32.8 %, a number
about nothing.

Guarantees the build enforces:
- only a dispute goes past the two readers: a third-reader or operator row on
  an agreed document fails the build rather than being interpreted;
- every code is validated against the live catalog, and an off-catalog code
  fails the build instead of being dropped;
- a manifest or label file naming a document twice, or a row under the wrong
  id, fails the build;
- the three-way resolution record is a cross-check only — its votes must equal
  the labels, and its `merged_secondary` (the winning side's union) is never
  used, because it would carry one reader's opinion into the strict set;
- **the file is generated, never edited**: a test rebuilds it from the labels
  and compares byte for byte.

The result: **397 scored — 342 agreed, 50 settled 2 of 3, 5 by the
operator — and 3 excluded.** `ADJUDICATION.md` and `RESOLUTION_FABLE.md` in
`golden/` record the disputes: "Opus is always right" would have set the wrong
reference on 18 of the 56.

## 4. The multi-activity set

Many sites run more than one business (a garage that also sells cars, an
association with a fee-charging academy). The golden scores the primary code;
a second set scores the rest.

- 240 sites: 120 from public map data, then 120 association members and map
  entries with a named contact, 70 of them sites the classifier had given
  two or more codes (`harness/expand_multi.py`), shown to annotators as blind files
  without the URL (`data/multi/key.json` maps number to site).
- `data/multi/GUIDELINE.md` defines what counts, on WZ principles: the main
  activity first; a secondary activity only for a line of business offered to
  third parties; ancillary activities, the parts of one trade and the product
  groups of one shop are not separate activities.
- Two independent annotation rounds per site (Claude Opus agents with
  `ANNOTATOR_PROMPT.md`); an arbiter (`ADJUDICATOR_PROMPT.md`) on every
  disputed site; `harness/make_consensus.py` merges them into
  `consensus.jsonl` (177 agreed, 63 adjudicated). The arbiters' recurring
  decisions became rules 1–14 of the guideline.
- Agreement (`harness/agreement.py`): main code 88 % / whole code set 68 % on
  sites 1–120, whose first round used looser instructions; 98 % / 78 % on
  121–180 and 95 % / 82 % on 181–240, both rounds on the guideline. These are
  the ceiling of the multi metrics.

## 5. Scoring a run

`tools/compare.py` (the judge-arm runs) and `harness/lab.py` (the lab) score
the same way.

- **Accuracy at all five WZ levels** — Abschnitt, Abteilung, Gruppe, Klasse,
  Unterklasse — with stratified bootstrap 95 % intervals. A refusal is wrong
  at every level.
- **Two recall definitions, side by side.** Whether the candidates held the
  *reference primary* (could the judge have been right at all; the error
  split rests on it), and whether they held *any* code a reader named. On
  the golden the strict number is 87.2 %, the permissive one 89.9 %.
- **The error split:** the reference not among the candidates (the
  retriever's error), among them but another code chosen, among them but
  `KEINER`, no verdict (a pipeline error is not a judge decision). And errors
  by Abschnitt, with how many stayed inside the reference's Abteilung — a
  neighbour confusion and a judge that left the family are different
  problems. Abschnitt T holds the associations (94) but also repair (95) and
  personal services (96), so any association figure is taken over Abteilung 94.
- **The whole code set**, macro-averaged per site (a company with four codes
  must not outweigh four companies with one): precision, recall and F1
  against the strict and the permissive set. The gap between the two *is*
  the readers' disagreement about secondary activities.
- **Paired deltas.** Two variants on the same sites are compared paired
  (bootstrap of the per-site difference, or an exact sign test on the sites
  only one got right). Their own intervals overlap almost always; the pairing
  removes the between-site variance that swamps the effect.
- **Each reader against the golden**: the readers' own level, beside the
  classifier's. This is an upper bound, not an independent ceiling: the golden
  is built from these votes, so on agreed sites both readers are right by
  construction, and only the operator's 5 sites test a reader from outside.
- **The join declares itself** in both directions: a run site without a
  golden row and a golden site missing from the run are both reported, so two
  different samples can never score a silent 0.

## 6. Replaying the judge with retrieval held fixed

To compare judge models fairly, the research replayed the 400-document pilot
with the same candidates and a different judge (the replay tool itself is not
imported; it was bound to the research pipeline). Its rules:

- **The replay is faithful.** Re-sent with the original gemini-2.5-flash-lite
  at temperature 0, all 399 documents the original run judged came back with
  the same primary code, the same code set and the same evidence
  (`runs/wz_pilot_400_replay_lite.jsonl`).
- **A thinking control the model does not document is refused, not sent.** A
  setting the API ignored silently would make a run quietly incomparable.
  Gemini 2.5 takes a thinking budget; Gemini 3 takes a thinking level
  (`minimal` by default) and is run at temperature 1, as Google recommends.
- **A thinking model's ceiling includes its thinking.** `max_output_tokens`
  holds the thinking and the answer together. gemini-2.5-flash with default
  thinking hit the 4,096 ceiling on 33 of 329 documents (32 cut-off answers,
  all scored as wrong); thinking was 92.5 % of its billed output and 75 % of
  its cost. With thinking off it was the most accurate judge.
- **The budget is a hard cap**, each call reserved at its worst case before it
  is sent; a call that may already have been billed is never resent; rows are
  written as they return, so nothing paid for is lost on a crash.

## 7. The lab: tuning without fooling yourself

The later lab (`harness/`) ran many variants through budgeted agents. Its
rules:

- **Fixed dev/test split** by an md5 of the site URL (`data/splits.json`).
  Agents saw dev only; the orchestrator measured on test and paired every
  variant against a reference. Dev was tuned on: several dev gains of 4–7
  points did not survive test (see `FINDINGS.md`).
- **One objective:** keep golden primary accuracy within one point of the
  reference (paired), then maximise multi F1; state every cost increase per
  base (1.9M sites at batch list prices).
- **List prices from tokens, not the paid cost.** Gemini caches repeated
  prompt prefixes implicitly, so a repeated run looked up to 35 % cheaper; a
  production run gets no such discount.
- **A ledger and a cap.** Every paid run is appended to `ledger.jsonl`; the
  lab refuses to pass `budget.json` ($60; $34.83 spent).
- **Stop rule** for the prompt rounds: no test gain above noise two rounds
  running, or the cap spent, or three rounds.
- **Noise.** On dev, ±7 points at 95 % for golden primary accuracy;
  3.1-flash-lite at temperature 1 repeated with identical counts on one
  check, but paraphrases of the same prompt moved 2.5-flash-lite's F1 by
  4–7 points, so lite variants were judged on two paraphrases.
