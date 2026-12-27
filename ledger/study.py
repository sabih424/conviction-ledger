"""Estimate candidate frequency from local SEC quarterly Form 3/4/5 archives."""

import argparse
import csv
import json
from collections import Counter, defaultdict
from dataclasses import replace
from datetime import date
from hashlib import file_digest
from io import TextIOWrapper
from pathlib import Path
from zipfile import ZipFile

from .edgar import flag
from .signals import (
    ELIGIBLE,
    PREVIOUS_VERSION,
    RULE_VERSION,
    RULES,
    Filing,
    Owner,
    Row,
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


NOTE_SCREENS = (
    "private purchase language",
    "offering language",
    "reinvestment or compensation language",
)
VERSION_3_SCREENS = (
    "no listed ticker",
    "private deal note",
    "offering or conversion note",
    "plan or director pay note",
)


def read_quarter(archive, counts, seen, amendments=None):
    # Only retain related tables for original Form 4s with Table I purchase codes.
    submissions, amended = {}, {}
    for accession, s in table(archive, "SUBMISSION"):
        if s["DOCUMENT_TYPE"] not in {"4", "4/A"}:
            continue
        if accession in seen:
            raise ValueError(f"Duplicate submission {accession}; check input archives")
        seen.add(accession)
        if s["DOCUMENT_TYPE"] == "4/A":
            counts["amendments_held_out"] += 1
            amended[accession] = s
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
        elif a in amended and amendments is not None and amended[a]["DATE_OF_ORIG_SUB"]:
            s = amended[a]
            original = sec_date(s["DATE_OF_ORIG_SUB"]).isoformat()
            amendments[s["ISSUERCIK"], o["RPTOWNERCIK"], original].add(a)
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


def study(paths, version=RULE_VERSION):
    """Screen the archives. The previous version is kept only for comparison."""
    rule = RULES[version]
    seen = set()
    counts, reasons = Counter(), Counter()
    candidates = []
    # Rows removed by one screen each, to count what every screen changes.
    removed = {reason: [] for reason in (*NOTE_SCREENS, *VERSION_3_SCREENS)}
    amendments = defaultdict(set)
    evidence = {}
    sources = []
    for path in sorted(paths):
        with path.open("rb") as data:
            digest = file_digest(data, "sha256").hexdigest()
        sources.append(
            {"archive": path.name, "bytes": path.stat().st_size, "sha256": digest}
        )
        with ZipFile(path) as archive:
            for f in read_quarter(archive, counts, seen, amendments):
                if len(f.owners) > 1:
                    counts["joint_filings_with_table_i_p"] += 1
                if any(o.eligible for o in f.owners):
                    counts["filings_with_table_i_p_and_eligible_role"] += 1
                for row in f.rows:
                    reason = classify(f, row, version)
                    reasons[reason] += 1
                    if reason == ELIGIBLE:
                        buy = purchase(f, row)
                        candidates.append((f.filed, buy))
                        evidence[buy] = f
                    elif row.ownership == "D" and not f.plan and reason in removed:
                        removed[reason].append((f.filed, purchase(f, row)))

    counts["candidate_filings"] = len({b.accession for _, b in candidates})
    counts["candidate_issuers"] = len({b.issuer for _, b in candidates})
    baseline = list(detect(candidates, rule))
    variations = []
    for change in [
        {"buyers": 2},
        {},
        {"buyers": 4},
        {"days": 7},
        {"days": 30},
        {"floor": 50_000},
        {"floor": 250_000},
    ]:
        varied = replace(rule, **change)
        signals = list(detect(candidates, varied))
        variations.append(
            {
                "buyers": varied.buyers,
                "days": varied.days,
                "floor": varied.floor,
                "episodes": len(signals),
                "issuers": len({s.issuer for s in signals}),
            }
        )

    def before(*screens):
        """Episodes if these screens and the same-price check had not run."""
        rows = candidates + [r for name in screens for r in removed[name]]
        return len(list(detect(rows, RULES[PREVIOUS_VERSION])))

    _, offering, program = NOTE_SCREENS
    return {
        "rule_version": version,
        "sources": sources,
        "filings_and_coverage": dict(counts),
        "table_i_p_rows_by_first_decision": dict(reasons),
        "thresholds": variations,
        "episodes_before_note_screens": before(*removed),
        "episodes_before_offering_screen": before(
            offering, program, *VERSION_3_SCREENS
        ),
        "episodes_before_program_screen": before(program, *VERSION_3_SCREENS),
        "episodes_under_version_2": before(*VERSION_3_SCREENS),
        "episodes_before_same_price_screen": before(),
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
                # Corrections by the same buyers. They are flagged, never applied.
                "amended_by": sorted(
                    {
                        accession
                        for b in s.members
                        for accession in amendments.get(
                            (b.issuer, b.owner, evidence[b].filed.isoformat()), ()
                        )
                    }
                ),
                "rows": [
                    {
                        "accession": b.accession,
                        "row": b.key,
                        "owner": evidence[b].owners[0].name,
                        "owner_cik": b.owner,
                        "traded": b.traded.isoformat(),
                        "filed": evidence[b].filed.isoformat(),
                        "price": str(b.price),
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
