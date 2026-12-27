"""Label clusters by hand, then estimate each rule's precision from a random sample.

The 2025 set holds version 2 clusters. Version 3 was written from those labels, so only
the 2026 set, which it had never seen, can measure it.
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
from .signals import PREVIOUS_VERSION, RULE_VERSION
from .study import read_quarter, study
from .verify import require

SEED = 407
SAMPLE = 100
BLIND = 25
SETS = {
    "2025": {
        "archives": [f"2025q{q}_form345.zip" for q in (1, 2, 3, 4)],
        "labels": f"{PREVIOUS_VERSION}.json",
        "header": {"rule_version": PREVIOUS_VERSION, "seed": SEED, "sample": SAMPLE},
    },
    "2026": {
        "archives": [f"2026q{q}_form345.zip" for q in (1, 2, 3)],
        "labels": "holdout-2026.json",
        "header": {
            "rule_versions": [PREVIOUS_VERSION, RULE_VERSION],
            "seed": SEED,
            "sample": SAMPLE,
        },
    },
}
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
    require(found.keys() == wanted, "Archives do not contain every clustered row")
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


def with_details(report, found):
    events = {}
    for event in report["baseline"]:
        rows = [{**r, **found[r["accession"], r["row"]]} for r in event["rows"]]
        events[cluster_id(event)] = {**event, "id": cluster_id(event), "rows": rows}
    require(len(events) == len(report["baseline"]), "Cluster IDs are not unique")
    return events


def build_queue(report, found):
    """A fixed random sample first, then the suspects that it did not include."""
    events = with_details(report, found)
    random = Random(SEED)
    ids = sorted(events)
    sample = random.sample(ids, min(SAMPLE, len(ids)))
    chosen = set(sample)
    extra = [i for i in ids if i not in chosen and suspect(events[i])]
    random.shuffle(extra)
    return [{**events[i], "group": "random"} for i in sample] + [
        {**events[i], "group": "suspect"} for i in extra
    ]


def holdout_queue(old, new, found):
    """One random order over both rules' clusters, and the first 100 of each rule.

    A cluster that both rules publish is labeled once and counts for both.
    """
    before, after = with_details(old, found), with_details(new, found)
    ids = sorted(before | after)
    Random(SEED).shuffle(ids)
    sampled = {
        version: set([i for i in ids if i in events][:SAMPLE])
        for version, events in ((PREVIOUS_VERSION, before), (RULE_VERSION, after))
    }
    kept = {(r["accession"], r["row"]) for e in after.values() for r in e["rows"]}
    queue = []
    for i in ids:
        samples = [version for version, chosen in sampled.items() if i in chosen]
        if samples:
            event = after.get(i) or before[i]
            overlap = any((r["accession"], r["row"]) in kept for r in event["rows"])
            fate = "same" if i in after else "changed" if overlap else "dropped"
            queue.append({**event, "group": {"samples": samples, "version_3": fate}})
    return queue


def load(path, header):
    if not path.exists():
        return {}
    saved = json.loads(path.read_text(encoding="utf-8"))
    require(
        {k: saved.get(k) for k in header} == header,
        "Labels belong to a different rule version or sample",
    )
    return saved["labels"]


def save(path, header, labels):
    path.parent.mkdir(parents=True, exist_ok=True)
    stage = path.with_suffix(".tmp")
    body = {**header, "labels": labels}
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
    result = {"rule_version": PREVIOUS_VERSION, **groups, "precision": None}
    if groups["random"]["labeled"] < SAMPLE:
        result["note"] = f"Label all {SAMPLE} random clusters before quoting a figure"
        return result
    result["precision"] = precision(groups["random"])
    return result


def precision(counts):
    real, unsure = counts["real"], counts["unsure"]
    low, high = interval(real, SAMPLE)
    return {
        "confirmed_real": real / SAMPLE,
        "interval_95": [round(low, 3), round(high, 3)],
        "if_every_unsure_were_real": (real + unsure) / SAMPLE,
    }


def score_holdout(labels):
    """Both rules side by side, and what version 3 did to the real clusters."""
    result = {}
    for version in (PREVIOUS_VERSION, RULE_VERSION):
        items = [v for v in labels.values() if version in v["group"]["samples"]]
        counts = Counter(v["label"] for v in items)
        result[version] = {k: counts[k] for k in ("real", "not real", "unsure")}
        result[version]["precision"] = (
            precision(counts) if len(items) == SAMPLE else None
        )
    old = [v for v in labels.values() if PREVIOUS_VERSION in v["group"]["samples"]]
    for label in ("real", "not real", "unsure"):
        result[f"version_2_{label.replace(' ', '_')}_clusters_in_version_3"] = dict(
            Counter(v["group"]["version_3"] for v in old if v["label"] == label)
        )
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


def create_app(queue, path, header):
    app = FastAPI(title="Cluster labels", docs_url=None, redoc_url=None)
    # Local tool: refuse other host names, which blocks DNS rebinding.
    app.add_middleware(TrustedHostMiddleware, allowed_hosts=["127.0.0.1", "localhost"])
    by_id = {e["id"]: e for e in queue}
    labels = load(path, header)
    lock = Lock()

    @app.get("/", response_class=HTMLResponse)
    def page():
        # Another site must not frame this page and borrow clicks on it.
        return HTMLResponse(
            (ROOT / "web/label.html").read_text(encoding="utf-8"),
            headers={"Content-Security-Policy": "frame-ancestors 'none'"},
        )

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
            save(path, header, labels)
        return {"saved": True}

    return app


def read_queue(name, folder):
    """Rebuild the clusters to label from the SEC archives, never from saved results."""
    paths = [folder / archive for archive in SETS[name]["archives"]]
    reports = [study(paths, PREVIOUS_VERSION)]
    if name == "2026":
        reports.append(study(paths, RULE_VERSION))
    wanted = {
        (r["accession"], r["row"])
        for report in reports
        for e in report["baseline"]
        for r in e["rows"]
    }
    found = details(paths, wanted)
    if name == "2026":
        return holdout_queue(*reports, found)
    return build_queue(reports[0], found)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--set", choices=SETS, default="2026")
    parser.add_argument("--archives", type=Path, default=ROOT / "data")
    parser.add_argument(
        "--labels", type=Path, help="Default: the set's file in labels/"
    )
    parser.add_argument("--port", type=int, default=8792)
    parser.add_argument("--score", action="store_true", help="Print results and exit")
    parser.add_argument("--ai", action="store_true", help="Score the AI suggestions")
    parser.add_argument("--first", type=int, help="Show only the first N clusters")
    parser.add_argument(
        "--compare",
        action="store_true",
        help=f"Compare the first {BLIND} labels with the AI suggestions and exit",
    )
    args = parser.parse_args()
    chosen = SETS[args.set]
    header = chosen["header"]
    mine = args.labels or ROOT / "labels" / chosen["labels"]
    suggested = ROOT / "labels" / f"ai-{chosen['labels']}"
    if args.score:
        labels = load(suggested if args.ai else mine, header)
        scorer = score_holdout if args.set == "2026" else score
        print(json.dumps(scorer(labels), indent=2))
        return
    import uvicorn

    print("Reading the SEC archives…", flush=True)
    queue = read_queue(args.set, args.archives)
    if args.compare:
        ids = [e["id"] for e in queue[:BLIND]]
        result = compare(load(mine, header), load(suggested, header), ids)
        print(json.dumps(result, indent=2))
        return
    print(f"{len(queue[: args.first])} clusters to label")
    print(f"Open http://127.0.0.1:{args.port}", flush=True)
    uvicorn.run(
        create_app(queue[: args.first], mine, header),
        host="127.0.0.1",
        port=args.port,
        log_level="warning",
    )


if __name__ == "__main__":
    main()
