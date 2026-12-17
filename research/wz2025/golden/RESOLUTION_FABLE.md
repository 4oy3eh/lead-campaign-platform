# Three-way dispute resolution (Fable = blind tie-breaker, priority)

Docs: 56 | fable+opus: 38 | fable+sonnet: 12 | all three: 0 | fable unique: 5 | fable empty: 1

| DOC | Opus | Sonnet | Fable | conf | Status | Resolution | near-miss |
|---|---|---|---|---|---|---|---|
| 001 | 10.13.9 | 47.22.0 | 10.13.9 | mittel | fable+opus | 10.13.9 |  |
| 007 | 94.11.0 | 94.12.0 | 94.11.0 | hoch | fable+opus | 94.11.0 |  |
| 018 | 49.11.0 | 49.12.0 | 49.12.0 | mittel | fable+sonnet | 49.12.0 |  |
| 021 | 62.20.1 | None |  | niedrig | fable_empty |  |  |
| 028 | 10.71.0 | 47.24.0 | 10.71.0 | mittel | fable+opus | 10.71.0 |  |
| 030 | 55.20.1 | 55.90.0 | 55.20.2 | niedrig | fable_unique | 55.20.2 | same Klasse (4-digit) |
| 040 | 94.12.0 | 94.99.1 | 94.12.0 | hoch | fable+opus | 94.12.0 |  |
| 041 | 84.30.0 | 65.12.1 | 84.30.0 | hoch | fable+opus | 84.30.0 |  |
| 052 | 85.59.1 | 85.59.9 | 59.11.2 | niedrig | fable_unique | 59.11.2 | different branch |
| 060 | 96.99.3 | 85.59.9 | 96.99.3 | mittel | fable+opus | 96.99.3 |  |
| 082 | 94.12.0 | 94.99.9 | 94.12.0 | hoch | fable+opus | 94.12.0 |  |
| 098 | 10.91.0 | 46.21.0 | 10.91.0 | mittel | fable+opus | 10.91.0 |  |
| 105 | 56.11.1 | 55.10.4 | 55.10.3 | mittel | fable_unique | 55.10.3 | same Klasse (4-digit) |
| 109 | 94.99.9 | 96.30.2 | 94.99.9 | mittel | fable+opus | 94.99.9 |  |
| 138 | 93.19.0 | 93.12.0 | 93.19.0 | mittel | fable+opus | 93.19.0 |  |
| 139 | 01.21.0 | 11.02.0 | 01.21.0 | mittel | fable+opus | 01.21.0 |  |
| 146 | 58.29.0 | 62.10.3 | 62.10.3 | mittel | fable+sonnet | 62.10.3 |  |
| 147 | 01.21.0 | 11.02.0 | 01.21.0 | hoch | fable+opus | 01.21.0 |  |
| 148 | 47.92.2 | 47.81.1 | 47.81.1 | mittel | fable+sonnet | 47.81.1 |  |
| 162 | 47.55.1 | 47.55.9 | 47.55.1 | mittel | fable+opus | 47.55.1 |  |
| 176 | 94.99.1 | 94.11.0 | 94.99.1 | mittel | fable+opus | 94.99.1 |  |
| 178 | 55.10.1 | 55.10.3 | 55.10.1 | hoch | fable+opus | 55.10.1 |  |
| 185 | 94.99.1 | 94.12.0 | 94.12.0 | hoch | fable+sonnet | 94.12.0 |  |
| 191 | 88.99.3 | 94.99.9 | 88.99.3 | mittel | fable+opus | 88.99.3 |  |
| 208 | 94.99.1 | 94.12.0 | 94.12.0 | hoch | fable+sonnet | 94.12.0 |  |
| 209 | 86.22.0 | 47.74.2 | 86.22.0 | mittel | fable+opus | 86.22.0 |  |
| 211 | 94.11.0 | 94.12.0 | 94.11.0 | hoch | fable+opus | 94.11.0 |  |
| 220 | 55.20.2 | 55.10.4 | 55.20.2 | mittel | fable+opus | 55.20.2 |  |
| 231 | 55.10.1 | 55.10.2 | 55.10.2 | mittel | fable+sonnet | 55.10.2 |  |
| 242 | 10.11.2 | 10.11.9 | 10.11.1 | niedrig | fable_unique | 10.11.1 | same Klasse (4-digit) |
| 245 | 94.99.9 | 94.91.0 | 94.99.9 | mittel | fable+opus | 94.99.9 |  |
| 249 | 56.11.1 | 56.11.2 | 56.11.1 | mittel | fable+opus | 56.11.1 |  |
| 251 | 90.12.0 | 23.41.0 | 90.12.0 | niedrig | fable+opus | 90.12.0 |  |
| 261 | 94.11.0 | 94.12.0 | 94.11.0 | hoch | fable+opus | 94.11.0 |  |
| 274 | 85.59.1 | 85.59.9 | 94.99.9 | niedrig | fable_unique | 94.99.9 | different branch |
| 285 | 93.19.0 | 93.12.0 | 93.19.0 | mittel | fable+opus | 93.19.0 |  |
| 286 | 56.11.1 | 55.10.3 | 56.11.1 | mittel | fable+opus | 56.11.1 |  |
| 296 | 01.21.0 | 11.02.0 | 01.21.0 | hoch | fable+opus | 01.21.0 |  |
| 300 | 94.99.1 | 94.99.9 | 94.99.1 | mittel | fable+opus | 94.99.1 |  |
| 304 | 94.99.1 | 94.12.0 | 94.12.0 | hoch | fable+sonnet | 94.12.0 |  |
| 317 | 47.82.0 | 47.63.2 | 47.82.0 | mittel | fable+opus | 47.82.0 |  |
| 322 | 94.11.0 | 84.13.0 | 94.11.0 | hoch | fable+opus | 94.11.0 |  |
| 324 | 47.78.9 | 47.55.9 | 47.78.9 | mittel | fable+opus | 47.78.9 |  |
| 328 | 62.10.3 | 62.10.9 | 62.10.3 | mittel | fable+opus | 62.10.3 |  |
| 334 | 94.99.9 | 88.99.9 | 88.99.9 | mittel | fable+sonnet | 88.99.9 |  |
| 342 | 90.31.3 | 59.14.0 | 59.14.0 | niedrig | fable+sonnet | 59.14.0 |  |
| 347 | 55.10.3 | 55.10.4 | 55.10.3 | mittel | fable+opus | 55.10.3 |  |
| 357 | 55.10.4 | 55.20.2 | 55.10.4 | mittel | fable+opus | 55.10.4 |  |
| 358 | 94.11.0 | 94.12.0 | 94.11.0 | hoch | fable+opus | 94.11.0 |  |
| 359 | 55.10.4 | 55.20.2 | 55.20.2 | mittel | fable+sonnet | 55.20.2 |  |
| 362 | 49.11.0 | 49.12.0 | 49.11.0 | mittel | fable+opus | 49.11.0 |  |
| 364 | 86.23.0 | 86.22.0 | 86.23.0 | mittel | fable+opus | 86.23.0 |  |
| 369 | 93.12.0 | 93.19.0 | 93.19.0 | mittel | fable+sonnet | 93.19.0 |  |
| 375 | 56.11.1 | 56.21.0 | 56.21.0 | mittel | fable+sonnet | 56.21.0 |  |
| 377 | 94.11.0 | 94.99.9 | 94.11.0 | niedrig | fable+opus | 94.11.0 |  |
| 379 | 56.11.1 | 56.11.3 | 56.11.1 | hoch | fable+opus | 56.11.1 |  |

