"""Read-only access to historical, example and EDGAR evidence, never mixed."""

import os
from contextlib import asynccontextmanager
from datetime import date
from typing import Annotated, Literal

from fastapi import Depends, FastAPI, HTTPException, Query
from fastapi.responses import HTMLResponse
from psycopg.rows import dict_row
from psycopg_pool import ConnectionPool

from . import display_name
from .demo import ROOT, render, replay
from .monitor import snapshot
from .signals import RULE_VERSION
from .verify import validate
from .window import coverage

Source = Literal["study-2025", "examples", "edgar"]
FilingDay = Annotated[date, Query(ge=date(1993, 1, 1), le=date(2100, 12, 31))]


@asynccontextmanager
async def lifespan(app):
    with ConnectionPool(
        os.environ["DATABASE_URL"],
        min_size=1,
        max_size=6,
        timeout=5,
        kwargs={
            "row_factory": dict_row,
        },
        open=False,
    ) as pool:
        app.state.pool = pool
        yield


app = FastAPI(title=display_name(), version=RULE_VERSION, lifespan=lifespan)


def connection():
    with app.state.pool.connection() as db:
        db.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
        db.execute("SET LOCAL TIME ZONE 'UTC'")
        db.execute("SET LOCAL statement_timeout = '15s'")
        yield db


DB = Annotated[object, Depends(connection)]


def study_row(db):
    row = db.execute(
        "SELECT * FROM studies WHERE source='study-2025' AND rule_version=%s",
        (RULE_VERSION,),
    ).fetchone()
    if not row:
        raise HTTPException(503, "Study not initialized")
    return row


@app.get("/", response_class=HTMLResponse, include_in_schema=False)
def home(db: DB):
    """Serve the same historical browser as the offline artifact, from persisted data."""
    report = study_row(db)["summary"]
    report["baseline"] = [
        r["payload"]
        for r in db.execute(
            """SELECT e.payload FROM episodes e JOIN current_revisions r ON r.id=e.revision
           WHERE r.source='study-2025' AND r.rule_version=%s ORDER BY e.filed,r.issuer,e.id""",
            (RULE_VERSION,),
        )
    ]
    validate(report)
    report["cases"] = replay((ROOT / "examples").glob("*.txt"))
    report["monitor_api"] = True
    return render(report)


@app.get("/health")
def health(db: DB):
    return {"study_loaded": bool(study_row(db)), "rule_version": RULE_VERSION}


@app.get("/api/monitor")
def monitor(db: DB, day: FilingDay | None = None):
    """One SEC filing day, with unique accession coverage if an index was loaded."""
    result = snapshot(db, day)
    if day and result["day"] not in result["days"]:
        raise HTTPException(404, "Filing day not imported")
    return result


@app.get("/api/coverage")
def window_coverage(db: DB, through: FilingDay):
    """Compare two weeks of original EDGAR accession sets without making SEC requests."""
    return coverage(db, through)


@app.get("/api/stats")
def stats(db: DB):
    """Report queue state explicitly; an empty EDGAR inbox is not live coverage."""
    return {
        "study": study_row(db),
        "inbox": db.execute(
            """SELECT source,state,count(*) AS documents,min(discovered_at) AS earliest,
               max(discovered_at) AS latest FROM inbox GROUP BY source,state ORDER BY source,state"""
        ).fetchall(),
        "last_successful_discovery": db.execute(
            "SELECT * FROM discoveries ORDER BY id DESC LIMIT 1"
        ).fetchone(),
        "filings_on_another_rule": db.execute(
            "SELECT count(*) AS n FROM filings WHERE rule_version<>%s", (RULE_VERSION,)
        ).fetchone()["n"],
        "amendments_held_for_review": db.execute(
            "SELECT count(*) AS n FROM filings WHERE form='4/A'"
        ).fetchone()["n"],
    }


@app.get("/api/clusters")
def clusters(
    db: DB,
    source: Source = "study-2025",
    ticker: Annotated[str | None, Query(max_length=40, pattern=r"^[ -~]*$")] = None,
    since: FilingDay | None = None,
    limit: Annotated[int, Query(ge=1, le=100)] = 25,
    offset: Annotated[int, Query(ge=0, le=1_000_000)] = 0,
):
    """Order by filing day, then stable episode ID. The default is the 2025 archive."""
    args = {
        "source": source,
        "version": RULE_VERSION,
        "ticker": ticker,
        "since": since,
        "limit": limit,
        "offset": offset,
    }
    query = """FROM episodes e JOIN current_revisions r ON e.revision=r.id
               WHERE r.source=%(source)s AND r.rule_version=%(version)s
                 AND (%(ticker)s::text IS NULL OR upper(e.ticker)=upper(%(ticker)s))
                 AND (%(since)s::date IS NULL OR e.filed >= %(since)s)"""
    total = db.execute("SELECT count(*) AS n " + query, args).fetchone()["n"]
    items = db.execute(
        """SELECT e.id,e.revision,e.payload - 'rows' AS summary,r.review_required """
        + query
        + " ORDER BY e.filed DESC,e.id DESC LIMIT %(limit)s OFFSET %(offset)s",
        args,
    ).fetchall()
    return {
        "source": source,
        "rule_version": RULE_VERSION,
        "total": total,
        "items": items,
    }


def sec_link(cik, accession):
    return (
        f"https://www.sec.gov/Archives/edgar/data/{int(cik)}/"
        f"{accession.replace('-', '')}/{accession}-index.html"
    )


@app.get("/api/clusters/{episode_id}")
def cluster(db: DB, episode_id: int):
    """Old IDs keep their original evidence, even when an issuer replay changes."""
    result = db.execute(
        """SELECT e.id,e.revision,e.payload,r.source,r.rule_version,r.cause,r.recorded_at,
                  r.review_required,c.id AS current_revision,c.review_required AS current_review_required
           FROM episodes e JOIN revisions r ON r.id=e.revision
           JOIN current_revisions c USING(source,rule_version,issuer) WHERE e.id=%s""",
        (episode_id,),
    ).fetchone()
    if not result:
        raise HTTPException(404, "Unknown cluster")
    event = result["payload"]
    for row in event["rows"]:
        row["sec_url"] = sec_link(event["issuer_cik"], row["accession"])
    return result


@app.get("/api/filings/{source}/{accession}")
def filing(db: DB, source: Literal["examples", "edgar"], accession: str):
    """Inspect the trade, decision, linked note text and document provenance."""
    result = db.execute(
        """SELECT f.evidence,f.processed_at,i.source,i.discovered_at,i.digest AS sha256
           FROM filings f JOIN inbox i USING(source,accession)
           WHERE f.source=%s AND f.accession=%s""",
        (source, accession),
    ).fetchone()
    if not result:
        raise HTTPException(404, "Unknown filing")
    result["sec_url"] = sec_link(result["evidence"]["issuer"], accession)
    return result


@app.get("/api/history/{source}/{issuer}")
def revisions(db: DB, source: Source, issuer: str):
    """All recorded issuer snapshots, including empty, amended and previous versions."""
    return db.execute(
        """SELECT r.id,r.rule_version,r.recorded_at,r.cause,r.review_required,
                  coalesce(array_agg(e.id ORDER BY e.id) FILTER (WHERE e.id IS NOT NULL),'{}') AS episode_ids
           FROM revisions r LEFT JOIN episodes e ON e.revision=r.id
           WHERE r.source=%s AND r.issuer=%s GROUP BY r.id ORDER BY r.id DESC""",
        (source, issuer),
    ).fetchall()
