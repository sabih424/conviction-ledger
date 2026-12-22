"""Build an offline, read-only browser from the study and selected original filings."""

import argparse
import json
from html import escape
from pathlib import Path

from . import display_name
from .edgar import parse
from .signals import ELIGIBLE, classify, detect, purchase

ROOT = Path(__file__).resolve().parents[1]


def replay(paths):
    filings = sorted(
        (parse(path.read_text(encoding="utf-8")) for path in paths),
        key=lambda f: (f.accepted, f.accession),
    )
    observations = []
    cases = {}
    for f in filings:
        (row,) = f.rows
        (owner,) = f.owners
        reason = classify(f, row)
        if reason == ELIGIBLE:
            observations.append((f.accepted, purchase(f, row)))
        cases.setdefault(f.ticker, []).append(
            {
                "company": f.company,
                "issuer": f.issuer,
                "accession": f.accession,
                "at": f.accepted.strftime("%I:%M:%S %p ET"),
                "filed": f.filed.isoformat(),
                "traded": row.traded.isoformat(),
                "role": owner.role,
                "owner": owner.name,
                "shares": str(row.shares),
                "price": str(row.price),
                "value": str(row.value),
                "reason": reason,
                "note": row.notes[0] if row.notes else "",
                "trigger": any(
                    s.issuer == f.issuer and s.known_at == f.accepted
                    for s in detect(observations)
                ),
            }
        )
    return cases


def render(study):
    template = (ROOT / "web/index.html").read_text(encoding="utf-8")
    # Treat all filing text as untrusted, including closing script tags.
    payload = json.dumps(study, separators=(",", ":")).replace("<", r"\u003c")
    before, after = template.split("__STUDY__")
    return before.replace("__BRAND__", escape(display_name())) + payload + after


def build(output, monitor=None):
    study = json.loads((ROOT / "study-2025.json").read_text(encoding="utf-8"))
    study["cases"] = replay((ROOT / "examples").glob("*.txt"))
    if monitor is not None:
        study["monitor"] = monitor
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(render(study), encoding="utf-8")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, default=ROOT / "dist/index.html")
    build(parser.parse_args().output)
