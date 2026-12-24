"""Label published clusters by hand, then estimate precision from the random sample.

The page shows source facts only: never the running score, or why a cluster was picked.
"""

import argparse
import json
import os
import re
from collections import Counter
from datetime import UTC, datetime
from hashlib import sha256
from math import sqrt
from pathlib import Path
from random import Random
from threading import Lock
from typing import Literal
from zipfile import ZipFile

from fastapi import FastAPI, HTTPException
from fastapi.responses import HTMLResponse
from pydantic import BaseModel, Field
from starlette.middleware.trustedhost import TrustedHostMiddleware

from .demo import ROOT
from .signals import RULE_VERSION
from .study import read_quarter
from .verify import require, validate

SEED = 407
SAMPLE = 100
BLIND = 25
REASONS = Literal[
    "",
    "company offering or IPO",
    "private or negotiated deal",
    "conversion or compensation",
    "reinvestment or purchase plan",
    "unlisted fund at a set price",
    "one decision, several filers",
    "data error",
    "other",
]
SUSPECT_NOTE = re.compile(
    r"registered direct|purchase agreement|private (?:purchase|offering)|"
    r"conversion agreement|pursuant to a conversion",
    re.IGNORECASE,
)


def cluster_id(event):
    """Identify exact membership, so a label never moves to a changed cluster."""
    rows = sorted(f"{r['accession']}:{r['row']}" for r in event["rows"])
    return sha256("\n".join(rows).encode()).hexdigest()[:16]


def details(archives, wanted):
    """Read price, role and footnotes for the published rows from the SEC archives."""
    found = {}
    counts, seen = Counter(), set()
    for path in archives:
        with ZipFile(path) as archive:
            for f in read_quarter(archive, counts, seen):
                for row in f.rows:
                    key = f.accession, row.key
                    if key in wanted:
                        found[key] = {
                            "role": f.owners[0].role,
                            "security": row.security,
                            "shares": str(row.shares),
                            "price": str(row.price),
                            "trade_notes": list(row.trade_notes),
                            "other_notes": [
                                n for n in row.notes if n not in row.trade_notes
                            ],
                        }
    require(found.keys() == wanted, "Archives do not contain every published row")
    return found


def suspect(event):
    """Worth a look, not a verdict: one shared price and day, no ticker, or note text."""
    trades = {}
    for r in event["rows"]:
        trades.setdefault(r["owner_cik"], set()).add((r["traded"], r["price"]))
    return (
        bool(set.intersection(*trades.values()))
        or event["ticker"].strip().lower() in {"", "none", "n/a"}
        or any(
            SUSPECT_NOTE.search(note)
            for r in event["rows"]
            for note in r["trade_notes"] + r["other_notes"]
        )
    )


def build_queue(report, found):
    """A fixed random sample first, then the suspects that it did not include."""
    events = {}
    for event in report["baseline"]:
        rows = [{**r, **found[r["accession"], r["row"]]} for r in event["rows"]]
        events[cluster_id(event)] = {**event, "id": cluster_id(event), "rows": rows}
    require(len(events) == len(report["baseline"]), "Cluster IDs are not unique")
    random = Random(SEED)
    ids = sorted(events)
    sample = random.sample(ids, min(SAMPLE, len(ids)))
    chosen = set(sample)
    extra = [i for i in ids if i not in chosen and suspect(events[i])]
    random.shuffle(extra)
    return [{**events[i], "group": "random"} for i in sample] + [
        {**events[i], "group": "suspect"} for i in extra
    ]


def load(path):
    if not path.exists():
        return {}
    saved = json.loads(path.read_text(encoding="utf-8"))
    require(
        (saved["rule_version"], saved["seed"], saved["sample"])
        == (RULE_VERSION, SEED, SAMPLE),
        "Labels belong to a different rule version or sample",
    )
    return saved["labels"]


def save(path, labels):
    path.parent.mkdir(parents=True, exist_ok=True)
    stage = path.with_suffix(".tmp")
    body = {
        "rule_version": RULE_VERSION,
        "seed": SEED,
        "sample": SAMPLE,
        "labels": labels,
    }
    stage.write_text(
        json.dumps(body, indent=2, sort_keys=True, ensure_ascii=False) + "\n",
        encoding="utf-8",
        newline="\n",
    )
    os.replace(stage, path)


def interval(hits, n):
    """Wilson 95% interval. It behaves near 0% and 100%, unlike the simple formula."""
    z = 1.96
    p = hits / n
    middle = (p + z * z / (2 * n)) / (1 + z * z / n)
    half = z * sqrt(p * (1 - p) / n + z * z / (4 * n * n)) / (1 + z * z / n)
    return max(0.0, middle - half), min(1.0, middle + half)


