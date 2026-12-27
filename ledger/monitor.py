"""Optional EDGAR scheduler and read-only, day-scoped monitor snapshots."""

import time
from datetime import date, datetime, timedelta
from xml.etree.ElementTree import ParseError

import httpx
import psycopg

from .discovery import BLOCKED, Busy, daily_entries, poll, user_agent
from .edgar import EASTERN
from .holidays import accepts_filings, previous_filing_day
from .signals import ELIGIBLE, RULE_VERSION
from .store import drain
from .window import coverage

WATCH_LOCK = -774194
INTERVAL = timedelta(minutes=10)


def next_poll(now):
    """Use Eastern calendar dates so DST changes don't shift opening time."""
    target = now + INTERVAL
    if (target.hour, target.minute) > (22, 15):
        target = (target + timedelta(days=1)).replace(
            hour=6, minute=0, second=0, microsecond=0
        )
    if target.hour < 6 or not accepts_filings(target.date()):
        target = target.replace(hour=6, minute=0, second=0, microsecond=0)
        while not accepts_filings(target.date()):
            target += timedelta(days=1)
    return target


def set_state(db, status, scheduled=None):
    db.execute(
        """INSERT INTO monitor_state(status,next_check) VALUES (%s,%s)
           ON CONFLICT (singleton) DO UPDATE SET status=excluded.status,
           updated_at=clock_timestamp(),next_check=excluded.next_check""",
        (status, scheduled),
    )


def cycle(db, now, limit):
    """Reconcile the previous filing day once an index exists, not on every pass."""
    try:
        opened = 6 <= now.hour and (now.hour, now.minute) <= (22, 15)
        if opened and accepts_filings(now.date()):
            poll(db, None, limit)
        day = previous_filing_day(now.date())
        if not db.execute(
            "SELECT 1 FROM daily_members WHERE filing_day=%s LIMIT 1", (day,)
        ).fetchone():
            try:
                poll(db, day, limit)
            except httpx.HTTPStatusError as exc:
                if exc.response.status_code != 404:
                    raise
                # Not published yet, or a closure that the holiday calendar lacks.
                return "Index unavailable"
        return "Scheduled"
    finally:
        # A late network failure must not leave earlier successful downloads unprocessed.
        drain(db)


def watch(db, limit):
    user_agent()
    if not 1 <= limit <= 1000:
        raise ValueError("Download limit must be between 1 and 1000")
    if not db.execute(
        "SELECT pg_try_advisory_lock(%s::bigint) AS ok", (WATCH_LOCK,)
    ).fetchone()["ok"]:
        raise Busy("The monitor is already running")
    try:
        failures = 0
        while True:
            set_state(db, "Checking")
            try:
                status = cycle(db, datetime.now(EASTERN), limit)
                failures = 0
            except Busy:
                # A manual poll or backfill has the download lock. Try the next pass.
                status = "Waiting for another download"
            except (httpx.HTTPError, ValueError, ParseError) as exc:
                code = (
                    exc.response.status_code
                    if isinstance(exc, httpx.HTTPStatusError)
                    else None
                )
                status = f"HTTP {code}" if code else "Feed unavailable"
                failures += 1
                if code in BLOCKED or failures >= 3:
                    set_state(db, "Paused: " + status)
                    return 1
            now = datetime.now(EASTERN)
            scheduled = next_poll(now)
            set_state(db, status, scheduled)
            print(f"{status}; next check {scheduled.isoformat()}", flush=True)
            time.sleep(max(0, scheduled.timestamp() - time.time()))
    except KeyboardInterrupt:
        set_state(db, "Stopped")
        return 0
    finally:
        db.execute("SELECT pg_advisory_unlock(%s::bigint)", (WATCH_LOCK,))


