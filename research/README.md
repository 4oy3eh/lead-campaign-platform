# research/

Research behind features of the app, kept apart from the app code. Each
folder is self-contained: its own README, data, tools and tests. The code
passes the same quality gate as the app (`mise run check`).

Company domains are pseudonymized for publication (`firma-0001.example`, one
pseudonym per domain across all files); the mapping to the real domains is not
part of the repository.

| folder | what |
|---|---|
| [`wz2025/`](wz2025/README.md) | Assigning the official German industry code (WZ 2025) to a company from its website: reference labels, retrieval and judge experiments, results. Shipped as `enrichment/wz_classifier/` |
