"""Estimate candidate frequency from local SEC quarterly Form 3/4/5 archives."""

import argparse
import csv
import json
from collections import Counter, defaultdict
from datetime import date
from hashlib import file_digest
from io import TextIOWrapper
from pathlib import Path
from zipfile import ZipFile

from .edgar import flag
from .signals import (
    ELIGIBLE,
    RULE_VERSION,
    Filing,
    Owner,
    Row,
    Rule,
    classify,
    detect,
    number,
    purchase,
)

MONTHS = [
    "JAN",
    "FEB",
    "MAR",
    "APR",
    "MAY",
    "JUN",
    "JUL",
    "AUG",
    "SEP",
    "OCT",
    "NOV",
    "DEC",
]


def sec_date(value):
    day, month, year = value.split("-")
    return date(int(year), MONTHS.index(month.upper()) + 1, int(day))


def table(archive, name):
    with (
        archive.open(f"{name}.tsv") as data,
        TextIOWrapper(data, encoding="utf-8-sig", newline="") as stream,
    ):
        for row in csv.DictReader(stream, delimiter="\t"):
            yield row["ACCESSION_NUMBER"], row


TRADE_NOTES = {
    "TRANS_DATE_FN",
    "EQUITY_SWAP_TRANS_CD_FN",
    "TRANS_SHARES_FN",
    "TRANS_PRICEPERSHARE_FN",
    "TRANS_ACQUIRED_DISP_CD_FN",
}


def read_quarter(archive, counts, seen):
    # Only retain related tables for original Form 4s with Table I purchase codes.
    submissions = {}
    for accession, s in table(archive, "SUBMISSION"):
        if s["DOCUMENT_TYPE"] not in {"4", "4/A"}:
            continue
        if accession in seen:
            raise ValueError(f"Duplicate submission {accession}; check input archives")
        seen.add(accession)
        if s["DOCUMENT_TYPE"] == "4/A":
            counts["amendments_held_out"] += 1
        else:
            counts["original_form_4"] += 1
            submissions[accession] = s

    purchases = defaultdict(list)
    for a, row in table(archive, "NONDERIV_TRANS"):
        if a in submissions and row["TRANS_CODE"] == "P":
            purchases[a].append(row)
    counts["filings_with_table_i_p"] += len(purchases)
    owners = defaultdict(list)
    for a, o in table(archive, "REPORTINGOWNER"):
        if a in purchases:
            roles = o["RPTOWNER_RELATIONSHIP"]
            eligible = bool({"Director", "Officer"}.intersection(roles.split(",")))
            owners[a].append(
                Owner(o["RPTOWNERCIK"], o["RPTOWNERNAME"], roles, eligible)
            )
    notes = {}
    for a, n in table(archive, "FOOTNOTES"):
        if a in purchases:
            notes[a, n["FOOTNOTE_ID"]] = n["FOOTNOTE_TXT"]

    for a, entries in purchases.items():
        s = submissions[a]
        rows = []
        for r in entries:
            refs = dict.fromkeys(
                ref.strip()
                for key, field in r.items()
                if key.endswith("_FN") and field
                for ref in field.split(",")
                if ref.strip()
            )
            if any((a, ref) not in notes for ref in refs):
                counts["unresolved_footnote_rows"] += 1
                continue
            trade_refs = dict.fromkeys(
                ref.strip()
                for key, field in r.items()
                if key in TRADE_NOTES and field
                for ref in field.split(",")
                if ref.strip()
            )
            rows.append(
                Row(
                    r["NONDERIV_TRANS_SK"],
                    sec_date(r["TRANS_DATE"]) if r["TRANS_DATE"] else None,
                    r["SECURITY_TITLE"],
                    r["TRANS_CODE"],
                    r["TRANS_ACQUIRED_DISP_CD"],
                    r["DIRECT_INDIRECT_OWNERSHIP"],
                    number(r["TRANS_SHARES"]),
                    number(r["TRANS_PRICEPERSHARE"]),
                    tuple(notes[a, ref] for ref in refs),
                    tuple(notes[a, ref] for ref in trade_refs),
                )
            )
        yield Filing(
            a,
            s["ISSUERCIK"],
            s["ISSUERTRADINGSYMBOL"],
            sec_date(s["FILING_DATE"]),
            None,
            "4",
            flag(s.get("AFF10B5ONE", "")),
            tuple(owners[a]),
            tuple(rows),
            s["ISSUERNAME"],
        )


