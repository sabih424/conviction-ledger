# Conviction Ledger

Finds companies where three or more insiders bought stock within 14 days, using the
Form 4 reports that officers and directors file with the SEC. Every cluster links to the
original filings, and the page can replay how it formed one filing at a time.

It covers all of 2025 from the SEC's quarterly archives and can follow new filings from
EDGAR. It counts and explains purchases. It makes no claim about returns, and nothing
here shows that following these purchases beats the market.

Built with Python, FastAPI and PostgreSQL. The browser page has no dependencies.

## Accuracy

Measured on 2026 filings (Q1 to Q3) that version 3 of the rule had never seen, using 100
random clusters from each version:

| Rule | Real clusters | 95% interval |
| --- | ---: | ---: |
| Version 2 | 82 of 100 | 73% to 88% |
| Version 3 | **95 of 100** | 89% to 98% |

An AI labeled the clusters from the filings, their footnotes and public news of offerings,
without seeing which version published each one. The author labeled 25 of them on a quick
pass before seeing its answers, and all 25 matched. That supports the labels but is a small
check, and the same AI helped write version 3. See [the evidence review](VALIDATION.md) for
what version 3 still gets wrong.

This is the share of published clusters that are real. It doesn't count real clusters that
were missed, and it says nothing about returns.

## Try it

Use Python 3.12+ from the repository root. Optionally activate a virtual environment first.

```sh
python -m pip install -r requirements.txt
python -m unittest discover -s tests -v
python -m ledger.demo
```

Open `dist/index.html` directly. The self-contained page works offline; only the
source links need a network connection. To serve locally instead:

```sh
python -m http.server 8765 --bind 127.0.0.1 --directory dist
```

- **Explore:** select a filing month, search by ticker, company or issuer CIK,
  and expand a cluster for trade dates, filing dates, values and original SEC links.
