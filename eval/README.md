# `eval/` — measuring what the filters do, instead of arguing about it

One person reading a sample and judging "this document should not have been
deleted" finds individual faults in `enrichment/site_extractor`, but cannot say
what the extractor's precision *is*, how much a threshold change costs, or
whether a second reader would agree with the first.

This package is the toolkit for turning that into numbers. It draws a stratified
sample from the crawl cache and renders it as labelling sheets. Once the sheets
are filled, it checks an LLM judge against the hand labels, reweights the
metrics to corpus priors, and replays a changed filter over the stored documents
to answer

> raising `signal_threshold_words` from 5 to 8 deletes **N** real companies to
> remove **M** junk documents

in a second rather than in a day of reading.

**It measures the extractor. It never changes it.** Read-only against
PostgreSQL, and the only things it writes are its own files under `golden/` and
`reports/`.

## The loop

```bash
python -m eval.run_eval sample --n 300      # draw a blind worklist + reading sheet
#   fill in eval/golden/sheet_doc_quality.txt
python -m eval.run_eval ingest --annotator NK
python -m eval.run_eval judge               # same documents, labelled by Gemini
python -m eval.run_eval calibrate           # judge vs human, held-out only
python -m eval.run_eval score               # extractor vs human, corpus-weighted
python -m eval.run_eval whatif --signal-threshold 8
```

Only `sample` touches the database. Everything after it runs off the files that
step wrote, which is what makes a run reproducible and the tests offline.

## Files

| Path | What it is |
|---|---|
| `golden/worklist_<task>.jsonl` | The blind sample: website, stratum, weight, split, language, text |
| `golden/sheet_<task>.txt` | The same documents as a fill-in-the-blanks text file — the annotator's interface |
| `golden/<task>.jsonl` | **The golden set.** Where `ingest` writes the hand labels from the filled sheets: one JSON line per judgement, in a text file that diffs cleanly |
| `reports/snapshot_<task>.jsonl` | Full `CompactSiteDoc` for the sampled sites, so scoring and simulation never need the database again |
| `reports/judged_<task>.jsonl` | The judge's labels |
| `reports/sample_meta_<task>.json` | Seed, size, holdout share, corpus census — how to draw this sample again |

**The shipped `golden/` files are synthetic.** `worklist_doc_quality.jsonl` holds
25 invented documents (`.example` domains, Muster/Beispiel names, fake phone
numbers and IBANs) and the five `sheet_doc_quality_NN.txt` are its render
(`sheet --chunk-size 5`). They cover the three statuses (ok, empty, junk), each
named junk kind and the usual Impressum shapes, so `sheet`, `ingest` and `judge`
run on them. The real worklist, 300 site texts with personal data, is kept
privately and is not in the repository. The counts quoted below describe that
worklist and the crawl cache it was drawn from, not the shipped set.
`test/test_eval_shipped_sets.py` fails if a real domain is written over them.

## Modules

| File | Public API | Purpose |
|---|---|---|
| `tasks.py` | `Task`, `LabelField`, `DOC_QUALITY_TASK`, `get_task` | What a labelling task is: its questions, the Gemini response schema derived from them, its prompt, and how a reply is parsed. The seam that makes the harness reusable for WZ codes later |
| `labels.py` | `LabelRecord`, `read_labels`, `write_labels`, `merge_labels`, `index_by_website`, `render_sheet`, `parse_sheet` | The label store (JSONL files, never the DB) and the human sheet it is filled in through |
| `sampler.py` | `stratify`, `SampleItem`, `stratum_key`, `junk_border`, `stratum_sizes`, `clip` | Stratified, deterministic, weighted sampling from the cache |
| `judge.py` | `GeminiJudge`, `JudgeUsage`, `prompt_version` | The LLM judge over the task's schema, with token/cost accounting. Asks through the app's retry engine (`shared.llm.retry.run`) over its keys as an ordered failover list (key 1 first; a limit moves to the next key), each client with a timeout |
| `replay.py` | `current_status`, `stale_count` | What the extractor would say about a stored document **today**. Everything here replays the verdict instead of reading `site_crawl_cache.status` |
| `frame.py` | `load_facts`, `keep`, `apply`, `host_of` | Which cached sites are worth a reader's time: the legacy-exclusion and chain-host rules |
| `metrics.py` | `Observation`, `cohen_kappa`, `per_class`, `field_report`, `DamageCase`, `damage` | Agreement (unweighted) and corpus rates (weighted) |
| `ci.py` | `bootstrap`, `Interval`, `census_strata` | Stratified percentile bootstrap: every headline figure gets a 95 % interval, so a rare class cannot report false precision |
| `whatif.py` | `LabelledDoc`, `Scenario`, `simulate`, `status_under` | Replays a hypothetical config over the stored documents |
| `run_eval.py` | `main` | The CLI above |

## How the first worklist was drawn

```bash
python -m eval.run_eval sample --n 300 --statuses ok,empty,junk \
    --exclude-legacy --max-host-companies 5
```

300 of 1,300 documents, 15 strata, 120 held out. The frame flags are recorded in
`reports/sample_meta_doc_quality.json`, because they change what every figure is
*about*: this is a statement about small-business leads, not about the whole
cache.

