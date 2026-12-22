"""Build a checked research snapshot, never deploy or send notifications."""

import argparse
import json
import subprocess
import sys
from datetime import date
from pathlib import Path
from tempfile import TemporaryDirectory

from .demo import ROOT, build
from .monitor import snapshot
from .store import connect, digest, verify_database
from .window import coverage


def package(db, through, output):
    """Publish locally only after checking the source replay and exact day sets."""
    replay = verify_database(db)
    with db.transaction():
        db.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
        window = coverage(db, through)
        if not window["complete"]:
            return {"built": False, "reason": "Incomplete SEC window", "window": window}
        report = snapshot(db, through)
    if not report["items"]:
        return {"built": False, "reason": "Select an indexed filing day"}
    report["days"] = [report["day"]]
    output.parent.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(dir=output.parent) as stage:
        candidate = Path(stage) / "index.html"
        build(candidate, report)
        checksum = digest(candidate.read_bytes())
        candidate.replace(output)
    return {
        "built": True,
        "through": through.isoformat(),
        "filings_matched": window["matched"],
        "sha256": checksum,
        **replay,
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("through", type=date.fromisoformat)
    parser.add_argument("--archives", required=True, type=Path)
    parser.add_argument("--originals", required=True, type=Path)
    parser.add_argument("--output", type=Path, default=ROOT / "dist/verified.html")
    args = parser.parse_args()
    if args.output.suffix.lower() != ".html":
        parser.error("Use an HTML output path")
    checks = [
        ["unittest", "discover", "-s", "tests"],
        ["unittest", "discover", "-s", "integration"],
        [
            "ledger.verify",
            "--archives",
            str(args.archives.resolve()),
            "--originals",
            str(args.originals.resolve()),
        ],
    ]
    for command in checks:
        subprocess.run([sys.executable, "-m", *command], check=True, cwd=ROOT)
    with connect() as db:
        result = package(db, args.through, args.output)
    print(json.dumps(result))
    return 0 if result["built"] else 2


if __name__ == "__main__":
    raise SystemExit(main())
