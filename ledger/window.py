"""Check actual EDGAR filing-day sets, independently of the quarterly study."""

from datetime import date, datetime, timedelta

import httpx

from .discovery import discover_day, download, sec_client
from .edgar import EASTERN
from .holidays import closed
from .signals import BASELINE
from .store import drain


def filing_days(through: date):
    """Every weekday in the window, including the holidays that EDGAR is closed."""
    start = through - timedelta(days=BASELINE.days - 1)
    return [
        day
        for i in range(BASELINE.days)
        if (day := start + timedelta(days=i)).weekday() < 5
    ]


def coverage(db, through: date):
    """A day passes only when both accession sets match, not just their sizes."""
    days = filing_days(through)
    result = db.execute(
        """WITH expected AS (
               SELECT filing_day,accession FROM daily_members WHERE filing_day=ANY(%s)
           ), actual AS (
               SELECT f.evidence->>'filed' AS filed, f.accession
               FROM filings f JOIN inbox i USING(source,accession)
               WHERE f.source='edgar' AND i.state='processed'
                 AND f.evidence->>'filed'=ANY(%s)
           )
           SELECT coalesce(e.filing_day,a.filed::date) AS day,
                  count(e.accession) AS indexed,
                  count(*) FILTER (WHERE e.accession IS NOT NULL AND a.accession IS NOT NULL) AS matched,
                  count(*) FILTER (WHERE e.accession IS NULL) AS extra,
                  count(*) FILTER (WHERE i.state='failed') AS failed
           FROM expected e FULL JOIN actual a
             ON e.filing_day=a.filed::date AND e.accession=a.accession
           LEFT JOIN inbox i ON i.source='edgar' AND i.accession=e.accession
           GROUP BY 1""",
        (days, [day.isoformat() for day in days]),
    )
    by_day = {r["day"]: r for r in result}
    records = []
    for day in days:
        row = by_day.get(day, {"indexed": 0, "matched": 0, "extra": 0, "failed": 0})
        complete = (
            row["indexed"] > 0 and row["matched"] == row["indexed"] and not row["extra"]
        )
        # Any record for a holiday means the calendar is wrong, so check that day.
        holiday = closed(day) and not row["indexed"] and not row["extra"]
        records.append(
            {**row, "day": day.isoformat(), "complete": complete, "closed": holiday}
        )
    expected = [d for d in records if not d["closed"]]
    return {
        "start": (through - timedelta(days=BASELINE.days - 1)).isoformat(),
        "through": through.isoformat(),
        "complete": all(d["complete"] for d in expected),
        "days_matched": sum(d["complete"] for d in records),
        "days_expected": len(expected),
        "indexed": sum(d["indexed"] for d in records),
        "matched": sum(d["matched"] for d in records),
        "days": records,
    }


def backfill(db, through: date):
    """Discover missing indexes first. Fetch only this window's unsaved bytes."""
    if through >= datetime.now(EASTERN).date():
        raise ValueError("Backfill requires a past filing day")
    drain(db)
    for record in coverage(db, through)["days"]:
        if record["indexed"] or record["closed"]:
            continue
        day = date.fromisoformat(record["day"])
        try:
            with sec_client(db) as client:
                result = discover_day(db, client, day)
        except httpx.HTTPStatusError as exc:
            if exc.response.status_code != 404:
                raise
            print(f"{day}: no index, coverage remains unknown", flush=True)
            continue
        print(f"{day}: {result['seen']} indexed, {result['added']} added", flush=True)

    for record in coverage(db, through)["days"]:
        if record["complete"] or not record["indexed"]:
            continue
        day = date.fromisoformat(record["day"])
        # Never busy-loop on a permanently failed or delayed job. Re-running
        # this command resumes from committed bytes without fetching them again.
        remaining = record["indexed"] - record["matched"]
        while remaining:
            batch = min(50, remaining)
            try:
                with sec_client(db) as client:
                    saved = download(db, client, batch, filing_day=day)
            finally:
                counts = drain(db)
            print(
                f"{day}: {saved} downloaded, {counts['processed']} processed, {counts['failed']} held",
                flush=True,
            )
            if saved < batch:
                break
            remaining -= saved
    return coverage(db, through)
