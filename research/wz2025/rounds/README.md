# rounds/ — the prompt rounds

> **About the `NOTES.md` files.** They are the research agents' working
> logs, kept as written (apart from removed local paths and session notes)
> as a record of the process: hypotheses, dead ends and costs as they
> happened. The condensed results are the `REPORT.md` files and
> `../KNOWLEDGE.md`.

Step 3 of the lab: improve the judge's prompt and answer format in rounds of
two agents at a time, each in one role. `ROUND_BRIEF.md` is the brief every
agent got; the round log with the test results is in `../KNOWLEDGE.md`.

| round | role | what | judge |
|---|---|---|---|
| r1 | `r1/A/` | rules from the errors | 3.1-flash-lite |
| r1 | `r1/B/` | structure and settings; 2.5-lite's ceiling | both |
| r1 | `r1/C/` | worked examples and per-code "Abgrenzung" notes | 3.1-flash-lite |
| r2 | `r2/D/` | combine the winners and cut cost | 3.1-flash-lite |
| r2 | `r2/E/` | last try on 2.5-lite | 2.5-flash-lite |
| r3 | `r3/F/` | fix the notes against the catalog | 3.1-flash-lite |
| lr1 | `lr1/P/` | main code and the WZ hierarchy | 2.5-flash-lite |
| lr1 | `lr1/Q/` | a compact prompt written for a small model | 2.5-flash-lite |
| lr2 | `lr2/R/` | main code on top of Q's prompt | 2.5-flash-lite |
| lr2 | `lr2/S/` | secondary codes on top of Q's prompt | 2.5-flash-lite |
| — | `orch/` | the orchestrator's own variants (`o_*`) and the final note set | 3.1 / 2.5 |

## Protocol

- Agents tune on the **dev** split only. The orchestrator measures the best
  variants of a round on **test**, paired against the round's reference
  (`harness/board.py`, exact sign test), and writes the round log.
- Each role has a budget in dollars; every paid run goes through
  `harness/lab.py`, which records it in `../ledger.jsonl` and refuses to pass
  the lab's cap (`../budget.json`, $60; about $35 spent in total).
- **Stop rule:** no test gain above noise two rounds running, or the cap is
  spent, or three rounds. Rounds r1–r3 stopped on the first condition; the
  two lite rounds lr1–lr2 ran afterwards for 2.5-flash-lite alone.
- Every role folder holds `REPORT.md` (the agent's final message, saved by
  the orchestrator), `NOTES.md` (its running log), the variant specs and
  prompt templates it measured, and its analysis scripts. Their answers are
  in `../results/<variant>/`, so every number in the reports can be
  recomputed with `harness/board.py`.

## Not shipped

The raw model answers (`*/raw/*.jsonl`): they quote the site texts. Analyses
that read them and the runners (`run_*.py`, which call the Gemini API and
need the site texts) are kept as the record of what was run; their module
docstrings say what they need.