def score(labels):
    """Only the random sample can estimate precision. Suspects are counted apart."""
    groups = {}
    for group in ("random", "suspect"):
        items = [v for v in labels.values() if v["group"] == group]
        counts = Counter(v["label"] for v in items)
        groups[group] = {
            "labeled": len(items),
            **{k: counts[k] for k in ("real", "not real", "unsure")},
            "reasons": dict(
                Counter(v["reason"] for v in items if v["reason"]).most_common()
            ),
        }
    result = {"rule_version": RULE_VERSION, **groups, "precision": None}
    if groups["random"]["labeled"] < SAMPLE:
        result["note"] = f"Label all {SAMPLE} random clusters before quoting a figure"
        return result
    real, unsure = groups["random"]["real"], groups["random"]["unsure"]
    low, high = interval(real, SAMPLE)
    result["precision"] = {
        "confirmed_real": real / SAMPLE,
        "interval_95": [round(low, 3), round(high, 3)],
        "if_every_unsure_were_real": (real + unsure) / SAMPLE,
    }
    return result


def compare(mine, suggested, ids):
    """Agreement on clusters a person labeled first. Refuses early, to keep it blind."""
    left = sum(i not in mine for i in ids)
    require(
        not left, f"Label the first {len(ids)} clusters before comparing: {left} left"
    )
    pairs = [(mine[i], suggested[i]) for i in ids]
    return {
        "compared": len(ids),
        "same_label": sum(a["label"] == b["label"] for a, b in pairs),
        "person_then_ai": dict(
            Counter(f"{a['label']} / {b['label']}" for a, b in pairs).most_common()
        ),
        "different": [
            {
                "ticker": a["ticker"],
                "filing_date": a["filing_date"],
                "person": {k: a[k] for k in ("label", "reason", "note")},
                "ai": {k: b[k] for k in ("label", "reason", "note", "source")},
            }
            for a, b in pairs
            if a["label"] != b["label"]
        ],
    }


class Label(BaseModel):
    id: str
    label: Literal["real", "not real", "unsure"]
    reason: REASONS = ""
    note: str = Field("", max_length=2000)


def create_app(queue, path):
    app = FastAPI(title="Cluster labels", docs_url=None, redoc_url=None)
    # Local tool: refuse other host names, which blocks DNS rebinding.
    app.add_middleware(
        TrustedHostMiddleware, allowed_hosts=["127.0.0.1", "localhost", "testserver"]
    )
    by_id = {e["id"]: e for e in queue}
    labels = load(path)
    lock = Lock()

    @app.get("/", response_class=HTMLResponse)
    def page():
        return (ROOT / "web/label.html").read_text(encoding="utf-8")

    @app.get("/queue")
    def show():
        answers = ("label", "reason", "note")
        return [
            {
                **{k: v for k, v in e.items() if k != "group"},
                "answer": {k: labels[e["id"]][k] for k in answers}
                if e["id"] in labels
                else None,
            }
            for e in queue
        ]

    @app.post("/label")
    def store(item: Label):
        event = by_id.get(item.id)
        if not event:
            raise HTTPException(404, "Unknown cluster")
        if item.label == "not real" and not item.reason:
            raise HTTPException(422, "Choose a reason")
        with lock:
            labels[item.id] = {
                "label": item.label,
                "reason": item.reason if item.label == "not real" else "",
                "note": item.note.strip(),
                "group": event["group"],
                "ticker": event["ticker"],
                "issuer_cik": event["issuer_cik"],
                "filing_date": event["filing_date"],
                "rows": [[r["accession"], r["row"]] for r in event["rows"]],
                "labeled_at": datetime.now(UTC).isoformat(timespec="seconds"),
            }
            save(path, labels)
        return {"saved": True}

    return app


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--archives", type=Path, default=ROOT / "data")
    parser.add_argument(
        "--labels", type=Path, default=ROOT / f"labels/{RULE_VERSION}.json"
    )
    parser.add_argument("--port", type=int, default=8792)
    parser.add_argument("--score", action="store_true", help="Print results and exit")
    parser.add_argument("--first", type=int, help="Show only the first N clusters")
    parser.add_argument(
        "--compare",
        action="store_true",
        help=f"Compare the first {BLIND} labels with the AI suggestions and exit",
    )
    args = parser.parse_args()
    if args.score:
        print(json.dumps(score(load(args.labels)), indent=2))
        return
    import uvicorn

    report = json.loads((ROOT / "study-2025.json").read_text(encoding="utf-8"))
    validate(report)
    wanted = {(r["accession"], r["row"]) for e in report["baseline"] for r in e["rows"]}
    print("Reading the SEC archives…", flush=True)
    paths = [args.archives / s["archive"] for s in report["sources"]]
    queue = build_queue(report, details(paths, wanted))
    if args.compare:
        suggested = load(ROOT / f"labels/ai-{RULE_VERSION}.json")
        ids = [e["id"] for e in queue[:BLIND]]
        print(json.dumps(compare(load(args.labels), suggested, ids), indent=2))
        return
    queue = queue[: args.first]
    sizes = Counter(e["group"] for e in queue)
    print(f"{sizes['random']} random clusters, then {sizes['suspect']} suspects")
    print(f"Open http://127.0.0.1:{args.port}", flush=True)
    uvicorn.run(
        create_app(queue, args.labels),
        host="127.0.0.1",
        port=args.port,
        log_level="warning",
    )


if __name__ == "__main__":
    main()
