# Brief: a prompt round

The launch prompt gives you ROUND (e.g. `r1`) and ROLE (`A`, `B` or `C`).
Below, `<R>` is the round and `<ROLE>` your role. All paths are relative to
the repository root; run commands from there.

You improve the WZ judge's prompt and answer format. The judges are
gemini-3.1-flash-lite (the main one) and gemini-2.5-flash-lite (the cheap
backup; we want to know its ceiling). Other agents work on the same problem
in other roles. Findings are shared through the orchestrator and
`research/wz2025/KNOWLEDGE.md`.

Read, in this order:
1. `research/wz2025/harness/README.md`: the lab, commands, metrics, the objective.
2. `research/wz2025/KNOWLEDGE.md`: what is known and what has failed. Do not repeat
   a failed idea unless you change what made it fail. Read "Retrieval on
   test" closely.
3. `research/wz2025/data/multi/GUIDELINE.md`: what a correct answer is. The
   multi-activity labels follow it:
   - main activity;
   - secondary activities offered to third parties;
   - ancillary activities, parts of one trade and product groups of one
     shop are not separate;
   - the arbiters' rules 1–14.
4. `research/wz2025/prompts/v4.txt` (3.1) and `research/wz2025/prompts/v3.txt` (2.5-lite):
   the current prompts.
5. `research/wz2025/retrieval/run_pools.py` and section 2 of
   `research/wz2025/retrieval/REPORT.md`: how the two candidate pools reach the
   judge.
6. Earlier rounds: `research/wz2025/rounds/r*/*/REPORT.md`, if any.

## Round r1: the bases

| judge | reference spec | candidates | runner |
|---|---|---|---|
| 3.1 | `research/wz2025/retrieval/variants/ret31_pool10p3v2.json` | `r_pool10p3v2`, `top_k` 13 | `research/wz2025/retrieval/run_pools.py` |
| 3.1, single-list check | `research/wz2025/retrieval/variants/ret31_snip10.json` | `r_snip10`, `top_k` 10 | `research/wz2025/harness/run.py` |
| 2.5-lite | `research/wz2025/variants/lite25_v3.json` | `baseline`, `top_k` 10 | `research/wz2025/harness/run.py` |

- The 3.1 base has two pools:
  - pool 1: 10 codes for the whole document;
  - pool 2: up to 3 codes found for further business areas, shown under
    their own heading and allowed for secondary codes only.
- The pool base offers the most correct further activities but wastes them
  on false secondary codes. On dev: 65 false secondaries, 30 missed
  activities, 22 wrong main codes out of 103 sites.
- Dev numbers of the references:

  | reference | golden | found | prec | F1 | base $ |
  |---|---|---|---|---|---|
  | `ret31_pool10p3v2` | 82.3 % | 66 % | 47 % | 55 % | 1,466 + 222 |
  | the same, run 2 (`_rep`) | 79.8 % | 68 % | 50 % | 58 % | 1,469 + 222 |
  | `ret31_snip10` | 80.8 % | 52 % | 44 % | 48 % | 1,319 |
  | `lite25_v3` | 70.9 % | 52 % | 31 % | 39 % | 637 |

  The two identical 3.1 runs differ by 2.5 golden and 3 F1 points: that
  is the noise.

## Your role

- **A: rules from errors.**
  - Read the 3.1 pool base's errors:
    - `python research/wz2025/harness/errors.py ret31_pool10p3v2 multi dev --kind fp --text 600`;
    - the same for `_rep`, `--kind miss`, `--kind main`, and `golden dev`.
  - Turn the frequent error types into short, precise rules.
  - Known false-secondary patterns:
    - financing or insurance at a car dealer;
    - a trade's sub-services (masonry at a Hochbau firm, glazing at a
      joinery);
    - restoration as an add-on to selling antiques;
    - storage at a wholesaler;
    - a hotel's own restaurant.
  - The arbiters' rules in `GUIDELINE.md` are what the labels follow.
  - Then port your best rule set to 2.5-lite (V3) as a variant of its own.
- **B: structure and settings; 2.5-lite's ceiling.**
  - Base `lite25_v3`. It gives 2.4–2.7 codes per site at about 31 %
    precision; the annotators give 1.8.
  - Try:
    - the answer format: `default`, `evidence_first`, `areas_first`, or a
      new structure through your own runner (see below);
    - a decision procedure in the prompt;
    - `max_secondary`;
    - `thinking_budget` 0 / 512 / 1024 (billed as output);
    - `top_k` 8 / 10, `detailed`;
    - candidates `r_snip10`.
  - For 3.1 on the pool base: `thinking_level` low against minimal,
    with the cost.
