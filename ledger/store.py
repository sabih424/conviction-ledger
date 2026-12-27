"""Immutable source evidence and append-only, issuer-scoped replay snapshots."""

import json
import os
from collections import Counter, defaultdict
from dataclasses import asdict
from datetime import date, datetime
from decimal import Decimal
from hashlib import sha256
from pathlib import Path

import psycopg
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb

from .demo import ROOT
from .edgar import parse
from .signals import ELIGIBLE, RULE_VERSION, Buy, classify, detect
from .verify import require, validate


def connect():
    return psycopg.connect(
        os.environ["DATABASE_URL"], row_factory=dict_row, autocommit=True
    )


def migrate(db):
    with db.transaction():
        db.execute(Path(__file__).with_name("schema.sql").read_text(encoding="utf-8"))


def digest(raw):
    return sha256(raw).hexdigest()


def publish(db, source, issuer, cause, events, review=False):
    revision = db.execute(
        """INSERT INTO revisions(source,issuer,rule_version,cause,review_required)
           VALUES (%s,%s,%s,%s,%s) RETURNING id""",
        (source, issuer, RULE_VERSION, cause, review),
    ).fetchone()["id"]
    with db.cursor() as cursor:
        cursor.executemany(
            """INSERT INTO episodes(revision,ticker,filed,accepted_at,payload)
               VALUES (%s,%s,%s,%s,%s)""",
            [
                (
                    revision,
                    event["ticker"],
                    event["filing_date"],
                    event.get("accepted_at"),
                    Jsonb(event),
                )
                for event in events
            ],
        )


def pinned():
    report = json.loads((ROOT / "study-2025.json").read_text(encoding="utf-8"))
    validate(report)
    return report, digest(json.dumps(report, sort_keys=True).encode())


def import_study(db):
    report, checksum = pinned()
    by_issuer = defaultdict(list)
    for event in report.pop("baseline"):
        by_issuer[event["issuer_cik"]].append(event)
    with db.transaction():
        added = db.execute(
            """INSERT INTO studies VALUES ('study-2025',%s,%s,%s)
               ON CONFLICT DO NOTHING""",
            (RULE_VERSION, checksum, Jsonb(report)),
        ).rowcount
        if not added:
            existing = db.execute(
                "SELECT digest FROM studies WHERE source='study-2025' AND rule_version=%s",
                (RULE_VERSION,),
            ).fetchone()
            require(
                existing["digest"] == checksum, "Changed report needs a new version"
            )
            return False
        for issuer, events in by_issuer.items():
            publish(db, "study-2025", issuer, checksum, events)
    return True


def enqueue(db, source, accession, raw):
    checksum = digest(raw)
    with db.transaction():
        added = db.execute(
            """INSERT INTO inbox(source,accession,raw,digest) VALUES (%s,%s,%s,%s)
               ON CONFLICT DO NOTHING""",
            (source, accession, raw, checksum),
        ).rowcount
        if not added:
            # A discovered filing whose download is outstanding or failed has no bytes yet.
            added = db.execute(
                """UPDATE inbox SET raw=%s,digest=%s,state='pending',error=NULL,available_at=now()
                   WHERE source=%s AND accession=%s AND raw IS NULL""",
                (raw, checksum, source, accession),
            ).rowcount
        if not added:
            item = db.execute(
                "SELECT digest FROM inbox WHERE source=%s AND accession=%s",
                (source, accession),
            ).fetchone()
            require(item["digest"] == checksum, f"Conflicting bytes for {accession}")
    return bool(added)


def evidence(f):
    doc = asdict(f)
    for original, row in zip(f.rows, doc["rows"], strict=True):
        row["decision"] = classify(f, original)
        row["value"] = original.value
    # Decimal and date values stay exact strings in JSON and API responses.
    return json.loads(json.dumps(doc, default=str))


