"""Fail closed when the pinned report, inputs, or reference replay disagree."""

import argparse
import json
from collections import Counter, defaultdict
from datetime import date
from decimal import Decimal
from itertools import groupby
from pathlib import Path
from zipfile import ZipFile

from .demo import ROOT
from .edgar import parse
from .signals import BASELINE, COARSE, ELIGIBLE, RULE_VERSION, classify, purchase
from .study import read_quarter, study


def require(condition, message):
    if not condition:
        raise ValueError(message)


def validate(report):
    """Internal consistency, not proof of source correctness or investment intent."""
    require(report["rule_version"] == RULE_VERSION, "Unknown screen version")
    used = set()
    months = Counter()
    issuers = set()
    rule = BASELINE
    for event in report["baseline"]:
        rows = event["rows"]
        owners = {r["owner_cik"] for r in rows}
        dates = [date.fromisoformat(r["traded"]) for r in rows]
        total = sum(Decimal(r["value"]) for r in rows)
        require(len(owners) == event["buyers"] >= rule.buyers, "Buyer count mismatch")
        require(
            total == Decimal(event["reported_value"]) >= rule.floor, "Value mismatch"
        )
        require((max(dates) - min(dates)).days < rule.days, "Outside window")
        for traded, price in {(r["traded"], r["price"]) for r in rows}:
            same = {
                r["owner_cik"]
                for r in rows
                if (r["traded"], r["price"]) == (traded, price)
            }
            require(
                len(same) < rule.same_price or Decimal(price) < COARSE,
                "Buyers share one price",
            )
        require(
            max(r["filed"] for r in rows) == event["filing_date"],
            "Disclosure date mismatch",
        )
        for r in rows:
            key = r["accession"], r["row"]
            require(key not in used, f"Duplicate source row {key}")
            require(
                r["traded"] <= r["filed"] and Decimal(r["value"]) > 0,
                f"Invalid trade {key}",
            )
            used.add(key)
        months[event["filing_date"][:7]] += 1
        issuers.add(event["issuer_cik"])
    require(months == report["baseline_by_filing_month"], "Month totals mismatch")
    baseline = [
        t
        for t in report["thresholds"]
        if (t["buyers"], t["days"], t["floor"]) == (rule.buyers, rule.days, rule.floor)
    ]
    require(
        len(baseline) == 1
        and baseline[0]["episodes"] == len(report["baseline"])
        and baseline[0]["issuers"] == len(issuers),
        "Rule totals mismatch",
    )
    return {
        "episodes": len(report["baseline"]),
        "issuers": len(issuers),
        "rows": len(used),
    }


def reference(observations):
    """Slow oracle: rebuild possible windows from known trades on each disclosure.

    Shares classification with the main detector but not its sliding-window code.
    Compare exact source membership, not just the number of episodes.
    """
    rule = BASELINE
    by_issuer = defaultdict(list)
    for when, buy in observations:
        by_issuer[buy.issuer].append((when, buy))
    result = []
    for issuer, entries in by_issuer.items():
        history = []
        through = date.min
        entries.sort(key=lambda pair: pair[0])
        for when, batch in groupby(entries, key=lambda pair: pair[0]):
            history.extend(b for _, b in batch)
            for end in sorted({b.traded for b in history if b.traded > through}):
                members = [
                    b
                    for b in history
                    if b.traded > through
                    and 0 <= (end - b.traded).days < rule.days
                    and (
                        b.price < COARSE
                        or len(
                            {
                                o.owner
                                for o in history
                                if (o.traded, o.price) == (b.traded, b.price)
                            }
                        )
                        < rule.same_price
                    )
                ]
                if (
                    len({b.owner for b in members}) >= rule.buyers
                    and sum(b.value for b in members) >= rule.floor
                ):
                    result.append(
                        (
                            issuer,
                            when.isoformat(),
                            sorted((b.accession, b.key) for b in members),
                        )
                    )
                    through = end
            history = [b for b in history if b.traded > through]
    return sorted(result)


def verify_sources(report, directory):
    paths = [directory / src["archive"] for src in report["sources"]]
    require(
        study(paths) == report, "Original archives did not reproduce the pinned report"
    )
    counts, seen, observations = Counter(), set(), []
    for path in paths:
        with ZipFile(path) as archive:
            for filing in read_quarter(archive, counts, seen):
                for row in filing.rows:
                    if classify(filing, row) == ELIGIBLE:
                        observations.append((filing.filed, purchase(filing, row)))
    expected = sorted(
        (
            s["issuer_cik"],
            s["filing_date"],
            sorted((r["accession"], r["row"]) for r in s["rows"]),
        )
        for s in report["baseline"]
    )
    require(reference(observations) == expected, "Reference replay disagrees")


def verify_originals(directory):
    examples = sorted((ROOT / "examples").glob("*.txt"))
    require(len(examples) == 6, "Expected six example filings")
    for path in examples:
        original = directory / path.name
        require(
            parse(original.read_text(encoding="utf-8"))
            == parse(path.read_text(encoding="utf-8")),
            f"Excerpt differs from {path.name}",
        )


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--archives", type=Path)
    parser.add_argument("--originals", type=Path)
    args = parser.parse_args()
    report = json.loads((ROOT / "study-2025.json").read_text(encoding="utf-8"))
    print("Internal checks:", validate(report))
    if args.archives:
        verify_sources(report, args.archives)
        print(
            "Quarterly digests, report reproduction and independent window replay passed"
        )
    if args.originals:
        verify_originals(args.originals)
        print("Six example excerpts match parsed original submissions")