def study(paths):
    seen = set()
    counts, reasons = Counter(), Counter()
    candidates, private, offerings, programs = [], [], [], []
    evidence = {}
    sources = []
    for path in sorted(paths):
        with path.open("rb") as data:
            digest = file_digest(data, "sha256").hexdigest()
        sources.append(
            {"archive": path.name, "bytes": path.stat().st_size, "sha256": digest}
        )
        with ZipFile(path) as archive:
            for f in read_quarter(archive, counts, seen):
                if len(f.owners) > 1:
                    counts["joint_filings_with_table_i_p"] += 1
                if any(o.eligible for o in f.owners):
                    counts["filings_with_table_i_p_and_eligible_role"] += 1
                for row in f.rows:
                    reason = classify(f, row)
                    reasons[reason] += 1
                    if reason == ELIGIBLE:
                        buy = purchase(f, row)
                        candidates.append((f.filed, buy))
                        evidence[buy] = f
                    elif row.ownership == "D" and not f.plan:
                        if reason == "private purchase language":
                            private.append((f.filed, purchase(f, row)))
                        elif reason == "offering language":
                            offerings.append((f.filed, purchase(f, row)))
                        elif reason == "reinvestment or compensation language":
                            programs.append((f.filed, purchase(f, row)))

    counts["candidate_filings"] = len({b.accession for _, b in candidates})
    counts["candidate_issuers"] = len({b.issuer for _, b in candidates})
    baseline = list(detect(candidates))
    variations = []
    for rule in [
        Rule(2),
        Rule(),
        Rule(4),
        Rule(days=7),
        Rule(days=30),
        Rule(floor=50_000),
        Rule(floor=250_000),
    ]:
        signals = list(detect(candidates, rule))
        variations.append(
            {
                "buyers": rule.buyers,
                "days": rule.days,
                "floor": rule.floor,
                "episodes": len(signals),
                "issuers": len({s.issuer for s in signals}),
            }
        )
    return {
        "rule_version": RULE_VERSION,
        "sources": sources,
        "filings_and_coverage": dict(counts),
        "table_i_p_rows_by_first_decision": dict(reasons),
        "thresholds": variations,
        "episodes_before_program_screen": len(list(detect(candidates + programs))),
        "episodes_before_offering_screen": len(
            list(detect(candidates + programs + offerings))
        ),
        "episodes_before_note_screens": len(
            list(detect(candidates + programs + offerings + private))
        ),
        "baseline_by_filing_month": dict(
            sorted(Counter(s.known_at.isoformat()[:7] for s in baseline).items())
        ),
        "baseline": [
            {
                "issuer_cik": s.issuer,
                "ticker": evidence[s.members[-1]].ticker,
                "company": evidence[s.members[-1]].company,
                "filing_date": s.known_at.isoformat(),
                "buyers": s.buyers,
                "reported_value": str(s.total),
                "rows": [
                    {
                        "accession": b.accession,
                        "row": b.key,
                        "owner": evidence[b].owners[0].name,
                        "owner_cik": b.owner,
                        "traded": b.traded.isoformat(),
                        "filed": evidence[b].filed.isoformat(),
                        "value": str(b.value),
                    }
                    for b in s.members
                ],
            }
            for s in baseline
        ],
    }


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("archives", nargs="+", type=Path)
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()
    results = study(args.archives)
    if args.output:
        args.output.write_text(
            json.dumps(results, indent=2, sort_keys=True) + "\n",
            encoding="utf-8",
            newline="\n",
        )
    print(json.dumps({k: v for k, v in results.items() if k != "baseline"}, indent=2))