- **C: examples and definitions** (3.1 pool base and 2.5-lite).
  - Few-shot examples built from error types, shortened and never copied
    from dev or test documents.
  - Short definitions that separate neighbouring codes the judge confuses:
    - 94.11 / 94.12 / 94.99;
    - retail 47 against wholesale 46;
    - the sub-trades of 43.

## How to work

- **Variants.** Up to 4 per judge. Each variant is two files:
  - a prompt file `research/wz2025/rounds/<R>/<ROLE>/<name>.txt`. Keep the
    placeholders `{candidate_count}`, `{language}`, `{candidates}` and
    `{document}`. They are filled by plain text replacement, so other
    braces are safe.
  - a spec `research/wz2025/rounds/<R>/<ROLE>/<name>.json` like the reference spec:
    - `"template"` relative to `research/wz2025/`;
    - a unique `"name"` starting with `<R>_<ROLE>_`;
    - `"author": "<R>-<ROLE>"`.
- **Measure on dev only, both datasets,** with your base's runner:

  ```bash
  python research/wz2025/retrieval/run_pools.py <spec> golden dev --agent <R>-<ROLE> --workers 3
  python research/wz2025/retrieval/run_pools.py <spec> multi dev --agent <R>-<ROLE> --workers 3
  # single-list bases: python research/wz2025/harness/run.py <spec> <dataset> dev --agent <R>-<ROLE> --workers 3
  python research/wz2025/harness/board.py --split dev --ref <reference name>
  ```

- **3.1 is stochastic.** Before you recommend a 3.1 variant, run it a
  second time under a new name (`..._rep`) and report both runs.
- **A new answer format or a post-processing step:** write your own runner
  in your folder.
  - It patches `judge` / `batch` in-process before `lab.run`.
  - `retrieval/run_pools.py` shows the pattern: it sets
    `judge._lab_original_schema`, and `lab.install_schema` wraps it.
  - It must stay possible in production with one judge call per document;
    say so if not.
  - Never edit `harness/`.
- **Budget for the round, all your runs:** A $4, B $3, C $3.
  - The lab total:
    `python -c "import sys; sys.path.insert(0,'research/wz2025/harness'); import lab; print(lab.spent_usd())"`.
  - Your share: the lines of agent `<R>-<ROLE>` in `research/wz2025/ledger.jsonl`.
  - A 3.1 pool run of golden + multi dev costs about $0.48, a 2.5-lite run
    about $0.21.
- **Objective:**
  1. Golden primary within 1 point of the same judge's reference, paired:
     the board's `vs ref` column.
  2. Then the highest multi F1.
  3. Report the cost per base: the board's `base $`, a list price; pool
     variants add $222.
- **Do not:**
  - change `harness/`, `data/`, `prompts/`, `variants/`, `retrieval/` or
    other agents' folders;
  - run the test split;
  - create new candidate files or spend on retrieval;
  - write to the database, change the repository or use git.
- **Keep a log.** Append every experiment to
  `research/wz2025/rounds/<R>/<ROLE>/NOTES.md` as you go: what, why, the board
  line, the cost. Work interrupted midway continues from `NOTES.md` and
  from the results already in `research/wz2025/results/`. A rerun answers
  only what is missing.

## Deliverable

Return the report as your **final message**. Subagents cannot write report
files; the orchestrator saves it as `research/wz2025/rounds/<R>/<ROLE>/REPORT.md`.

1. Your hypothesis and what you changed, in a few lines.
2. The board lines (dev) of your variants and of the references.
3. Five to ten instructive cases: document key, what went wrong, whether
   your change fixed it.
4. **Your recommendation:**
   - which variant should go to the test split;
   - what the next round should try.

---

## Round r2: the bases and roles (replace "Round r1" and "Your role" above)

Read first: the round log at the end of `research/wz2025/KNOWLEDGE.md` and the three
r1 reports (`rounds/r1/{A,B,C}/REPORT.md`). Round 1's winner on test:
`r1_C_notes`.
- **Recipe:** pool base + A's rules (`rounds/r1/A/r1_A_pool2.txt`) + C's
  per-candidate notes (`rounds/r1/C/notes.json`, runner
  `rounds/r1/C/run_c.py`).
- **Test, two runs:** F1 58 / 60 % against V4's 52 %, golden 72.7 %.
- **Cost:** ~$1,870 per base against $1,353 for V4.

Reuse the r1 runners (`run_c.py`, `run_b.py`) by calling them or copying
them into your folder. Never edit them in place.