## Fable-unique cases (operator: glance at these)

Fable's notes are translated from German; the label files ship without them.

### DOC 021 — https://firma-0114.example
- opus: `62.20.1` | sonnet: `None` | fable: `` (niedrig, )
- Fable's note (translated): A bare country-selector shell with no description of any activity. The brand name suggests IT consulting (62.20.1), but the document itself carries no business signal.

### DOC 030 — https://firma-0306.example
- opus: `55.20.1` | sonnet: `55.90.0` | fable: `55.20.2` (niedrig, same Klasse (4-digit))
- Fable's note (translated): Mixed castle business: group guest house (accommodation), conference packages for company seminars and a wedding venue. 55.90.0 as an alternative accommodation code; the weight of the business lines is not certain from the text.

### DOC 052 — https://firma-0472.example/
- opus: `85.59.1` | sonnet: `85.59.9` | fable: `59.11.2` (niedrig, different branch)
- Fable's note (translated): Non-profit education association with media production; the weight between film production (59.11.2) and education (85.59.x) can hardly be decided from the very thin text.

### DOC 105 — https://firma-0616.example
- opus: `56.11.1` | sonnet: `55.10.4` | fable: `55.10.3` (mittel, same Klasse (4-digit))
- Fable's note (translated): Restaurant plus guest house = inn (55.10.3). Very thin text; 56.11.1 as the primary with the guest house as a secondary activity would be just as defensible.

### DOC 242 — https://firma-0576.example
- opus: `10.11.2` | sonnet: `10.11.9` | fable: `10.11.1` (niedrig, same Klasse (4-digit))
- Fable's note (translated): Contract slaughtering of cattle, pigs, sheep, goats and horses with no visible focus — 10.11.1 chosen as the most likely main kind, 10.11.2/10.11.9 equally plausible. Sausages/salads of its own making (10.13.9) and a farm shop (47.22.0).

### DOC 274 — https://firma-0421.example
- opus: `85.59.1` | sonnet: `85.59.9` | fable: `94.99.9` (niedrig, different branch)
- Fable's note (translated): Borderline between a civil-society association (94.99.9) and an education provider (85.59.x): school workshops, adult-education and corporate formats; a sustainability festival with a conference → 82.30.0.
