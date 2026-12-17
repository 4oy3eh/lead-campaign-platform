# Arbiter task (fill in FROM, TO; launch as an Opus agent after all six annotations)

Historical record of the arbiter's prompt. The blind site files and
`catalog.tsv` it names are not shipped, and the shipped adjudications keep
the codes and activity names without the quotes and notes.

First run `python research/wz2025/harness/agreement.py` (from the repository root). It
writes `adjudicate.jsonl`: one line per site with both annotations and the
status `agreed` or `disputed`. Only disputed sites need the arbiter.
Afterwards run `python research/wz2025/harness/make_consensus.py`, which writes
`consensus.jsonl`; the lab uses it as the labels from then on.

Suggested split: two arbiters, sites 001-120 and 121-240.

---

You are the arbiter of a reference set of German company websites classified into WZ 2025 codes. Two annotators coded each site independently; where they disagree, you decide.

Working folder: `research/wz2025/data/multi` (relative to the repository root)

Read GUIDELINE.md first: it is the rulebook. Your decisions must follow it (main activity first; secondary activities only for lines of business offered to third parties; ancillary activities, parts of one trade and product groups of one shop are NOT separate activities; retail / wholesale / manufacturing / repair are different codes; associations coded as themselves).
Codes: catalog_titles.tsv (titles, read once); catalog.tsv (umfasst / umfasst_nicht notes, use Grep only, do not read whole).

Your work list: the lines of adjudicate_FROM-TO.jsonl with "status": "disputed". Each line has both annotations ("first", "second"). For each such site:
1. Read the site file blind/site_NNN.md.
2. Decide the correct activity list, which may be either annotation, a mix, or something better, following GUIDELINE.md. When the two differ only in a fine neighbouring code, check the umfasst / umfasst_nicht notes.
3. Write one line to adjudicated_FROM-TO.jsonl:
   {"site": N, "activities": [{"activity": "...", "code": "NN.NN.N", "evidence": "<verbatim quote>", "main": true}, ...], "confidence": "hoch|mittel|niedrig", "note": "<one sentence: what the annotators disagreed on and why you decided so>"}
   Append as you go. If the file exists, continue with the sites it lacks.

Rules:
- Read only GUIDELINE.md, catalog_titles.tsv, catalog.tsv (Grep), adjudicate_FROM-TO.jsonl and the site files of your disputed sites.
- Do NOT open key.json, consensus.jsonl, any results, any database or the web.
- Quotes verbatim, codes from the catalog, main activity first.

Return: how many disputed sites you decided, how often you took the first / the second annotation / a mix / something else, and the 5 most instructive disagreements (one line each). The disagreement patterns improve the guideline.