- **Filing replay:** step through three selected [Schwab filings](https://www.sec.gov/Archives/edgar/data/316709/0001062993-23-006882.txt)
  and three [Oncology Institute filings](https://www.sec.gov/Archives/edgar/data/1799191/0001079973-25-000529.txt).
  Only the third Schwab disclosure completes the $3,829,912 candidate in this replay.
  The $127,356.16 of Oncology purchases are all linked to private placement language.
  The six excerpts in `examples/` preserve the relevant SEC header fields, ownership
  XML, rows and notes; addresses, signatures and other exhibits were removed.
  These examples are selected cases, not complete issuer histories.
- **Methodology:** compare seven precomputed thresholds, run the browser's independent
  row-level consistency checks and download the evidence JSON. The browser does not
  fetch or verify original SEC documents or tune thresholds against future prices.

## What we found

In the four 2025 [SEC quarterly insider archives](https://www.sec.gov/data-research/sec-markets-data/insider-transactions-data-sets):

| Stage | Count |
| --- | ---: |
| Original Form 4 submissions | 169,537 |
| With a Table I P row | 12,187 |
| With P and at least one officer/director | 9,930 |
| Submissions with a passing purchase | 6,218 |
| Passing purchase rows | 9,007 |
| Clusters | 307 |
| Distinct companies with clusters | 230 |

What each group of checks removes, in order:

| After | Clusters |
| --- | ---: |
| No footnote checks | 394 |
| Private purchase notes | 387 |
| Offering notes | 371 |
| Reinvestment and compensation notes (version 2) | 365 |
| Listed ticker and version 3 deal notes | 339 |
| Three or more buyers at one price on one day (version 3) | 307 |

These are separate runs, and changing one check can shift when a cluster forms and who is
in it. Clusters are uneven through the year: January had 4 and May had 60. Eight clusters
include a filing that the buyer later amended. They are flagged, and the correction is
not applied.

### Reproduce the counts

Download all four 2025 ZIPs from the SEC page above into `data/` without
unzipping them. No credential or automated polling is needed. Run:

```sh
python -m ledger.study data/2025q1_form345.zip data/2025q2_form345.zip data/2025q3_form345.zip data/2025q4_form345.zip --output data/reproduced.json
```

Compare the resulting JSON with `study-2025.json`. The latter includes SHA-256
digests of the inputs, first-exclusion counts, rule variations and row identifiers
for every candidate. SEC archives can be revised. The study accepts other
matching quarterly files, but the browser is specifically labelled for the pinned
2025 study. Do not combine the XML and TSV representations of a filing in one run.

### Verification levels

```sh
python -m ledger.verify
python -m ledger.verify --archives data
python -m ledger.verify --originals data/originals
```

The first command checks published amounts, distinct owners, dates, non-reuse of
rows and summary totals. The second checks the full report and ZIP digests, then
uses a separate brute-force calculation to compare the exact filing dates and
source rows of all qualifying episodes. It shares the classifier, so it cannot
establish classification accuracy. The last command compares the six parsed
excerpts with original SEC complete-submission files saved under the same filenames.
Each command exits nonzero on disagreement. See [the validation notes](VALIDATION.md)
for source examples and the version changes.

### Label clusters and measure accuracy

```sh
python -m pip install -r server-requirements.txt
python -m ledger.label --set 2026
python -m ledger.label --set 2026 --score
python -m ledger.label --set 2026 --score --ai
```

The first `ledger.label` command serves a local page at `http://127.0.0.1:8792` that shows
one cluster at a time from the SEC archives in `data/`. A person marks it real, not real
or can't tell. The page never shows which rule published a cluster.

There are two sets. `2025` holds a fixed random sample of 100 version 2 clusters, then
every other one that looked suspicious. Version 3 was written from those labels, so they
can't measure it. `2026` holds the first 100 clusters of each version in one random
order, from quarters that version 3 had never seen. It needs the 2026 Q1 to Q3 archives.
The two samples share 84 clusters, so 116 were labeled.

Answers are saved in `labels/`. Files that start with `ai-` hold an AI first pass with its
evidence, not labels checked by a person. To test those, a person labels the first 25
without opening the file, then compares:

```sh
python -m ledger.label --set 2025 --first 25
python -m ledger.label --set 2025 --compare
```

`--compare` refuses to run until all 25 are labeled. Any accuracy figure that uses the
AI labels must say so, along with the agreement on those 25. Both labeled sets matched on
all 25. This measures how many
published clusters are real, not how many real ones were missed.

## Run the backend

Use a fresh PostgreSQL database with a role that can create tables and views.
Set `DATABASE_URL` in the process environment to a libpq connection string.
Do not commit credentials. Use a separate read-only role with SELECT privileges
for serving the API outside development.

```sh
python -m pip install -r server-requirements.txt
python -m ledger.worker init
python -m ledger.worker examples
python -m ledger.worker verify
python -m uvicorn ledger.api:app --host 127.0.0.1 --port 8766
```

`init` applies the bootstrap schema and imports the validated pinned report.
`examples` queues selected excerpts and processes downloaded jobs. Both are
repeatable. `verify` compares the stored study against the repository and
reconstructs every processed issuer revision from archived bytes, including
superseded snapshots. It checks consistency rather than providing external
proof against a privileged database editor. Queue state is separate from
verification: inspect `/api/stats` for failed or pending jobs.

- [Browser](http://127.0.0.1:8766/) serves the **2025** archive from PostgreSQL.
  The guided examples always use the same six local excerpts. [SEC monitor](http://127.0.0.1:8766/#monitor)
  shows live clusters found in the `edgar` filings loaded so far, then one day's
  submissions with screening decisions, amendments and timing. It says when filings
  are missing from the 14 days before the selected date. Refresh reads the database, never the SEC.
- `/api/monitor?day=2026-12-18` returns the clusters disclosed by the end of that day,
  its processed submissions and the count matched to the last imported index. Omit `day` for the latest
  imported date. An unindexed date has **unknown** coverage, not 100%.
- [API docs](http://127.0.0.1:8766/docs) describe read-only endpoints. `/health`
  checks the study is loaded; it does not indicate current SEC coverage.
- `/api/clusters?source=study-2025&ticker=UNH`, `/api/clusters?source=examples`
  and `/api/clusters?source=edgar` are deliberately separate. Use
  `/api/clusters/{id}` for member rows, SEC links and current revision status.
- `/api/filings/examples/0001079973-25-000529` includes the exclusion reason and
  trade notes. `/api/history/examples/0000316709` includes the revisions before
  the third buyer. Historical study rows link to SEC; they are not archived XML.

### Ingest and reconcile

Only `poll`, `watch` and `backfill` contact EDGAR. Set the worker's `SEC_USER_AGENT` to your actual
organization or name and reachable email, following
[SEC fair access rules](https://www.sec.gov/search-filings/edgar-search-assistance/accessing-edgar-data).
Keep it out of the code, API environment and command line. No inbox access or
notification delivery is involved. Run `init` again to upgrade an earlier database.

```sh
python -m ledger.worker ingest data/originals/0001062993-23-006879.txt
python -m ledger.worker poll --limit 50
python -m ledger.worker poll --day 2025-09-11 --limit 50
python -m ledger.worker drain
python -m ledger.worker watch --limit 200
```

`ingest` takes local complete submissions named `ACCESSION.txt`. It can't tell where a
file came from, so use only files you downloaded from sec.gov. A normal poll
discovers the latest Atom page; a dated poll adds missed 4/4-A submissions
from that day's master index. Both download from the shared backlog, oldest
first, up to the limit. Repeat bounded passes to drain large days. A database
lock serializes downloaders and spaces request starts by at least 250 ms; coordinate
other SEC clients separately. A 401, 403 or 429 stops the pass but keeps the filing
queued. Check the response before resuming; other transient download failures back
off across passes, up to five attempts. Any parse failure is held out with its raw
bytes for manual review, so one bad document cannot block the queue.
`drain` only processes raw files already present. Use
`python -m ledger.worker reparse ACCESSION` to retry a failed filing: it reprocesses
saved bytes, or queues the download again if there are none. `ingest` also accepts
a local copy of a filing whose download failed.

`watch` runs in the foreground until stopped. It starts a new poll about ten
minutes after each pass on filing days, between 6:00 AM and 10:15 PM ET, and
checks for an unimported master index from the previous filing day. Weekends, federal
holidays and the one-off closures listed in `ledger/holidays.py` are skipped. Missing indexes are reported as unavailable; recheck older gaps
manually with `poll --day`. Only one scheduler runs per database. HTTP
401/403/429 or three consecutive feed errors pause the schedule and exit
nonzero. If a manual `poll` or `backfill` is downloading, it waits for the next pass;
if the database restarts, it reconnects. A running API is not proof the worker is running; check the timestamps.
This is a local process, not a hosted service or an uptime guarantee.

### Change the rule

Give every change to the screen a new `RULE_VERSION`, regenerate `study-2025.json`, then run:

```sh
python -m ledger.worker init
python -m ledger.worker reclassify
```

`reclassify` re-reads the saved filings under the current rule and makes no SEC requests.
It commits one issuer at a time, so an interrupted run can be repeated. Clusters found by
earlier versions keep their IDs and evidence, but `/api/filings` shows only the current
decisions. A new filing also brings its issuer up to date. Until the run finishes,
`/api/stats` counts the remaining filings in `filings_on_another_rule`.

### Check coverage and share a snapshot

For a rolling 14-calendar-day window ending at a past filing day:

```sh
python -m ledger.worker backfill 2026-12-18
python -m ledger.worker coverage 2026-12-18
```

`backfill` discovers missing weekday indexes and fetches uncached documents
for those dates in batches of up to 50. It uses the same database lock, request
pacing and retry rules as `poll`. Run it outside scheduled polling hours. Rerun
after an interruption; it uses committed data and does not retry terminal failures.
`coverage` is read-only. EDGAR holidays don't count against a window unless a filing or
an index for that day turns up. Both exit 2 on incomplete coverage, including a missing
index, a missing filing or an unexpected accession.
The [coverage API](http://127.0.0.1:8766/api/coverage?through=2026-12-18) and
the monitor show this breakdown. These are **filing** dates, not **transaction**
dates. A complete filing window does not establish that every trade is known.

After importing a day, verify its exact set of accessions against a local copy
of the [SEC master index](https://www.sec.gov/Archives/edgar/daily-index/2026/QTR4/master.20261218.idx).
The worker compares parsed filings, not just queued records. `verify-day`
rejects missing **or extra** accessions. `verify` separately recomputes evidence.

```sh
python -m ledger.worker verify-day 2026-12-18 data/master.20261218.idx
python -m ledger.worker verify
python -m ledger.worker snapshot --day 2026-12-18 --output dist/index.html
```

This HTML contains the dated monitor, 2025 archive and guided cases. It does
not connect to the API and does not update itself. `python -m ledger.demo`
still builds the smaller historical-only edition. The study JSON download
always excludes the separate SEC monitor dataset.

Consumers claim jobs with `FOR UPDATE SKIP LOCKED` and serialize per issuer.
Processing, append-only snapshots and job completion commit together. A late
arrival can change the current replay without changing old episode IDs.
Use `recorded_at` for when a revision was created, not `accepted_at` from a
historical filing. Form 4/A is never silently substituted: it marks the
issuer's current reconstruction for review. No automated correction or
retraction is implied.

For integration tests set `TEST_DATABASE_URL` to a dedicated test database
where the test user can create schemas. Each test creates and removes its own
temporary schema. SEC responses are simulated, never requested.

```sh
python -m unittest discover -s integration -v
```

## How the screen works

1. `ledger/edgar.py` parses complete-submission text with a hardened XML parser.
   `ledger/study.py` streams SEC TSVs from ZIPs and joins owners and referenced
   footnotes by accession. The two paths feed `ledger/signals.py`.
2. Keep original Form 4, Table I, P/A purchases of common or ordinary shares,
   positive shares and price, a valid transaction date, one reporting owner
   identified as an officer or director, and direct ownership. Exclude documents
   flagged for 10b5-1. Missing is unknown, not false. A linked note mentioning
   a private placement, privately negotiated purchase, PIPE financing, public
   offering, IPO, directed share program or subscription agreement triggers
   exclusion. For dividend reinvestments, employee stock purchase plans and
   compensation language we use notes linked to trade date, coding or amounts,
   not notes attached only to holdings. Version 3 reads those same trade notes for
   other private deals, offerings, note conversions, purchase plans and director pay,
   and leaves out companies with no listed ticker, which are mostly unlisted funds.
   These are text heuristics, not a determination of venue or intent.
   [Form 4 instructions 8–10](https://www.sec.gov/about/forms/form4.pdf) explain
   P, amendments and plan flags.
3. Use accession + source row key (XML ordinal or TSV surrogate) for identity,
   never price/quantity equality. Group by issuer CIK, not current ticker.
   Batch by acceptance timestamp for XML or filing day for bulk. Recheck
   transaction-date windows on each disclosure, including late filings.
4. A window from day D through D+13 inclusive needs three distinct reporting CIKs
   and an aggregate reported value of at least $100,000. When three or more people
   report the same price on the same day, those purchases count for nothing, because
   that is what a share offering or a negotiated block looks like. Only purchases
   disclosed so far are compared, and prices under $0.10 are exempt because the
   archives round to a cent. Process qualifying windows
   in order of transaction end date. Freeze membership at first detection; retire
   trade dates through that window's end for the issuer. This prevents repeated
   alerts from the same trades but can suppress an overlapping or very late cluster.
   No signal is backdated to a trade date.

## Boundaries and next validation

- SEC quarterly data supplies filing dates, not intraday availability. XML acceptance
  is a proxy, not a measured publication time. There is no prior-quarter warm-up.
  Bulk price precision can differ from original XML (e.g. $1.04 vs $1.0417 for
  [this filing](https://www.sec.gov/Archives/edgar/data/1799191/0001079973-25-000525.txt)).
  Dollars are assumed, not currency-verified; no price adjustments or returns.
- All 2,555 amendments were held out, not applied to original rows. Joint filings,
  indirect transactions and plan-flagged documents can contain valid purchases we miss.
  Missing venue information, related buyers and recurring plans can produce false positives.
  The same-price check can drop a real cluster in a thinly traded stock whose buyers
  all paid one market price.
- Next: expand manual labeling, implement line-level corrections, verify
  multi-day coverage and measure ongoing latency before enabling notifications.
  The offline engine retains history in memory and revisits pending purchases;
  it has not been load-tested as a continuous service.

MIT licensed.