- `--statuses ok,empty,junk` leaves out `dead`, which has no text to read.
- `--exclude-legacy` drops the 28 sites where **every** company carries
  `is_excluded`. Handle with care — the flag is legacy and noisy: of the
  thirteen it hit in an earlier sample, three were organisations that are valid
  leads (a *Unterhaltungsverband* filed under "Legal/Law firm", a
  health insurer and a municipal social service filed under "No website").
- `--max-host-companies 5` drops the 156 chain and franchise pages: one host
  carrying more than five companies is a branch directory, not a lead.
  `rossmann.de` carries 1,914, `facebook.com` 450, Fitness First 73.

## The four decisions everything else follows from

**Stratify, then reweight.** Junk is about 1 % of the cache, so 300 random
documents contain two or three of it and any precision computed on them is
noise. The sampler visits strata round-robin — status × signal-score band ×
"near a junk threshold" — so rare strata are read properly, and gives each
sampled document a weight (`stratum size / documents drawn from it`) that
metrics multiply by to state a corpus figure. Weights sum back to the corpus.
Skip the weighting and every rate reported is the sample's, not the corpus's.

**Blind.** Neither the sheet nor the judge prompt carries the extractor's status,
signal score or junk verdict — a reader shown the machine's answer agrees with
it. The machine's verdict enters only in `score`, when the two are compared.

**Held out.** The sampler sets part of every worklist aside as `holdout`, so the
judge's prompt can be tuned on the rest. `calibrate` compares the judge with the
hand labels on the holdout by default, and warns when another split is chosen: a
kappa measured on the tuning set is the judge grading its own homework.

**Separate labels for separate questions.** `is_real_business` and
`has_classifiable_signal` are asked apart on purpose. The previous round's
lesson was that *identifiability ≠ classifiability*: a document can name the
company perfectly and still carry nothing that places it in a taxonomy, and a
filter tuned on the first question silently destroys the second.

## Known limits — read before quoting a number

- **Read the interval, not the point estimate.** `calibrate` and `score` print a
  95 % bootstrap band beside each headline number, resampled *within* strata so a
  censused stratum contributes no sampling error. Junk is 1.3 % of the frame, and
  the variance of kappa is driven by the minority class, not by the total: with
  a handful of junk documents in the held-out split the band can be wider than
  0.30, which `calibrate` says out loud. The published thresholds for an LLM
  judge are kappa ≥ 0.6 to be usable and ≥ 0.8 for production — read against the
  lower bound, not the estimate.

- **The cache's `status` column is not the current filters.** A row keeps the
  verdict it was written with, and the filters have moved: 78 of the 1,300
  documents in the current frame carry a status today's code does not reproduce
  (40 `junk`→`ok`, 37 `empty`→`ok` since the size threshold fell from 40 to 5,
  1 `ok`→`junk` now that hijacked domains are caught). Every part of this
  package replays the verdict over the stored text instead; `sample` and `score`
  print how many rows disagree. The column will keep drifting until the cache is
  re-crawled — that is `site_extractor`'s decision, not the harness's.

- **One annotator.** Cohen's kappa needs two raters. With one, the honest
  substitute is a blind *re-label* of a subsample after time has passed:
  `ingest --round 2` stores it as a separate judgement, and `calibrate`-style
  agreement between rounds 1 and 2 is intra-annotator consistency, an upper
  bound on how much any single label can be trusted. With a second person,
  label the same subsample under a different `--annotator` and read it as
  inter-annotator agreement instead.
- **`dead` cannot be judged from the cache.** A dead document has no text, so
  its stratum can only be read by visiting the site — and the judge, shown an
  empty document, answers `empty` rather than `dead` every time. Roughly a fifth
  of the current cache (331 of 1,815) is `dead`. Pass
  `sample --statuses ok,empty,junk` to leave it out, which is how the
  worklist was drawn: an earlier draw, before the frame filters, took 300 of
  1,484 documents (17 strata), the current one 300 of 1,300 (15 strata). The
  chosen filter is recorded in `reports/sample_meta_<task>.json` alongside the
  seed.
- **`render_threshold_words` is not simulable.** It decides whether to re-fetch
  a page with a browser, so answering it needs a re-crawl, not a replay.
  `whatif` covers only decisions taken after the text was assembled.
- **Language is mostly unknown in older rows.** `CompactSiteDoc.language` was
  added on 2026-08-22, so documents crawled before it show `?`. Neither reader
  penalises a document for its language, which is the point of showing it.
- **Cost.** The judge's list-price estimate is printed after every pass. At
  gemini-2.5-flash-lite prices, judging the whole cache is under a dollar; the
  line exists so a tenfold change shows up in the log rather than on a bill.

## Adding a task

Declare its fields in `tasks.py`, write its prompt in `prompts/`, register it in
`TASKS`. The sampler, the label store, the judge, the metrics and the CLI need
no changes — `--task <name>` selects it. `WZ_CODE_TASK` is deliberately still
`None`: its label set follows the classifier's output shape, which does not
exist yet.

## Tests

`test/test_eval_{sampler,labels,metrics,whatif,judge,run_eval,shipped_sets}.py` — all offline.
The judge tests replace the SDK with a stub; the CLI tests drive
ingest/score/whatif/calibrate over temporary files.