def project(documents):
    observations = []
    by_id = {d["accession"]: d for d in documents}
    for d in documents:
        for r in d["rows"]:
            if r["decision"] == ELIGIBLE:
                buy = Buy(
                    d["issuer"],
                    d["owners"][0]["cik"],
                    d["accession"],
                    r["key"],
                    date.fromisoformat(r["traded"]),
                    Decimal(r["value"]),
                    Decimal(r["price"]),
                )
                observations.append((datetime.fromisoformat(d["accepted"]), buy))
    events = []
    for signal in detect(observations):
        latest = max(
            (by_id[b.accession] for b in signal.members),
            key=lambda d: (datetime.fromisoformat(d["accepted"]), d["accession"]),
        )
        events.append(
            {
                "issuer_cik": signal.issuer,
                "ticker": latest["ticker"],
                "company": latest["company"],
                "accepted_at": signal.known_at.isoformat(),
                "filing_date": latest["filed"],
                "buyers": signal.buyers,
                "reported_value": str(signal.total),
                "rows": [
                    {
                        "accession": b.accession,
                        "row": b.key,
                        "owner_cik": b.owner,
                        "owner": by_id[b.accession]["owners"][0]["name"],
                        "traded": b.traded.isoformat(),
                        "filed": by_id[b.accession]["filed"],
                        "price": str(b.price),
                        "value": str(b.value),
                    }
                    for b in signal.members
                ],
            }
        )
    return events


def lock_issuer(db, issuer):
    db.execute("SELECT pg_advisory_xact_lock(%s::bigint)", (int(issuer),))


def reclassify_issuer(db, source, issuer):
    """Re-read one issuer's saved filings under the current rule, in a transaction.

    Earlier versions keep their revisions and episodes. The replay follows the order
    in which filings were first processed, so each still has its own revision.
    """
    lock_issuer(db, issuer)
    if not db.execute(
        "SELECT 1 FROM filings WHERE source=%s AND issuer=%s AND rule_version<>%s LIMIT 1",
        (source, issuer, RULE_VERSION),
    ).fetchone():
        return 0
    # Present if this rule version was active before and is being restored.
    done = {
        r["cause"]
        for r in db.execute(
            "SELECT cause FROM revisions WHERE source=%s AND issuer=%s AND rule_version=%s",
            (source, issuer, RULE_VERSION),
        )
    }
    history = []
    for r in db.execute(
        """SELECT f.accession,i.raw,i.digest FROM filings f JOIN inbox i USING(source,accession)
           WHERE f.source=%s AND f.issuer=%s ORDER BY (
               SELECT min(r.id) FROM revisions r
               WHERE r.source=f.source AND r.issuer=f.issuer AND r.cause=f.accession)""",
        (source, issuer),
    ).fetchall():
        require(digest(r["raw"]) == r["digest"], "Input checksum mismatch")
        doc = evidence(parse(r["raw"].decode("utf-8-sig")))
        history.append(doc)
        db.execute(
            "UPDATE filings SET evidence=%s,rule_version=%s WHERE source=%s AND accession=%s",
            (Jsonb(doc), RULE_VERSION, source, r["accession"]),
        )
        if r["accession"] not in done:
            review = any(d["form"] == "4/A" for d in history)
            publish(db, source, issuer, r["accession"], project(history), review)
    return len(history)


def reclassify(db):
    """Commit one issuer at a time, so an interrupted run resumes where it stopped."""
    issuers = filings = 0
    for r in db.execute(
        "SELECT DISTINCT source,issuer FROM filings WHERE rule_version<>%s ORDER BY 1,2",
        (RULE_VERSION,),
    ).fetchall():
        with db.transaction():
            count = reclassify_issuer(db, r["source"], r["issuer"])
        issuers += bool(count)
        filings += count
    return {
        "rule_version": RULE_VERSION,
        "issuers": issuers,
        "filings_reclassified": filings,
    }


def record(db, source, filing, doc):
    """Save one filing and its issuer's new revision, in the caller's transaction."""
    db.execute(
        """INSERT INTO filings(source,accession,issuer,accepted_at,form,evidence,rule_version)
           VALUES (%s,%s,%s,%s,%s,%s,%s)""",
        (
            source,
            filing.accession,
            filing.issuer,
            filing.accepted,
            filing.form,
            Jsonb(doc),
            RULE_VERSION,
        ),
    )
    history = [
        r["evidence"]
        for r in db.execute(
            "SELECT evidence FROM filings WHERE source=%s AND issuer=%s ORDER BY accepted_at,accession",
            (source, filing.issuer),
        )
    ]
    review = any(f["form"] == "4/A" for f in history)
    publish(db, source, filing.issuer, filing.accession, project(history), review)


