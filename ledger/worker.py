"""EDGAR ingestion commands. Only `poll`, `watch` and `backfill` contact the SEC."""

import argparse
import json
from datetime import date
from pathlib import Path

from .demo import ROOT, build
from .discovery import poll
from .monitor import drain, snapshot, supervise, verify_day
from .store import (
    connect,
    enqueue,
    import_study,
    migrate,
    reclassify,
    verify_database,
)
from .window import backfill, coverage


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    cmds = parser.add_subparsers(dest="command", required=True)
    cmds.add_parser("init", help="Install schema and import pinned 2025 report")
    cmds.add_parser("examples", help="Enqueue and process the six selected excerpts")
    ingest = cmds.add_parser(
        "ingest", help="Enqueue complete SEC submissions named ACCESSION.txt"
    )
    ingest.add_argument("files", type=Path, nargs="+")
    fetch = cmds.add_parser(
        "poll", help="Discover, fetch, then process a bounded batch"
    )
    fetch.add_argument(
        "--day",
        type=date.fromisoformat,
        help="Use a daily master index instead of Atom",
    )
    fetch.add_argument("--limit", type=int, default=100)
    monitor = cmds.add_parser(
        "watch",
        help="Check the feed during filing hours and reconcile the previous weekday",
    )
    monitor.add_argument("--limit", type=int, default=200)
    for command, help_text in [
        ("coverage", "Check the 14-calendar-day filing window without network access"),
        ("backfill", "Fetch the missing SEC data for one 14-calendar-day window"),
    ]:
        window = cmds.add_parser(command, help=help_text)
        window.add_argument("through", type=date.fromisoformat)
    export = cmds.add_parser(
        "snapshot", help="Export the study with a dated EDGAR monitor snapshot"
    )
    export.add_argument("--output", type=Path, required=True)
    export.add_argument("--day", type=date.fromisoformat)
    retry = cmds.add_parser(
        "reparse", help="Retry a failed EDGAR filing, downloading it again if needed"
    )
    retry.add_argument("accession")
    check = cmds.add_parser(
        "verify-day", help="Compare processed accessions with a local SEC master index"
    )
    check.add_argument("day", type=date.fromisoformat)
    check.add_argument("index", type=Path)
    cmds.add_parser("drain", help="Process downloaded or locally supplied filings only")
    cmds.add_parser(
        "reclassify", help="Apply the current rule to filings screened by an older one"
    )
    cmds.add_parser(
        "verify", help="Read back immutable inputs and replay all revisions"
    )
    args = parser.parse_args()
    if args.command == "watch":
        return supervise(connect, args.limit)
    with connect() as db:
        if args.command == "init":
            migrate(db)
            result = {"imported": import_study(db)}
        elif args.command == "verify":
            result = verify_database(db)
        elif args.command == "reclassify":
            result = reclassify(db)
        elif args.command == "verify-day":
            result = verify_day(db, args.day, args.index.read_bytes())
        elif args.command in {"backfill", "coverage"}:
            check = backfill if args.command == "backfill" else coverage
            result = check(db, args.through)
            print(json.dumps(result))
            return 0 if result["complete"] else 2
        elif args.command == "snapshot":
            with db.transaction():
                db.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
                report = snapshot(db, args.day)
            if not report["items"]:
                parser.error("No EDGAR filings available for this day")
            report["days"] = [report["day"]]
            build(args.output, report)
            result = {
                "day": report["day"],
                "filings": len(report["items"]),
                **report["coverage"],
            }
        else:
            result = {}
            if args.command in {"ingest", "examples"}:
                examples = args.command == "examples"
                paths = (
                    sorted((ROOT / "examples").glob("*.txt"))
                    if examples
                    else args.files
                )
                result["added"] = sum(
                    enqueue(
                        db, "examples" if examples else "edgar", p.stem, p.read_bytes()
                    )
                    for p in paths
                )
            elif args.command == "poll":
                try:
                    result = poll(db, args.day, args.limit)
                except Exception:
                    drain(db)
                    raise
            elif args.command == "reparse":
                result["requeued"] = db.execute(
                    """UPDATE inbox SET state='pending',attempts=0,available_at=now()
                       WHERE source='edgar' AND accession=%s AND state='failed'""",
                    (args.accession,),
                ).rowcount
            result.update(drain(db))
        print(json.dumps(result))
        return int(bool(result.get("failed")))


if __name__ == "__main__":
    raise SystemExit(main())
