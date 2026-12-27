# What counts as finished?

The first release is a research product. Someone should be able to find a
candidate, inspect the original evidence, replay it without future information,
see the limits of the data and reproduce the result. Positive returns are not
a release criterion.

## 1. Verified local research build

Use the [backend setup](README.md#run-the-backend) with `DATABASE_URL` and
a **separate** `TEST_DATABASE_URL`. Supply the four original 2025 quarterly
ZIPs and the six original complete submissions named like `examples/*.txt`.
Once the desired window has been imported:

```sh
python -m ledger.release 2026-12-18 --archives data --originals data/originals --output dist/verified.html
```

This runs the unit and PostgreSQL suites, rebuilds the historical report and
its independent window comparison, checks the XML examples against source,
replays database revisions, and compares every weekday's filing accessions to
the loaded daily indexes. It does not call the SEC or publish anything. Exit
0 prints a checksum for the new file. Exit 2 with `built: false` means
coverage is incomplete or the selected day has no filings. A failed check
keeps the previous output intact; don't mistake an older file for a fresh build.

For missing days, inspect `python -m ledger.worker coverage YYYY-MM-DD`. A
missing index is not a zero-activity day. Investigate unexpected records before
re-importing an index. For transport errors inspect the response and SEC
policy before resuming. For parser errors add an excerpt regression test,
fix the parser, then reprocess the saved bytes with `reparse ACCESSION`.

## 2. Public launch gates still open

1. **Timing and corrections.** Measure acceptance-to-discovery and processing
   latency on forward observations, excluding imports. Compare feed discovery
   against daily indexes across trading sessions. Model unambiguous 4/A line
   corrections without erasing original evidence. Keep ambiguous cases under
   review and exercise a retraction scenario before enabling outbound alerts.
2. **Historical evaluation.** Confirm a price source permits the intended use.
   Freeze the rule version and security mapping. Measure from the next eligible
   session after disclosure, with split/dividend treatment consistent with SPY.
   Publish coverage, delistings and missing data, sample sizes, excess returns
   and the single-buyer baseline, including weak or negative results. A ranking
   score needs a held-out comparison and explanation for each factor.
3. **Opt-in delivery.** Use a separate provider and sender identity, never the
   SEC contact. Test confirmation, unsubscribe, duplicate suppression, retries,
   and corrections against a local mail sink before any real delivery.
4. **Hosting.** The name is Conviction Ledger. Approve the host and any cost before deployment. Verify
   least-privilege roles, secret isolation, backup restoration, worker restart,
   health checks, stale-data warnings and a rollback. Record the public URL
   and test the complete first-visit flow on desktop and phone.

The research build, public service and investment hypothesis are distinct.
Passing the local checks is not evidence of uptime or investment performance.
Network graphs, new jurisdictions, additional channels and predictive models
are outside the first release.