def supervise(connect, limit):
    """Keep watching across database restarts. A failed first connection is an error."""
    connected = dropped = False
    try:
        while True:
            try:
                with connect() as db:
                    connected = True
                    return watch(db, limit)
            except (psycopg.OperationalError, Busy) as exc:
                # After a drop, the old session can briefly hold the monitor lock.
                if not connected or (isinstance(exc, Busy) and not dropped):
                    raise
                dropped = True
                print("Database unavailable; reconnecting in 30 seconds", flush=True)
            time.sleep(30)
    except KeyboardInterrupt:
        return 0


def verify_day(db, day, raw):
    """Compare actual sets: equal counts can conceal a missing and an extra filing."""
    expected = {accession for _, accession in daily_entries(raw, day)}
    if not expected:
        raise ValueError("No Form 4 or 4/A records in index")
    loaded = {
        r["accession"]
        for r in db.execute(
            """SELECT accession FROM filings WHERE source='edgar' AND evidence->>'filed'=%s""",
            (day.isoformat(),),
        )
    }
    if loaded != expected:
        raise ValueError(
            f"Index mismatch: {len(expected - loaded)} missing, {len(loaded - expected)} extra"
        )
    return {"day": day.isoformat(), "matched": len(loaded)}


def live_clusters(db, through):
    """Current EDGAR clusters disclosed by the end of a day, newest first."""
    return [
        {**r["payload"], "id": r["id"], "review_required": r["review_required"]}
        for r in db.execute(
            """SELECT e.id,e.payload,r.review_required
               FROM episodes e JOIN current_revisions r ON r.id=e.revision
               WHERE r.source='edgar' AND r.rule_version=%s AND e.filed<=%s
               ORDER BY e.accepted_at DESC,e.id DESC""",
            (RULE_VERSION, through),
        )
    ]


def snapshot(db, day: date | None = None):
    """Summarize exactly one day of SEC evidence, excluding examples and study data."""
    dates = db.execute(
        """SELECT filing_day::text AS day FROM daily_members
           UNION SELECT evidence->>'filed' FROM filings WHERE source='edgar'
           ORDER BY day DESC"""
    ).fetchall()
    days = [r["day"] for r in dates]
    selected = day.isoformat() if day else days[0] if days else None
    window = coverage(db, date.fromisoformat(selected)) if selected else None
    today = (
        next((r for r in window["days"] if r["day"] == selected), {}) if window else {}
    )
    items = []
    for row in db.execute(
        """SELECT evidence,discovered_at,processed_at FROM filings JOIN inbox USING (source,accession)
           WHERE source='edgar' AND evidence->>'filed'=%s ORDER BY accepted_at DESC, accession""",
        (selected,),
    ):
        doc = row["evidence"]
        items.append(
            {
                "ticker": doc["ticker"],
                "company": doc["company"],
                "issuer": doc["issuer"],
                "form": doc["form"],
                "accession": doc["accession"],
                "accepted": doc["accepted"],
                "discovered": row["discovered_at"].isoformat(),
                "processed": row["processed_at"].isoformat(),
                "owners": [o["name"] for o in doc["owners"]],
                "purchases": sum(r["decision"] == ELIGIBLE for r in doc["rows"]),
                "rows": [
                    {
                        k: r[k]
                        for k in (
                            "key",
                            "traded",
                            "security",
                            "code",
                            "side",
                            "decision",
                            "value",
                        )
                    }
                    for r in doc["rows"]
                ],
            }
        )
    state = db.execute(
        "SELECT status,updated_at,next_check FROM monitor_state"
    ).fetchone()
    last_feed = db.execute(
        "SELECT completed_at FROM discoveries WHERE kind='atom' ORDER BY id DESC LIMIT 1"
    ).fetchone()
    return {
        "status": state["status"] if state else "Manual import",
        "next_check": state["next_check"].isoformat()
        if state and state["next_check"]
        else None,
        "last_feed": last_feed["completed_at"].isoformat() if last_feed else None,
        "as_of": datetime.now(EASTERN).isoformat(),
        "days": days,
        "day": selected,
        "coverage": {
            key: today.get(key, 0) for key in ("indexed", "matched", "failed")
        },
        "window": window,
        "clusters": live_clusters(db, selected) if selected else [],
        "items": items,
    }
