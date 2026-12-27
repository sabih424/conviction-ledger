"""One bounded EDGAR pass. No traffic on import, during demo, or from the API."""

import os
import re
import time
from contextlib import contextmanager
from datetime import date
from urllib.parse import urlsplit

import httpx
from defusedxml.ElementTree import fromstring

from .store import digest

HOST = "https://www.sec.gov"
ATOM = "/cgi-bin/browse-edgar?action=getcurrent&type=4&owner=only&count=100&output=atom"
INDEX = re.compile(
    r"/Archives/edgar/data/(\d{1,10})/(?:\d{18}/)?(\d{10}-\d{2}-\d{6})-index\.html?"
)
MASTER = re.compile(r"edgar/data/(\d{1,10})/(\d{10}-\d{2}-\d{6})\.txt")
FETCH_LOCK = -774193
# The SEC is refusing this client, which says nothing about the requested filing.
BLOCKED = {401, 403, 429}


class TooLarge(ValueError):
    """A response over the size limit. Asking again would not help."""


class Busy(RuntimeError):
    """Another process holds a lock that this one needs."""


def atom_entries(raw):
    root = fromstring(raw, forbid_dtd=True)
    if root.tag.rsplit("}", 1)[-1] != "feed":
        raise ValueError("Expected EDGAR Atom feed")
    for entry in root.findall("{*}entry"):
        category = entry.find("{*}category")
        form = category.get("term") if category is not None else None
        if form not in {"4", "4/A"}:
            continue
        for link in entry.findall("{*}link"):
            match = INDEX.fullmatch(urlsplit(link.get("href", "")).path)
            if match:
                yield match.groups()
                break
        else:
            raise ValueError("Missing EDGAR accession in Atom entry")


def daily_entries(raw, day=None):
    lines = raw.decode("latin-1").splitlines()
    if not any(
        line.strip().lower().replace(" ", "")
        == "cik|companyname|formtype|datefiled|filename"
        for line in lines
    ):
        raise ValueError("Expected EDGAR master index")
    for line in lines:
        fields = line.rsplit("|", 3)
        if len(fields) == 4 and fields[1] in {"4", "4/A"}:
            if day and date.fromisoformat(fields[2]) != day:
                raise ValueError("Index belongs to a different filing day")
            match = MASTER.fullmatch(fields[-1].strip())
            if not match:
                raise ValueError("Unexpected EDGAR index path")
            yield match.groups()


def discover(db, entries, kind):
    unique = {accession: cik for cik, accession in entries}
    if kind != "atom" and not unique:
        raise ValueError("Empty daily index cannot establish coverage")
    with db.transaction(), db.cursor() as cursor:
        cursor.executemany(
            """INSERT INTO inbox(source,accession,archive_cik) VALUES ('edgar',%s,%s)
               ON CONFLICT DO NOTHING""",
            list(unique.items()),
        )
        added = cursor.rowcount
        if kind != "atom":
            day = date.fromisoformat(kind)
            db.execute("DELETE FROM daily_members WHERE filing_day=%s", (day,))
            cursor.executemany(
                "INSERT INTO daily_members(filing_day,accession) VALUES (%s,%s)",
                [(day, accession) for accession in unique],
            )
        db.execute(
            "INSERT INTO discoveries(kind,seen,added) VALUES (%s,%s,%s)",
            (kind, len(unique), added),
        )
    return {"seen": len(unique), "added": added}


def pacing_hook():
    # Also space the first request of successive passes under the download lock.
    ready = time.monotonic() + 0.25

    def pace(_request):
        nonlocal ready
        time.sleep(max(0, ready - time.monotonic()))
        ready = time.monotonic() + 0.25

    return pace


def fetch(client, path):
    with client.stream("GET", HOST + path) as response:
        response.raise_for_status()
        body = bytearray()
        for chunk in response.iter_bytes():
            if len(body) + len(chunk) > 32 * 1024 * 1024:
                raise TooLarge("SEC response exceeds 32 MiB")
            body.extend(chunk)
        return bytes(body)


def download(db, client, limit, *, filing_day=None):
    """Session-level fetch lock held by caller. A crash leaves the job pending."""
    downloaded = 0
    for _ in range(limit):
        job = db.execute(
            """SELECT * FROM inbox i WHERE source='edgar' AND state='pending'
               AND raw IS NULL AND available_at<=now()
               AND (%s::date IS NULL OR EXISTS (
                    SELECT 1 FROM daily_members m WHERE m.filing_day=%s AND m.accession=i.accession
               )) ORDER BY discovered_at,accession LIMIT 1""",
            (filing_day, filing_day),
        ).fetchone()
        if not job:
            break
        accession = job["accession"]
        try:
            raw = fetch(
                client, f"/Archives/edgar/data/{job['archive_cik']}/{accession}.txt"
            )
        except (httpx.HTTPError, ValueError) as exc:
            status = (
                exc.response.status_code
                if isinstance(exc, httpx.HTTPStatusError)
                else None
            )
            attempts = job["attempts"] + 1
            oversized = isinstance(exc, TooLarge)
            retry = status in BLOCKED or (
                attempts < 5
                and not oversized
                and (status in {None, 404} or status >= 500)
            )
            db.execute(
                """UPDATE inbox SET state=%s, attempts=%s, error=%s,
                   available_at=clock_timestamp() + %s * interval '1 second'
                   WHERE source='edgar' AND accession=%s AND raw IS NULL""",
                (
                    "pending" if retry else "failed",
                    attempts,
                    str(status or type(exc).__name__),
                    60 * 2 ** min(attempts - 1, 6),
                    accession,
                ),
            )
            if oversized:
                continue
            if status in BLOCKED or status is None or status >= 500:
                raise
            continue
        db.execute(
            """UPDATE inbox SET raw=%s,digest=%s,attempts=attempts+1,error=NULL
               WHERE source='edgar' AND accession=%s AND raw IS NULL""",
            (raw, digest(raw), accession),
        )
        downloaded += 1
    return downloaded


def user_agent():
    agent = os.environ.get("SEC_USER_AGENT", "")
    if not re.fullmatch(r"\S[^\r\n]+ [^@\s]+@[^@\s]+\.[^@\s]+", agent):
        raise ValueError("Set SEC_USER_AGENT to your organization and contact email")
    return agent


@contextmanager
def sec_client(db):
    agent = user_agent()
    if not db.execute(
        "SELECT pg_try_advisory_lock(%s::bigint) AS ok", (FETCH_LOCK,)
    ).fetchone()["ok"]:
        raise Busy("A SEC download pass is already active")
    try:
        with httpx.Client(
            headers={"User-Agent": agent},
            timeout=20,
            follow_redirects=False,
            event_hooks={"request": [pacing_hook()]},
        ) as client:
            yield client
    finally:
        db.execute("SELECT pg_advisory_unlock(%s::bigint)", (FETCH_LOCK,))


def discover_day(db, client, day: date):
    quarter = (day.month - 1) // 3 + 1
    path = (
        f"/Archives/edgar/daily-index/{day.year}/QTR{quarter}/master.{day:%Y%m%d}.idx"
    )
    return discover(db, daily_entries(fetch(client, path), day), day.isoformat())


def poll(db, day: date | None, limit: int):
    if not 1 <= limit <= 1000:
        raise ValueError("Download limit must be between 1 and 1000")
    with sec_client(db) as client:
        if day:
            result = discover_day(db, client, day)
        else:
            result = discover(db, atom_entries(fetch(client, ATOM)), "atom")
        result["downloaded"] = download(db, client, limit)
        return result