def process_one(db):
    """No network while locked. A process crash rolls the claim and all writes back."""
    with db.transaction():
        job = db.execute(
            """SELECT * FROM inbox WHERE state='pending' AND raw IS NOT NULL
               AND available_at <= now() ORDER BY discovered_at,accession
               LIMIT 1 FOR UPDATE SKIP LOCKED"""
        ).fetchone()
        if job is None:
            return None
        source, accession = job["source"], job["accession"]
        try:
            require(digest(job["raw"]) == job["digest"], "Input checksum mismatch")
            filing = parse(job["raw"].decode("utf-8-sig"))
            require(filing.accession == accession, "Accession mismatch")
            doc = evidence(filing)
        except Exception as exc:  # noqa: BLE001
            # Nothing above writes. Hold out any document we cannot read, whatever the
            # reason: rolling back would leave it first in line and block the queue.
            db.execute(
                """UPDATE inbox SET state='failed',error=%s WHERE source=%s AND accession=%s""",
                (f"Invalid source: {type(exc).__name__}", source, accession),
            )
            return "failed"

        # READ COMMITTED: acquire this before reading other workers' accepted filings.
        lock_issuer(db, filing.issuer)
        # Never combine decisions from two rule versions in one replay.
        try:
            with db.transaction():
                reclassify_issuer(db, source, filing.issuer)
        except psycopg.Error:
            raise
        except Exception as exc:  # noqa: BLE001
            db.execute(
                "UPDATE inbox SET state='failed',error=%s WHERE source=%s AND accession=%s",
                (f"Issuer needs reclassify: {type(exc).__name__}", source, accession),
            )
            return "failed"
        try:
            with db.transaction():
                record(db, source, filing, doc)
        except (psycopg.DataError, psycopg.errors.ProgramLimitExceeded) as exc:
            # The database refused this document's content. Retrying cannot help.
            db.execute(
                "UPDATE inbox SET state='failed',error=%s WHERE source=%s AND accession=%s",
                (f"Not storable: {type(exc).__name__}", source, accession),
            )
            return "failed"
        db.execute(
            "UPDATE inbox SET state='processed',error=NULL WHERE source=%s AND accession=%s",
            (source, accession),
        )
        return "processed"


def drain(db):
    totals = Counter(iter(lambda: process_one(db), None))
    return {"processed": totals["processed"], "failed": totals["failed"]}


def verify_database(db):
    """Read back the database in one consistent snapshot, including superseded replays."""
    report, checksum = pinned()
    with db.transaction():
        db.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
        stored = db.execute(
            "SELECT * FROM studies WHERE source='study-2025' AND rule_version=%s",
            (RULE_VERSION,),
        ).fetchone()
        expected = report.pop("baseline")
        require(
            stored and stored["digest"] == checksum and stored["summary"] == report,
            "Missing or inconsistent study",
        )
        rows = db.execute(
            """SELECT payload FROM episodes e JOIN current_revisions r ON r.id=e.revision
               WHERE r.source='study-2025' AND r.rule_version=%s""",
            (RULE_VERSION,),
        )
        require(
            sorted((r["payload"] for r in rows), key=str_key)
            == sorted(expected, key=str_key),
            "Historical evidence mismatch",
        )
        histories = defaultdict(list)
        checked = 0
        for r in db.execute(
            """SELECT r.id,r.source,r.issuer,r.cause,r.review_required,i.raw,i.digest,
                      f.evidence,i.state FROM revisions r
               LEFT JOIN inbox i ON i.source=r.source AND i.accession=r.cause
               LEFT JOIN filings f ON f.source=r.source AND f.accession=r.cause
               WHERE r.source!='study-2025' AND r.rule_version=%s ORDER BY r.id""",
            (RULE_VERSION,),
        ):
            require(
                r["state"] == "processed" and digest(r["raw"]) == r["digest"],
                "Source mismatch",
            )
            filing = parse(r["raw"].decode("utf-8-sig"))
            doc = evidence(filing)
            require(
                doc == r["evidence"]
                and filing.accession == r["cause"]
                and filing.issuer == r["issuer"],
                "Filing mismatch",
            )
            history = histories[r["source"], r["issuer"]]
            history.append(doc)
            events = [
                row["payload"]
                for row in db.execute(
                    "SELECT payload FROM episodes WHERE revision=%s ORDER BY id",
                    (r["id"],),
                )
            ]
            require(
                events == project(history)
                and r["review_required"] == any(d["form"] == "4/A" for d in history),
                f"Revision {r['id']} mismatch",
            )
            checked += 1
        require(
            checked == db.execute("SELECT count(*) AS n FROM filings").fetchone()["n"],
            "Unversioned filing",
        )
    return {"historical_episodes": len(expected), "filing_revisions": checked}


def str_key(event):
    return json.dumps(event, sort_keys=True)
