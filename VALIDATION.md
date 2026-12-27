# Evidence review

**Question:** can the research screen be reproduced from the 2025 SEC archives, and
where can a numeric purchase code mislead us? These cases were deliberately
selected to probe hard cases, not randomly sampled to estimate accuracy.

## Version 3

Version 2 published 365 clusters for 2025. An AI first pass labeled a fixed random 100 of
them: 81 real, 16 not real and 3 unsure. A person labeled the first 25 without seeing
those answers and agreed on all 25. Most of the wrong ones were share offerings, private
deals and unlisted funds. Version 3 was written from those labels and publishes
**307 clusters at 230 companies, 1,276 rows from 1,040 filings**.

- **No listed ticker:** all 17 such clusters were labeled not real.
- **Trade notes:** wording found in 2025 filings that version 2 missed, such as
  "Securities Purchase Agreement", "registered direct offering" and "Director Stock
  Purchase Plan". Notes that only explain a currency conversion do not count.
- **One shared price:** three or more buyers at one price on one day. The trades in the
  Hudson Pacific, Hoyne Bancorp and Exzeo offerings all look like this.

On the clusters it was written from, version 3 keeps all 81 real ones in the random
sample and 2 of the 16 that were not real. That shows the rule fits its own examples. It
does not measure accuracy, which needs clusters the rule has not seen.

What it still gets wrong: Tharimmune (June 23, 2025) mixed a placement with small market
purchases, and Lucky Strike (December 9, 2025) included reinvested dividends with no
footnote. Both pass.

## Version 2

The original direct-only report
contained 371 candidates at 279 issuers. `direct-purchase-v2` excludes a
further 272 purchase rows across the four archives. Exactly six episodes
disappear; all other published episode memberships and amounts are unchanged.
The version 2 result was **365 candidates, 276 issuers, 1,594 rows from 1,356 filings**.

- SPG: January 2, April 2, July 1 and October 1 filing episodes. The
  [January filing](https://www.sec.gov/Archives/edgar/data/1063761/0001415889-25-000033.txt)
  describes reinvested dividends on restricted stock granted as compensation.
- HTGC: May 9. A linked trade note in `0001562180-25-003693` describes an election
  to receive stock in lieu of a director's cash compensation.
- QNBC: July 2. `0001279918-25-000004` and other filings link the shares to a
  non-employee compensation plan.

The new exclusion only uses notes attached to the transaction date, coding or
amounts. A director's post-trade balance may include previously reinvested
dividends even when the new trade is unrelated. Treating every footnote on
such a row as describing the purchase would reject some legitimate candidates.

## Precision near the dollar threshold

The smallest published candidate by total was CTO Realty Growth on September
11, 2025. Its three original Table I entries show
[4,200 × $16.534](https://www.sec.gov/Archives/edgar/data/23795/0001415889-25-024301.txt),
[1,000 × $16.50](https://www.sec.gov/Archives/edgar/data/23795/0001415889-25-024302.txt)
and [1,000 × $16.6067](https://www.sec.gov/Archives/edgar/data/23795/0001415889-25-024303.txt).
That totals **$102,549.50** versus **$102,536** in the quarterly archive. Both
clear the threshold. This doesn't prove that every near-miss is classified
correctly. The dashboard uses the archive consistently, not a hand-corrected mix.

## What can be verified

`python -m ledger.verify --archives data` checks the entire pinned report and
independently computes membership from the same screened trades, using exhaustive
transaction-date windows at each filing day. The six example XML excerpts can
also be checked against original submissions with `--originals` (see README).
The PostgreSQL integration suite exercises rollback, concurrent consumers,
duplicate input, mismatched bytes, delayed retries, evidence corruption, and a
synthetic amendment that does not replace or duplicate a trade.

## EDGAR acceptance check · December 18, 2026

This is a separate, after-the-fact test of the live ingestion path. The latest
Atom page exposed 44 distinct Form 4/4-A accessions. The
[SEC daily index](https://www.sec.gov/Archives/edgar/daily-index/2026/QTR4/master.20261218.idx)
contained 1,425 matching lines, including multiple listings for the same
submission. Deduplicating by accession yielded 675 documents, of which 631
were not in the Atom sample. The database matched every accession with no
extras: 662 original reports and 13 amendments across 345 issuers. Repeating the
index import added zero jobs and downloaded zero documents. Replaying stored
bytes reproduced all 675 revisions, in addition to the six example revisions.

The [ASP Isotopes filing](https://www.sec.gov/Archives/edgar/data/1921865/0001477932-26-007649.txt)
contains `2026-12-18-05:00`, a calendar date with an XML timezone suffix.
It was initially held out and then reprocessed from the original stored bytes.
The parser now preserves the local calendar day instead of shifting the date.

The screen found 53 qualifying purchase rows in 33 filings. This is **not**
53 independent buyers or 33 clusters. No cluster fired on this single day's
data. The prior 13 transaction days were not fully covered by this import, and
this retrospective test cannot measure normal acceptance-to-discovery latency.

These checks do not establish whether buyers acted independently, if a trade
was on an exchange, whether every filing was captured in real time, or whether
returns beat a benchmark. The quarterly dataset lacks precise dissemination
timestamps. The study is a count of reported events, not a trading simulation.