- **D: combine and cut cost (3.1).** Budget $5. Reference
  `r1_C_notes` (and `_rep`).
  1. **Trim `notes.json`** as C recommends:
     - drop the generic 46/47 prefix notes, the maker sentence and the
       Wohlfahrt clause;
     - add a note on 93.19.0 for sports associations.
  2. **Try `max_secondary` 4.** A's winner hit the cap on 8 sites.
  3. **The main cost question:** do A's rules + C's notes carry over to the
     single-list base `ret31_snip10`?
     - It has no extraction call ($222 cheaper) and the best test golden
       so far (74.2 %).
     - Pool-2-specific wording in A's prompt then needs a single-list
       version.
     - Compare against `ret31_snip10` and `r1_C_notes`.
  - Run your best 3.1 variant twice.
- **E: 2.5-lite, last try.** Budget $2. Reference `lite25_v3`.
  - V3 + C's four 94.x notes (`rounds/r1/C/notes94.json`; `run_c.py
    --single`):
    - on golden and multi;
    - combined with B's best post-processing (`run_b.py --sec-quote
      --sec-floor mittel`, or `--sec-floor hoch`). You may need one runner
      that does both: copy, don't edit.
  - 2.5-lite at temperature 0 is deterministic, so no repeat runs are
    needed.
  - Report whether anything beats lite25_v3 by more than noise. B's
    +6 F1 on dev became +1 on test, so be sceptical.

---

## Round r3 (the last round): role F, fix the notes (3.1). Budget $3.

Read first:
- the round log at the end of `research/wz2025/KNOWLEDGE.md`;
- `rounds/r2/D/REPORT.md` and `rounds/r2/E/REPORT.md`.

Two references are equal within noise:
- `r1_C_notes`: pool base `r_pool10p3v2`, A's rules plus C's
  `notes.json`, runner `rounds/r1/C/run_c.py --notes`;
- `o_snippool_notes`: the same recipe on `r_snippool` (pool 1 = snippet
  top 10, pool 2 = area codes); spec in `rounds/orch/`.

Work on **`o_snippool_notes`** (it has the better test golden) and compare
against both references.

1. **Fix the notes rather than drop them.** Start from `rounds/r1/C/notes.json`:
   - a 46/47 note "Verkauf an Privatkunden, auch Direktvertrieb, ist 47",
     without C's generic maker sentence;
   - the Wohlfahrt clause narrowed to an umbrella without own services: a
     Kreisverband with its own care, Kita or advice offers is coded by
     those;
   - the 94.12 note: members are persons, not institutions (libraries,
     schools, clinics → 94.11);
   - E's catalog corrections from `rounds/r2/E/n94b.json`: 94.99.3,
     94.99.4, 94.20, 93.19.0, "not the members' trade code".
2. **Post-processing, simulated on existing results first (free):** drop
   secondary 94 codes when the primary is 94. Run it only if the
   simulation helps on dev for both references.
3. **Soften A's bullet on goods sold with the own service,** so that a
   salon's own shop counts again (firma-0387), only if it costs
   nothing elsewhere.

Rules:
- At most 3 variants. Run the best one twice.
- Report per-document flips (`rounds/r2/D/gdiff.py`, `rounds/r2/E/gdiff.py`).
  A note is kept only if it fixes more than it breaks.

---

## Lite rounds (lr1, lr2): gemini-2.5-flash-lite only

Option (a) was chosen for 3.1: the snippet index with prompt V4 (`ret31_snip10`). Production will therefore give 2.5-lite the snippet candidates too.

**Reference:** `ret25_snip10` (`research/wz2025/retrieval/variants/ret25_snip10.json`: prompt V3, `areas_first`, `r_snip10`, top_k 10, thinking 0; runner `harness/run.py`).

**Report every result at all five levels:** `python research/wz2025/harness/board.py --split dev --levels --only <names>` (L1 Abschnitt … L5 Unterklasse; golden primary and multi main code).

| variant (test) | golden L1 | L2 | L3 | L4 | L5 | multi F1 |
|---|---|---|---|---|---|---|
| ret25_snip10 | 80.4 % | 78.9 % | 73.2 % | 68.6 % | 64.9 % | 39 % |
| lite25_v3 | 78.9 % | 76.8 % | 70.6 % | 65.5 % | 63.4 % | 41 % |
| ret31_snip10 (3.1, the chosen option) | 88.1 % | 87.1 % | 82.5 % | 78.4 % | 74.2 % | 50 % |

On dev, ret25_snip10 scores L1 87.2 % and L5 74.4 %. **2.5-lite's gap to 3.1 starts at L1:** one site in five is placed in the wrong Abschnitt.

### What is already known about 2.5-lite (read the r1/r2 reports for details)

| what | result |
|---|---|
| rule text: A's bullets, "im Zweifel keinen Sekundärcode" | does not move its secondaries |
| self-check fields (gate) | it answers yes to justify its own codes |
| a longer prompt | shifts its primary chaotically (±7 golden documents per edit) |
| thinking 512 | more codes, the same precision, +23 % cost |
| top_k 8, pools | no gain |
| confidence filter, quote per secondary | +6 F1 on dev became +1 on test |
| C's 94 notes | dev +1.5, test −2 |

It is deterministic at temperature 0: an identical rerun gives identical answers, so no repeat runs are needed. **Its dev gains have not survived test so far.**

**Bar for test:** only claim a gain when, on dev, golden L5 is +3 points or more with a sign test p < 0.2, or multi F1 is +4 points or more, with golden L5 no worse than −1. Show the per-document flips.

### Round lr1 roles. Budget $3 each, up to 5 variants each.

- **P, main code and the hierarchy.** Find where 2.5-lite loses L1 and L2:
  - Which Abschnitt does it confuse with which? For example S (94 associations) against the members' trade, G against C (shop against maker), N/M.
  - Try structural changes that help a small model choose the domain first:
    - a schema field for the Abschnitt or Abteilung before the code;
    - candidates grouped under section headings;
    - shorter candidate texts (`detailed`);
    - a one-line definition per section;
    - a two-step answer in one call.
  - Keep V3's secondary behaviour unless you improve it.
- **Q, a prompt written for a small model.**
  - Write a compact German prompt from scratch, not by patching V3. Use the knowledge above:
    - few, concrete instructions;
    - examples rather than rules (C's examples were only ever tested on 3.1);
    - a fixed answer order.
  - Target both golden L1–L5 and multi F1.
  - You may combine it with B's quote per secondary (`rounds/r1/B/run_b.py --sec-quote`).

Use the general rules above:
- dev only;
- your own folder `rounds/lr1/<ROLE>/`;
- spec names `lr1_<ROLE>_...`;
- `NOTES.md` as you go;
- the report as the final message;
- copy runners, never edit others' files.

### Round lr2 (2.5-flash-lite): new base `lr1_Q_k1m`

Read `rounds/lr1/{P,Q}/REPORT.md` first, including the test tables at their ends.
- **The new base:** `lr1_Q_k1m`:
  - prompt `rounds/lr1/Q/q_k1.txt`, candidates `r_snip10`;
  - runner `rounds/lr1/Q/run_q.py --sec-floor mittel`.
- **Its test results:**
  - golden L5 68.0 % against 64.9 % for `ret25_snip10`, L1 82.5 %;
  - multi main L5 68.8 %;
  - F1 39 %;
  - $545 per base.
- **3.1 (`ret31_snip10`) on test:** L1 88.1 %, L5 74.2 %, F1 50 %.

**Lite is deterministic but jumpy:** any edit of a whole prompt moves ±7 golden documents. So:
- every claimed gain must hold on **two paraphrases** (`lr1_Q_k1p` shows how);
- or it must use **P's router pattern**: only documents whose candidates show the conflict get the changed prompt, and the rest keep identical answers. See `rounds/lr1/P/run_p.py` and `sim_router.py`.

The bar for test is unchanged: golden L5 +3 points, or F1 +4 points.

**Budget $3 each, up to 5 variants each.**

- **R, main code on top of Q.**
  - Combine Q's prompt with P's ideas: the `abschnitt` field and section-tagged candidates, routed to documents with a 94 candidate or applied everywhere.
  - Attack the remaining main-code losses:
    - associations whose own areas name the members' trade (Kreishandwerkerschaft, Prüfingenieure);
    - sports federations, which are 93.19 and not 94.11;
    - service Vereine pulled to 94 (a ticket service);
    - a farm with a Hofladen, which is 01 and not 47;
    - shop against maker;
    - 55.x.
  - Use routing by candidate conflicts where it fits: 47 + C-section, 01 + 47, 93 + 94.
- **S, secondaries (F1) on top of Q.** Lite's F1 has been stuck at 37–41 % on test, and every earlier lever failed (see the known table above). Try what has not been tried:
  - a separate small list of "further offers" in free text before any code, mapped to codes afterwards in the same answer;
  - secondaries only from candidates whose own text matches a quoted offer;
  - per-candidate notes for the secondaries lite over-codes;
  - a router that allows secondaries only for documents whose candidates span several Abschnitte.

  Measure every idea on two paraphrases. If nothing passes, say so plainly: that is a valid result.
