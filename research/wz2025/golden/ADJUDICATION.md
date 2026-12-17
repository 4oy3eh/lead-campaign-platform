# Phase A — dispute adjudication complete (56/56)

Protocol: Opus and Sonnet labeled all 400 documents independently. The 56 documents
where they disagreed went to **Fable as a blind third annotator** (`BLIND_DISPUTES.md`
carried the documents only — no prior labels, verified by grep). 50 disputes closed by
2-of-3 majority; the remaining 6 were adjudicated by the operator against the live sites.

*Import note (2026-12-02): the document texts (`docs_*.md`, `BLIND_DISPUTES.md`) are
not shipped, and the label files keep codes and confidence only: their verbatim
quotes (`evidence`) and free-text notes were removed, because they quote scraped
site text. The decisions below are unchanged.*

## Final score over the 56 disputes

| Annotator | Correct | Share |
|---|---|---|
| Opus | 38 | 68 % |
| Sonnet | 13 | 23 % |
| Nobody exactly right | 5 | 9 % |

**"Opus is always right" would have set the wrong ground truth on 18 of 56 documents.**
Opus is the strongest single reader by a wide margin, but not an oracle — the third
blind vote plus operator adjudication was load-bearing.

## Two classifier failure modes discovered (feed into judge prompt v2, phase C)

**1. Name anchoring beats activity evidence.** DOC 242 (`firma-0576.example`):
all three annotators assigned slaughtering (10.11.x) because the company is called
*Muster-Schlachthof* (invented stand-in for its real name). The document's own product list — ~27 cooked sausages, 12 raw
sausages, 9 hams, salads, grill range — is overwhelmingly **meat processing** (10.13.9).
The judge prompt must state that the company name is weaker evidence than the
enumerated products and services.

**2. Asset anchoring beats revenue model.** DOC 030 (`firma-0306.example`): all three
read "castle + overnight stays" as accommodation (55.x). The actual business is renting
the venue for seminars and weddings with equipment and full catering, while lodging is
partly brokered at other addresses — i.e. 68.20.2. The prompt should ask what the
customer *pays for*, not what the company *owns*.

## Extractor bug found (site_extractor backlog, not a classification issue)

DOC 021 (`firma-0114.example`) crawled to a bare country-selector shell:
`TITLE: Select a Country`, no activity text. The real About page describes SAP
consulting, implementation and managed services (ground truth 62.20.1 + 62.20.2).

**Country/language selector splash pages are systematic on multinational sites** — every
large multi-country company in the corpus is at risk of crawling to an empty shell.
`discover_target_links` should follow the DE/language variant. Until then this document
is excluded from classification scoring as `status=empty` (labeling it 62.20.1 would
penalize the classifier for not hallucinating what the document never contained).

## Depth carries real information

DOC 052 (`firma-0472.example`) needed **85.59.2** (Berufliche Erwachsenenbildung), decided by one
detail no annotator weighted: the coaching is AZAV-certified under § 45 SGB III and
funded 100 % by Agentur-für-Arbeit vouchers. Opus took 85.59.1 (general/political adult
education), Sonnet 85.59.9 (n.e.c.), Fable 59.11.2 (film production — the studio is the
method, not the business). Three different answers, all wrong, one correct 5-digit code.
This is direct evidence that the fifth digit is not decoration.

## Artifacts

- `labels_fable.jsonl` — 56 blind third-annotator labels
- `labels_operator.jsonl` — 6 operator adjudications (all codes verified against the 983-code catalog; the written reasoning is not shipped)
- `resolution_fable.jsonl` / `RESOLUTION_FABLE.md` — three-way comparison and majority resolution
- `BLIND_DISPUTES.md` — the blind worklist Fable saw (not shipped: scraped site text)

## Caveat on the annotator ceiling

The previously reported ceiling of 86.1 % was measured on documents where two readers
agreed. On this hard tail, the models got **1 of 6 exactly right** (Sonnet on DOC 274).
Treat 86.1 % as optimistic: the disputed documents are disputed for real reasons, and
resolving them pulls measured accuracy down, as predicted before adjudication.
