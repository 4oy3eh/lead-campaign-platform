# site_extractor/ — one compact document per company website

Turns a lead's website into a single dense, structured text block that is small
enough to embed, cheap enough to store one row per site, and complete enough to
answer "what does this business actually do".

Built as the input stage for the WZ 2025 industry classification
(deep-crawl → compact text → embedding retriever → LLM judge). The existing
[`../page_distill.py`](../page_distill.py) solves a different problem — it
shapes HTML for a Gemini prompt — and is left untouched; migration and its
removal are a separate, later step.

## Layers

A scraper is two layers, and only the second one is rebuilt here:

| Layer | Owner | Status |
|---|---|---|
| Fetch — get the HTML past WAFs | [`shared/http_fetcher.py`](../../shared/http_fetcher.py) | **unchanged**, reused as-is |
| Extract — get the meaning out | this package | new |

`http_fetcher` keeps its 3-pass bypass (minimal headers → browser headers →
curl_cffi Chrome TLS impersonation) and its 5 MB body cap. Neither httpx nor
Playwright offers that, which is why the fetching layer was left alone.

One part of it was changed, deliberately: the charset. The fetcher trusts the
Content-Type charset only when the header names one and otherwise reads the
page's own `<meta charset>`. `response.encoding` cannot serve here: `requests`
never leaves it empty — with no charset in the Content-Type it returns
ISO-8859-1, the HTTP/1.1 default — so German sites serving UTF-8 under a bare
`Content-Type: text/html` would arrive as mojibake. This module only ever
receives already-decoded `str` and could not repair that downstream; 3 of 45
live sites in a sample serve UTF-8 that way.

## Files

| File | Public API | Purpose |
|------|-----------|---------|
| `models.py` | `CompactSiteDoc`, `PageFetch`, `PageStructure`, `ExtractConfig`, `TargetLinks`, `content_hash`, `TARGET_ROLES`, `STATUS_*` | The data contracts every other module speaks. Pure dataclasses — no Qt, no DB, no network |
| `parse.py` | `parse_structure`, `discover_target_links`, `extract_js_links` | selectolax (lexbor): title, meta description, JSON-LD `@type`, H1-H3, body text, and deterministic AI-free discovery of Impressum / Leistungen / Über uns / Kontakt links |
| `assemble.py` | `assemble_document`, `render_text`, `signal_score`, `unique_line_ratio`, `detect_junk`, `judge_status`, `parked_by_redirect`, `condense_impressum`, `segments`, `text_units`, `marker_share`, `HEADING_JOINER` | Builds the `CompactSiteDoc` and decides whether it says anything worth classifying |
| `fetch.py` | `fetch_page`, `render_page`, `close_session`, `playwright_available`, `BrowserSession` | Retrieval: a thin wrapper over `shared/http_fetcher`, plus an optional Chromium render for pages that only exist after JavaScript runs |
| `crawler.py` | `crawl` | The funnel: fetch, escalate if needed, follow the worthwhile links, assemble. Never raises |
| `cache.py` | `crawl_cached`, `load`, `store`, `to_json`, `from_json`, `is_stale` | PostgreSQL persistence: one row per website, so a re-run reads the verdict instead of re-crawling |
| `content.py` | `extract_main_text`, `body_text_fallback`, `cap_words` | trafilatura: the readable body of a page with navigation, banners and footers removed. Falls back to plain body text when trafilatura finds nothing or raises |

All planned modules are in place.

## Why selectolax and trafilatura

`parse.py` runs on every page of every site across a 1.2M-row database, so
parser cost is the budget — selectolax's lexbor backend is roughly an order of
magnitude cheaper than BeautifulSoup for the same queries. trafilatura (used by
`content.py`) does boilerplate removal properly, which is the part hand-written
regex has never done well here.

Both take **already-decoded `str`**. Decoding happens once, in the fetcher;
parsers must never re-guess an encoding.

## Link discovery, without a model

`discover_target_links` scores every anchor per role and keeps the best:

* **3** — a path segment *is* the keyword (`/impressum`, `/de/impressum/`, `/impressum.html`)
* **2** — a path segment *contains* it (`/blog/unsere-leistungen-2019`)
* **1** — only the visible link text matches (`Rechtliches`)
* **+1** — the anchor sits in a `header`, `nav` or `footer`

So a real `/leistungen/` always beats a blog post that merely mentions
Leistungen. Also rejected:

* **off-host links** — a franchise site must not inherit its franchisor's Impressum;
* **`mailto:`/`tel:`/`javascript:`/fragment-only links**;
* **anything resolving back to the page itself** — one-page sites navigate with
  `/#leistungen`, and with the fragment stripped every entry became the
  homepage already in hand, so the crawler would have spent its whole page
  budget re-fetching it;
* **site machinery** — `login`, `warenkorb`, `suche`, `wp-admin` and friends,
  matched on whole path tokens because German compounds break substring
  matching both ways (`/mein-konto/` must be caught, `/sparkasse/` must not).
  A live site's "Leistungen" link really did resolve to `/login/`.

`extract_js_links` recovers navigation that page builders hide in JavaScript
(Divi's `et_link_options_data` array, `window.open` calls) — on those sites the
static `<a href>` set is missing exactly the links that matter. The patterns are
ported from the production heuristics in `page_distill.find_links_heuristic`.

## Main-text settings, and why

`extract_main_text` runs trafilatura in its **default** balance with
`include_tables=True`.

`favor_precision` was tried first and rejected on evidence: on live German SMB
sites it discards most of the page. A Spenglerei on a page builder yielded 14
words in precision mode against 106 in the default one — and those 14 words
were a sidebar, not the business description. A physiotherapy practice lost
265 → 324, a pizzeria 213 → 242. Precision mode is tuned for article pages;
this corpus is small-business sites whose content lives in styled `div` blocks
and sliders, which it reads as boilerplate. On the clean reference fixture both
modes return the identical 79 words, so the looser setting costs nothing where
precision was working.

Tables are kept for the same reason: dropping them cost about 20 % of the
usable words on a consultancy homepage (442 → 353), German service lists being
commonly tabular.

The page is parsed **whole**. An input cap was tried and removed: on a 1 MB
Verband page the cut landed inside an unclosed element, the parser swallowed
the remainder, and 2,978 words of body text extracted to nothing. It was not
even faster — malformed truncated markup cost trafilatura 0.25 s against 0.14 s
for the full document, and at the fetcher's 5 MB ceiling the two parsers need
0.05 s and 0.28 s. Accessibility skip-links are dropped and every line is
trimmed at both ends, since indentation alone made duplicate headings look
distinct.

`deduplicate` stays **off**. It is backed by a process-wide LRU cache, so
turning it on would make one page's output depend on which pages happened to be
crawled before it — non-deterministic across parallel workers.

On the reference fixture the module keeps every line of business prose and the
service list, and drops `Startseite`, `Referenzen`, `Datenschutz`, `AGB`, the
chamber-of-commerce link and `Nach oben` — that contrast is the module's
reason to exist, and it is asserted in the tests.

## Section order, and what is left out

`TITLE → META → H1-H3 → LEISTUNGEN → UEBER → HOME`

Densest first. Measured over 767 live documents as the share of each section's
vocabulary unique to a single document: TITLE 36 %, META 22 %, H1-H3 20 %,
LEISTUNGEN 18 %, UEBER 17 %, HOME 16 %, IMPRESSUM 12 %, schema.org types 3 %.

Order matters because a consumer with a token limit truncates the tail, and
`gemini-embedding-001` caps one input at 2,048 tokens — which the median
document does not reach but the 90th percentile does.

**schema.org types are not rendered.** Over 1,000 sites they proved
overwhelmingly generic (`WebSite` 227, `WebPage` 171, `BreadcrumbList` 157),
with an industry-bearing type — `LocalBusiness`, `Pharmacy`, `Hotel`,
`Restaurant` — on roughly 6 %. They remain on `CompactSiteDoc.jsonld_types`
for any rule that wants them; they simply do not earn tokens in the embedded
text.

**The Impressum is fetched, condensed and stored — but never embedded.** It
answers "who is this legally", not "what do they do": the least distinctive
prose in the document at 12 % unique vocabulary, while taking 31 % of its
length. Leaving it out cuts the mean document 29 %, lifts the share fitting a
2,048-token window from 79 % to 89 %, and takes one corpus-wide embedding pass
from $103 to $73. It stays on `CompactSiteDoc.impressum`, where it is the input
for CEO and company-name extraction.

Only four documents in 376 changed verdict as a result, from `ok` to `empty` —
sites whose only substantial text *was* the legal notice, which is nothing to
classify an industry on anyway.

**The rendered text is one view, not the document.** Every section survives the
cache round-trip on its own field, so a later step — a WZ classifier that is
unsure about a thin document, say — can compose a fuller text from `home` and
`impressum` without re-crawling anything. That fallback needs no change here.

**The homepage stays in the text by default.** It can be dropped when
`home_is_covered` holds — an identifying title, a meta description, headings,
and at least one of the services or about pages — but that is behind
`extractor.drop_home_when_covered`, off unless you ask for it.

Dropping it was tried and measured over 100 documents where the rule fires:

| | |
|---|---|
| Tokens saved | 670 per document, 55 % of the document's size |
| Cost of keeping it | **+$21** across the whole corpus, +$231 at 4M documents |
| Homepage vocabulary found **nowhere else** in the document | **62 % mean, 72 % median** |
| Documents where over half the homepage vocabulary is novel | **79 %** |

The novel words are not filler. An earthworks contractor's homepage was the
only place carrying *Abrollcontainer*, *Baugruben*, *Abriss*; a district waste
authority's the only place with *Abfallwirtschaftskonzept* and
*Altkleidercontainer*; a car wash's the only place with *Abledern* and
*Abscheidung*. Those are precisely the words an industry classifier needs.

Turn the flag on only when the embedding model's input limit makes truncation
the bigger loss — with an 8,192-token window it never is.

## Judging a document: word count is an inverted signal

The highest word count in a random live sample belonged to a broken
CodeIgniter install emitting the same PHP backtrace dozens of times. Ranked by
length it would have led the classification queue and taught the classifier
about `core/URI.php`. So `signal_score` counts words across **deduplicated
segments** — a page that says one thing forty times has said one thing — and
`detect_junk` runs *before* the size threshold, since length is exactly how
junk presents itself.

Each detector was written against a site that actually occurred:

| Reason | What it catches | Live example |
|---|---|---|
| `parked` | domain-for-sale and under-construction placeholders | `domain-zu-verkaufen.example`, `bald-online.example` |
| `blocked` | Cloudflare walls, "enable JavaScript" interstitials | six sites serving *Wird geladen… / Sicherheitsprüfung* |
| `error_dump` | server errors leaking into the body | a Fahrradhostel, 1,304 words of PHP backtraces |
| `unrendered_template` | `{{ item.name }}` reaching the browser | a Verbandsgemeinde and a shopfitter |
| `consent_banner` | GDPR dialog blocking the page, by marker density | `gemeinde-beispiel.example`: 144 lines of DSGVO text |
| `hijacked` | the domain now serves gambling spam under the company's name | six domains, two of them in fluent German |

### Language is recorded, never judged on

`CompactSiteDoc.language` carries the ISO code of the assembled text, detected
with `py3langid` — pure Python, no model download, about 0.5 ms per document.
It is metadata for the consumer: a WZ classifier handed Dutch or Indonesian
text should know that before it assigns a German industry code.

It is deliberately **not** a filter, and the measurement says why. Over 1,803
documents the corpus is 1,693 German and 56 English; the remaining 30 are
almost all real companies — a Dutch motorcycle hostel on a `.de` domain in the
border region, a French hotel, a Spanish jeweller, a Turkish parts maker — plus
a dozen misreadings of documents too short to classify, where a two-word title
came out Danish. Rejecting on language would have deleted every one of them.

And it would not even have worked: **two of the six hijacked domains serve
their spam in fluent German.**

### The hijacked-domain verdict, and why it exists now

This was deliberately left alone when it was `tischlerei-nord.example` alone — one
site in 1,815, and a detector fitted to a single example is worth less than the
risk it carries. Looking for it properly turned up six, across two independent
samples:

| Domain | What it serves | Distinct terms |
|---|---|---|
| `tischlerei-nord.example` | Indonesian slot spam | 4 |
| `metallbau-sued.example` | German casino affiliate page | 4 |
| `autohaus-west.example` | Russian casino mirror | 3 |
| `elektro-ost.example` | German online-slot review page | 3 |
| `malerbetrieb-mitte.example` | Indonesian gaming portal | 0 — missed |
| `dachdecker-land.example` | Indonesian gaming portal | 0 — missed |

Three distinct terms is the threshold. Of 1,803 documents only six carry any of
this vocabulary: the four above at three or four terms, and two at exactly
one — a hairdresser and a lasertag arena, both booking a *Slot*. Nothing sits
at two.

Matching is bounded on the left and admits plurals on the right, and both
halves were needed. Without the left boundary, `Terminslot` at a tax adviser
and `Zeitslot` at a district council matched; with a boundary on the right, the
two German hijacks scored 2 instead of 4, because the spam writes *Slots*,
*Jackpots* and *Freispiele*.

The last two are left uncaught. They are gaming-portal spam without the casino
vocabulary, and the only thing separating them from a real page is that they
are Indonesian — which is the signal this module has just finished proving it
cannot use.

### Boilerplate is removed, not used to reject the page

Taken from [C4](https://github.com/huggingface/datatrove/blob/main/src/datatrove/pipeline/filters/c4_filters.py),
whose quality filter carries a `POLICY_SUBSTRINGS` list and **deletes the
line** rather than the document. That shape is why HuggingFace can filter 15
trillion tokens for [FineWeb](https://arxiv.org/html/2406.17557v1) without
throwing away every page that mentions a cookie policy — and rejecting the
whole document would delete real companies, twelve of them in the cache
measurement below. A pharmacy
with 440 words of service catalogue does not stop being a pharmacy because one
heading says *Sie haben kein Javascript aktiviert*.

`render_text` drops those units as it builds the document, so the boilerplate
never reaches the embedding either. Measured over 1,803 cached and live
documents: **148 (8.2 %) carry chrome, and removing it takes 0.97 % of the
corpus's words**, up to 483 on a single page — the Sparkasse cookie notice,
repeated verbatim across six savings banks.

**Every phrase was vetted against those documents before adoption**, because a
marker that is chrome on one site is trade vocabulary on another. Two
candidates were rejected on that evidence, and both would have been silent
damage:

| Rejected | Why |
|---|---|
| `javascript` (bare word, as C4 strips it) | `webagentur-beispiel.example`: *"Unsere tiefgreifenden Kenntnisse in PHP, MySQL, JavaScript, HTML5 und CSS"* — the words that place a web agency in the taxonomy |
| `sicherheitsprüfung` | `wartung-beispiel.example` sells it as a maintenance service |

So the JavaScript entries are whole notices, never the bare word, and only the
longer `sicherheitsüberprüfung` — a challenge-page heading — is treated as
chrome. Two more were dropped for the opposite reason: the Usercentrics dialog
strings that make up the two remaining consent verdicts occur on **one site
each**, and adding them would be fitting the list to two examples. The consent
vocabulary proper (`dsgvo`, `personenbezogene`, `aufbewahrungsfrist`) is not
stripped at all: 690 units carry it, a dozen of them genuinely sell
data-protection services, and one sits in the same paragraph as a company's
postal address.

C4's two document-level rules were **not** adopted. It discards any document
containing `lorem ipsum` or a `{`; the first would take the Wyndham hotel,
whose sample security question reads *"long question lorem ipsum dolor"* inside
a 1,910-word document, and the second is our whole `unrendered_template`
family. Gopher's `min_doc_words = 50` was rejected for the same reason as the
old 40: it deletes exactly the 38 thin-but-real companies documented below.
Their cost asymmetry is the opposite of ours — they select the best of
trillions of documents and can discard 90 % of the web; we cannot discard one
lead.

### Presence is never the test — dominance is

Every verdict above requires the evidence to **characterise** the document, not
merely to appear in it. Measured over all 1,815 cached documents, marker
presence alone as the test for four of the five gives 37 junk verdicts; of 14
read against the live pages, **12 are real companies**.

| Site | Verdict | What it actually is | Score |
|---|---|---|---|
| `hotelkette.example/…bad-musterbrunn…` | `unrendered_template` | a Wyndham hotel | 1,910 |
| `telefonladen.example` | `consent_banner` | a Telekom partner shop | 1,779 |
| `fitnesskette.example/clubs/beispielhausen` | `unrendered_template` | a gym, EGYM centre | 1,240 |
| `elektro-beispiel.example` | `consent_banner` | an electrical contractor GmbH | 898 |
| `ems-studio.example/standorte/` | `parked` | an EMS studio chain; one location "coming soon" | 820 |
| `gaestehaus-musterau.example` | `consent_banner` | a guesthouse on a lake island | 798 |
| `orthopaedie-praxis.example/aerzte/…` | `consent_banner` | an orthopaedic practice | 655 |
| `hotel-kleinstadt.example` | `unrendered_template` | a hotel in a small town | 607 |
| `tischmanufaktur.example` | `consent_banner` | a bespoke table maker | 492 |
| `baeckerei-konditorei.example` | `unrendered_template` | a bakery and confectioner | 448 |
| `stadt-apotheke.example` | `blocked` | a pharmacy, on "Sie haben kein Javascript aktiviert" | 440 |
| `kino-beispiel.example` | `parked` | a cinema listing its *Coming Soon* films | 240 |

A document scoring 1,910 is not a bot wall. Score alone contradicted most of
these verdicts, and each one turned on a single line in an otherwise full
document.

**The measurement unit is one heading, not one line.** `render_text` joins all
headings onto the `H1-H3` line, so a segment-level share reads a navigation
entirely eaten by a template as *one* damaged unit. `text_units` splits that
line back apart; on the hijacked domain below it moves the placeholder share
from 0.03 to 0.20 — the difference between invisible and dominant.

**One share threshold, `0.17`, for all four marker tests.** Measured over the
cache per heading-level unit:

| Test | real companies caught | genuine junk | gap |
|---|---|---|---|
| `parked` / `blocked` / `error_dump` | ≤ 0.091 (25 documents) | ≥ 0.200 (16) | 2.2× |
| `unrendered_template` | ≤ 0.133 (4 documents) | ≥ 0.200 (1) | 1.5× |
| `consent_banner`, off-section | ≤ 0.138 (6 documents) | ≥ 0.211 (1) | 1.5× |

0.17 is the geometric midpoint of the tightest pair, so every population clears
it by at least 1.18× on the junk side and 1.23× on the company side.

**A high score is evidence against `parked` and `blocked`.** Those are pages
with nothing else on them: all 16 genuine ones in the cache scored ≤ 107, while
the false positives ran 219–1,910. The ceiling sits at 150, 1.4× clear either
way. It deliberately does **not** apply to `error_dump`, where the evidence
runs the other way — volume is that family's failure mode, and the Fahrradhostel
that motivated the detector shipped 1,304 words of backtraces.

**Unless the title is the wall (2026-10-11).** The Overture pilot sent five
pages without a business to the WZ judge, which coded every one. Four lacked a
marker (a German browser check, Anubis's "Making sure you're not a bot!",
STRATO's "Domain not available", the KV-GmbH parking template), and those
markers were added. Anubis still scored 189 on its proof-of-work essay, so the
score ceiling no longer applies when the page's own `TITLE:` unit carries a
marker of the family: the companies the ceiling protects all had real titles.
The fifth, a domain for sale, redirected to a marketplace whose sales form
scores 549, so `assemble_document` marks a homepage that ends on a domain
marketplace (`_PARKING_HOSTS`, `parked_by_redirect`) as junk whatever its text.
Checked against all 1,796 cached `ok` documents: eight became junk, all eight
genuine (the five plus two more domains for sale and one more expired STRATO
contract), none a company. "steht zum Verkauf" was left out: it caught nothing
the redirect did not, and it is ordinary estate-agent vocabulary.

**`consent_banner` needs a third condition.** Five distinct markers and a
dominant share already stop a thorough Impressum being mistaken for a banner —
a brewery and a bakery hit three markers each, where the municipality whose
banner *is* its homepage hits eight. What they do not stop is the case link
discovery creates: when the homepage the crawler resolved is itself the privacy
page, consent vocabulary genuinely dominates and the site is still a real
company. So the rule now drops the section carrying the most consent text and
requires the rest to still be consent text:

| Document | whole document | off-section |
|---|---|---|
| `gemeinde-beispiel.example`, banner *is* the page | 0.226 | **0.211** |
| `telefonladen.example` | 0.191 | 0.138 |
| `orthopaedie-praxis.example` | 0.320 | 0.000 |
| `gaestehaus-musterau.example` | 0.245 | 0.000 |
| `elektro-beispiel.example` | 0.144 | 0.093 |

Note that the whole-document share does not separate those at all — the worst
false positive scores *higher* on it than the true positive does. Only the
off-section share does.

The thresholds are deliberately conservative, because the costs are not
symmetric: a false positive deletes a real company from the corpus, while a
false negative only admits one noisy document the classifier can still read.

**Result over the cache: junk fell from 37 documents to 4** — 17 after the
dominance rules, then 4 once boilerplate removal collapsed the bot walls into
genuinely empty documents. All were read. Sixteen are bot walls, security challenges and domain-sale pages with
nothing behind them; the seventeenth is `tischlerei-nord.example`, whose domain is
hijacked and serves Indonesian gambling spam under the company's name. Five of
the walls have a title that still names the trade — a Mercedes and a Mazda
dealer, a bookseller, a welfare association, a supplements shop — and they stay
`blocked` on purpose: that verdict is what makes `crawl` escalate to a browser,
which the table below shows recovers exactly this kind of page.

**Two verdicts were given up to get there**, both accepted under the same cost
asymmetry and neither worth a rule of its own:

* `musikschule-beispiel.example` — a music school running an unfinished template, with
  `{{ item.name }}` and *Lorem ipsum dolor* among its headings. It cannot be
  separated from the two Fitness First gyms by any density measure: 2
  placeholder hits in 99 units and 1 distinct expression, against the gyms' 2–4
  hits and 2–4 expressions. Catching it would mean fitting a rule to one site,
  and the document itself carries a full description of the school — 45
  teachers, 1,400 pupils, the whole instrument list.
* `domain-kaufen.example` — a genuine domain-sale page, caught before by one
  `{{tld}}`. Its sale copy is Dutch/German wording no `_PARKED_MARKERS` entry
  matches, and adding one for it would again be fitting to a single example.

A `repetitive` verdict was tried and **removed**. Over 1,000 live sites it
rejected 26 documents, every one a real business — a yacht harbour, a car
dealership, three pharmacies, a hotel — with a median signal score of 768, and
caught nothing the marker detectors missed; their unique-segment ratios sat at
0.54 where genuine junk sits at 0.13–0.20. It was redundant as well as harmful,
because `signal_score` already counts a repeated segment once: a page that says
one thing forty times ranks low without being discarded. Dropping it returned
2.8 % of the corpus.

## When a browser earns its cost

`render_page` is off unless `extractor.use_playwright` is set, and **deciding**
to escalate is not `fetch.py`'s job — the caller measures the signal it got and
asks for a render if it wants one.

It earns its cost only on pages that do not exist without JavaScript. Measured
on the two live sites the junk detector had rejected:

| Site | over HTTP | rendered |
|---|---|---|
| a Verbandsgemeinde | `junk`, headings literally `{{ item.name }}`, 1.2 s | **`ok`**, "Bürgermeisterwahl 2026", 7.0 s |
| a shopfitter | `junk`, 81 words of body, 0.2 s | **`ok`**, 432 words, 2.5 s |

Both were recovered — and both cost 5–10× the time, which is exactly why the
gate has to stay closed by default.

A bot wall counts as a reason to escalate, not only an empty page — and the
render is run with `playwright-stealth`, which the project already depends on
(`shared.playwright_setup.german_stealth()`: navigator languages `de-DE`, `de`,
like the context's locale; its default is en-US).
Measured against real walls:

| Site | over HTTP | rendered |
|---|---|---|
| a bistro behind a JS gate | `blocked`, 10 words | **clean, 201 words** |
| a Cloudflare "Client Challenge" | `blocked`, 21 words | **cleared** — 105 words |
| a server answering 403 | unreachable | still 403, correctly refused |

Stealth has to wrap the Playwright **instance**: patching a context after it
exists arrives too late, and the same Cloudflare site came back blocked that
way. It is no universal key either — a server-side 403 does not depend on the
browser and is unaffected.

Non-2xx renders are refused outright. The HTTP path gets this from
`raise_for_status`; the browser will happily render an error page, and on two
live sites that meant a document whose entire content was the words "403
Forbidden" — which the junk detector reads as perfectly clean.

Chromium is launched **once per thread and reused**; a fresh context per page
is cheap and keeps cookies from leaking between companies, so contexts are not
pooled. Relaunching the browser per page — what
`../contact_form_analyzer.py` does — costs a process teardown every time.
Playwright's sync API is not thread-safe, so sessions live in thread-local
storage and are never shared; `close_session()` must be called on the owning
thread before it exits, because the driver is a live subprocess that dropping a
reference does not reap.

Every way the browser can be absent or die ends in "no render", never an
exception. A navigation timeout leaves the session alive — retiring on one
would cost every remaining company its render — while a closed or crashed
browser retires it, since every later call would fail identically.

## Tests

One suite per module, all offline, against fixtures in
`../../test/fixtures/sites/`: a normal company site, a JS shell, a parked
domain, a Divi site with JavaScript-only navigation, a blog whose slugs
impersonate the navigation, a one-pager navigating by in-page anchors, and a
one-pager with no navigation at all.

```bash
python -m pytest test/test_site_extractor_*.py -q
```

The browser path is tested by faking Playwright itself: a real Chromium launch
belongs in a live run, not in a unit suite that has to stay fast.

trafilatura's two failure branches are driven with `monkeypatch`, not with a
fixture built to defeat it: version 2.2 finds text in almost any markup, so
such a fixture would be testing the fixture rather than the fallback.

## Persistence

`crawl_cached(db, website)` is the call a caller normally wants: read the
cache, crawl on a miss or an expiry, store the result. Measured against the
live database, a second call on the same site costs **0.00 s against 2.73 s**
and returns a byte-identical document.

The table is keyed by `website`, not `company_id` — several companies routinely
share one site, and crawling per company would multiply the network cost by the
duplicate factor for no new information. `dead` and `junk` rows are stored just
like good ones: knowing a domain does not resolve is worth as much as the text
from one that does, and without it every unreachable domain in the corpus is
re-crawled on every run.

The document is stored as an opaque JSON string, so its format can change
without a migration, and `from_json` drops unknown keys and defaults missing
ones so rows written by an older extractor still load.

Everything here degrades rather than fails. A read error is a cache miss, a
write error is logged and the document returned anyway, an unreadable timestamp
counts as stale. A broken cache must make a run slow, never failed.

PostgreSQL only, the sole backend (`.claude/CLAUDE.md`); the discovery tables
were built the same way.

## Configuration

Settings live under `extractor` in `config.json`; `config_template.json` ships
the defaults. A caller turns them into an `ExtractConfig`:

```python
from enrichment.site_extractor.models import config_from_mapping

config = config_from_mapping(cfg.get("extractor", default={}))
```

The factory takes a plain mapping rather than a ConfigManager on purpose — this
package is the pure core and must not import the application's configuration
layer, which would make it untestable without the app.

Values are validated on the way in, because they come from a hand-edited file.
`use_playwright` is handled explicitly rather than through `bool(value)`, which
is a trap: `bool("false")` is True in Python, so the string a human naturally
writes would switch on the single most expensive setting in the module.
Anything unreadable falls back to the default and is logged, and a boolean in a
numeric field is refused — `bool` subclasses `int`, so `true` would otherwise
become a one-second timeout.

## Calibration, measured

Two thresholds, because the code was measuring two different things with one
number. They are kept apart: `render_threshold_words` reads *one page's* main
text and `signal_threshold_words` judges a *whole assembled document*, and
sharing a value made the render gate misfire.

**Document verdict — `signal_threshold_words`, lowered from 40 to 5.** The 40
came from 30 live sites in which nothing landed between 2 and 148, so any value
in that range looked equally good. The cache fills the gap, and the answer it
gives is that **a word count does not separate these two populations at all.**
All 70 documents the old threshold rejected were read: 38 place a company in a
taxonomy and 32 do not, and the two overlap across the entire range.

| score | carries a trade | carries nothing |
|---|---|---|
| 32 | *Café Beispiel \| Café Musterstadt* | *Hier entsteht eine neue Homepage* (twice, 32) |
| 31 | *Probe CNC Drehtechnik – Präzisions-Drehteile* | *Hello world!* (26, a stock WordPress install) |
| 25 | *Espressobar, Aperitivo, after-work* | *Weiterleitung…* (15) |
| 18 | *Gasthof Hotel Musterhof* | *Plesk default page* (14) |
| 9 | *Weinversand … Wein online bestellen* | *Domain nicht über https verfügbar* (9) |
| 6 | *vonM. Fashion Shoes & Bags* | *Plesk Obsidian 18.0.79* (4) |
| 5 | *Tanzschule Beispiel – Tanzkurse* | *Redirecting…* (2) |

A title alone carries an industry code, so no cut inside that range can be
defended — every one of them deletes real companies to remove noise the
classifier would have scored low anyway. **5 is where documents stop carrying
words, not where they stop being classifiable**: below it the corpus holds only
version strings, redirect notices, a bare *Herzlich Willkommen!*, a PHP debug
value and empty text. It rescues 38 companies at the price of 16 noisy
documents, and takes `empty` from 70 documents to 18.

**Render gate — `render_threshold_words`, unchanged at 15.** This reads one
page's main text, not a whole document, and sharing the value above made it
misfire: of 26 live homepages, clean pages started at 21 words and only two sat under 40
(21 and 30), while genuine shells and bot walls came in at 10 words and under.
At 40 the gate was escalating those two real sites to a browser for nothing —
7.7 % of the sample, at 5–10× the cost of an HTTP fetch each.

Results over the golden set: 24 of 30 usable, 4 unreachable, 1 empty, 1 junk;
median 1.2 s per company, worst case 11.9 s. **One document in 30 ended up
using a render** — and that one was an affiliate redirect that correctly came
out `empty` anyway, which is the gate behaving as intended.

One junk document scored 1,029 — a bot wall with a thousand words on it. It was
rejected because `judge_status` tests for junk *before* the size threshold; the
other way round, it would have been the third-richest document in the sample.

## Known open points

The 30-company corpus behind the original numbers has been superseded for the
document verdict and the junk detectors, which are now measured over all 1,815
cached crawls. Two things are still open.

**`render_threshold_words` has not been re-measured.** It reads a page rather
than a document, and the cache stores documents, so the distribution it needs
does not come for free — it would take a run that records per-page word counts
before assembly.

**Escalation is now strictly rarer.** `_needs_rendering` asks `detect_junk`
whether a page is `blocked` or `unrendered_template`, and both now require
dominance, so a page carrying real text alongside a bot-wall sentence no longer
earns a browser. That is the intended direction — the five walls left in the
cache still escalate, and a page with real text on it does not need to — but
the two sites the render gate was originally measured on could not be re-run
here, so the change is unverified against them.
