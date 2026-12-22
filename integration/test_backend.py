"""PostgreSQL integration tests, isolated in disposable, randomly named schemas."""

import os
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Barrier
from unittest import TestCase
from unittest.mock import patch
from uuid import uuid4

import httpx
import psycopg
from fastapi.testclient import TestClient
from psycopg import sql
from psycopg.conninfo import make_conninfo

from ledger.api import app
from ledger.demo import ROOT
from ledger.discovery import atom_entries, daily_entries, discover, poll
from ledger.edgar import EASTERN
from ledger.monitor import cycle, next_poll, previous_weekday, verify_day, watch
from ledger.release import package
from ledger.store import (
    connect,
    enqueue,
    import_study,
    migrate,
    process_one,
    verify_database,
)
from ledger.window import backfill, coverage, filing_days
from ledger.worker import drain

SAMPLES = sorted((ROOT / "examples").glob("*.txt"))
FIRST = SAMPLES[0].stem
ATOM = f"""<feed xmlns="http://www.w3.org/2005/Atom">
<entry><category term="4"/><link href="https://www.sec.gov/Archives/edgar/data/316709/000106299323006879/{FIRST}-index.htm"/></entry>
<entry><category term="4"/><link href="/Archives/edgar/data/316709/{FIRST}-index.html"/></entry>
<entry><category term="40-F"/></entry></feed>""".encode()
DAILY = f"""CIK|Company Name|Form Type|Date Filed|File Name
1234|Reporting owner|4|20230314|edgar/data/1234/{FIRST}.txt
316709|Schwab|4|20230314|edgar/data/316709/{FIRST}.txt
316709|Schwab|4/A|2023-03-14|edgar/data/316709/0001062993-23-009999.txt
316709|Schwab|10-K|2023-03-14|other.txt""".encode()


class BackendTests(TestCase):
    def setUp(self):
        url = os.environ["TEST_DATABASE_URL"]
        self.schema = "test_" + uuid4().hex
        self.admin = psycopg.connect(url, autocommit=True)
        self.addCleanup(self.admin.close)
        identifier = sql.Identifier(self.schema)
        self.admin.execute(sql.SQL("CREATE SCHEMA {}").format(identifier))
        self.addCleanup(
            self.admin.execute, sql.SQL("DROP SCHEMA {} CASCADE").format(identifier)
        )
        self.enterContext(
            patch.dict(
                os.environ,
                {
                    "DATABASE_URL": make_conninfo(
                        url, options="-c search_path=" + self.schema
                    ),
                    "SEC_USER_AGENT": "Test only test@example.invalid",
                },
            )
        )
        self.db = self.enterContext(connect())
        migrate(self.db)

    def seed(self):
        for path in reversed(SAMPLES):
            enqueue(self.db, "examples", path.stem, path.read_bytes())

    def test_crash_releases_claim_and_rolls_back_every_write(self):
        self.seed()
        with (
            patch("ledger.store.publish", side_effect=RuntimeError("interrupt")),
            self.assertRaises(RuntimeError),
        ):
            process_one(self.db)
        self.assertFalse(self.db.execute("SELECT 1 FROM filings").fetchall())
        self.assertEqual(drain(self.db), {"processed": 6, "failed": 0})
        self.seed()
        self.assertEqual(drain(self.db)["processed"], 0)
        with self.assertRaisesRegex(ValueError, "Conflicting bytes"):
            enqueue(self.db, "examples", FIRST, b"changed")

    def test_two_concurrent_consumers(self):
        self.seed()
        barrier = Barrier(2)

        def consume():
            with connect() as db:
                barrier.wait(timeout=10)
                return drain(db)["processed"]

        with ThreadPoolExecutor(max_workers=2) as pool:
            futures = [pool.submit(consume) for _ in range(2)]
            self.assertEqual(sum(f.result(timeout=20) for f in futures), 6)
        self.assertEqual(len(self.db.execute("SELECT id FROM revisions").fetchall()), 6)
        (episode,) = self.db.execute("SELECT payload FROM episodes").fetchall()
        self.assertEqual(episode["payload"]["reported_value"], "3829912.0000")

    def test_malformed_and_mislabelled_sources_are_held_out(self):
        enqueue(self.db, "edgar", FIRST, b"malformed")
        enqueue(self.db, "edgar", SAMPLES[1].stem, SAMPLES[0].read_bytes())
        self.assertEqual(drain(self.db), {"failed": 2, "processed": 0})
        self.assertIsNone(process_one(self.db))
        self.assertFalse(self.db.execute("SELECT 1 FROM revisions").fetchall())

    def test_api_separation_and_amendment_history(self):
        self.assertTrue(import_study(self.db))
        self.assertFalse(import_study(self.db))
        self.seed()
        drain(self.db)
        with TestClient(app) as client:
            self.assertEqual(client.get("/health").status_code, 200)
            self.assertIn("Insider purchase clusters", client.get("/").text)
            self.assertEqual(client.get("/api/clusters").json()["total"], 365)
            self.assertEqual(client.get("/api/clusters?ticker=unh").json()["total"], 1)
            self.assertEqual(
                client.get("/api/clusters?since=2026-01-01").json()["total"], 0
            )
            self.assertEqual(
                len(client.get("/api/clusters?offset=360").json()["items"]), 5
            )
            self.assertEqual(client.get("/api/clusters?limit=101").status_code, 422)
            self.assertEqual(client.post("/api/clusters").status_code, 405)
            self.assertEqual(client.get("/api/clusters/9999999").status_code, 404)
            self.assertEqual(
                client.get("/api/clusters?source=edgar").json()["total"], 0
            )
            self.assertIsNone(
                client.get("/api/stats").json()["last_successful_discovery"]
            )
            (summary,) = client.get("/api/clusters?source=examples").json()["items"]
            url = f"/api/clusters/{summary['id']}"
            original = client.get(url).json()
            self.assertEqual(
                original["payload"]["accepted_at"], "2023-03-14T19:07:47-04:00"
            )
            self.assertIn(FIRST, original["payload"]["rows"][0]["sec_url"])
            excluded = client.get("/api/filings/examples/" + SAMPLES[-1].stem).json()[
                "evidence"
            ]
            self.assertEqual(
                excluded["rows"][0]["decision"], "private purchase language"
            )
            self.assertIn(
                "private placement", excluded["rows"][0]["trade_notes"][0].lower()
            )
            # Synthetic partial amendment: never replace the original filing or count twice.
            accession = "0001062993-23-009999"
            raw = (
                SAMPLES[0]
                .read_text()
                .replace(FIRST, accession)
                .replace("<documentType>4<", "<documentType>4/A<")
                .replace("20230314190546", "20230315110000")
            )
            enqueue(self.db, "examples", accession, raw.encode())
            process_one(self.db)
            old = client.get(url).json()
            self.assertEqual(original["payload"], old["payload"])
            self.assertTrue(old["current_review_required"])
            self.assertNotEqual(old["current_revision"], old["revision"])
            history = client.get("/api/history/examples/0000316709").json()
            self.assertEqual(len(history), 4)
            self.assertEqual(history[0]["cause"], accession)
            self.assertEqual(
                client.get("/api/clusters?source=examples").json()["total"], 1
            )
        self.assertEqual(verify_database(self.db)["filing_revisions"], 7)
        self.db.execute("UPDATE inbox SET raw='changed' WHERE accession=%s", (FIRST,))
        with self.assertRaisesRegex(ValueError, "Source mismatch"):
            verify_database(self.db)

    def test_feed_reconciliation_and_backoff(self):
        self.assertEqual(len(list(atom_entries(ATOM))), 2)
        self.assertEqual(len(list(daily_entries(DAILY))), 3)
        with self.assertRaises(ValueError):
            list(daily_entries(DAILY, date(2023, 3, 15)))
        with (
            patch.dict(os.environ, {"SEC_USER_AGENT": ""}),
            self.assertRaises(ValueError),
        ):
            poll(self.db, None, 1)
        calls = []

        def respond(request):
            calls.append(request.url.path)
            self.assertEqual(request.url.host, "www.sec.gov")
            if request.url.path.endswith("browse-edgar"):
                return httpx.Response(200, content=ATOM)
            if request.url.path.endswith(".idx"):
                return httpx.Response(200, content=DAILY)
            if len(calls) == 2:
                return httpx.Response(429)
            return httpx.Response(200, content=SAMPLES[0].read_bytes())

        client_type = httpx.Client

        def mock_client(**kwargs):
            return client_type(transport=httpx.MockTransport(respond), **kwargs)

        with (
            patch("ledger.discovery.httpx.Client", mock_client),
            patch("ledger.discovery.time.sleep"),
        ):
            with self.assertRaises(httpx.HTTPStatusError):
                poll(self.db, None, 1)
            job = self.db.execute(
                "SELECT attempts,state,available_at>now() AS delayed FROM inbox"
            ).fetchone()
            self.assertEqual(job, {"attempts": 1, "state": "pending", "delayed": True})
            self.assertEqual(
                poll(self.db, None, 1), {"seen": 1, "added": 0, "downloaded": 0}
            )
            self.db.execute("UPDATE inbox SET available_at=now()")
            self.assertEqual(
                poll(self.db, date(2023, 3, 14), 1),
                {"seen": 2, "added": 1, "downloaded": 1},
            )
            self.assertEqual(drain(self.db), {"processed": 1, "failed": 0})
            self.assertEqual(calls[-1], f"/Archives/edgar/data/316709/{FIRST}.txt")

    def test_monitor_isolates_sources_and_accounts_for_missing_filings(self):
        self.seed()
        drain(self.db)
        day = date(2023, 3, 14)
        with TestClient(app) as client:
            self.assertEqual(client.get("/api/monitor").json()["items"], [])
            self.assertEqual(client.get("/api/monitor?day=1999-12-31").status_code, 404)
            enqueue(self.db, "edgar", FIRST, SAMPLES[0].read_bytes())
            drain(self.db)
            self.assertEqual(
                client.get("/api/monitor").json()["coverage"]["indexed"], 0
            )
            for added in (1, 0):
                result = discover(self.db, daily_entries(DAILY, day), day.isoformat())
                self.assertEqual(result, {"seen": 2, "added": added})
            response = client.get("/api/monitor?day=2023-03-14")
            self.assertNotIn(os.environ["SEC_USER_AGENT"], response.text)
            self.assertEqual(
                response.json()["coverage"], {"indexed": 2, "matched": 1, "failed": 0}
            )
            (item,) = response.json()["items"]
            self.assertEqual(item["purchases"], 1)
            self.assertEqual(item["accession"], FIRST)
            self.assertNotIn("raw", item)

    def test_verify_day_compares_accessions_not_only_counts(self):
        day = date(2023, 3, 14)
        for sample in SAMPLES[:2]:
            enqueue(self.db, "edgar", sample.stem, sample.read_bytes())
        drain(self.db)
        with self.assertRaisesRegex(ValueError, "1 missing, 1 extra"):
            verify_day(self.db, day, DAILY)
        corrected = DAILY.replace(
            b"0001062993-23-009999", SAMPLES[1].stem.encode()
        ).replace(b"|4/A|", b"|4|")
        self.assertEqual(verify_day(self.db, day, corrected)["matched"], 2)

    def test_backfill_resumes_and_release_requires_every_weekday(self):
        through = date(2023, 3, 17)
        days = filing_days(through)
        self.assertEqual(len(days), 10)
        self.assertEqual(days[0], date(2023, 3, 6))
        import_study(self.db)
        output = Path(self.enterContext(TemporaryDirectory())) / "preview.html"
        output.write_text("keep previous release", encoding="utf-8")
        self.assertFalse(package(self.db, through, output)["built"])
        self.assertEqual(output.read_text(encoding="utf-8"), "keep previous release")
        # One filing per day, with one missing index on the first pass.
        missing = {days[3]}
        requests = []
        bodies = {}

        def respond(request):
            path = request.url.path
            requests.append(path)
            if path.endswith(".idx"):
                day = date.fromisoformat(path.split(".")[-2])
                if day in missing:
                    return httpx.Response(404)
                accession = f"0001062993-23-{day.day:06}"
                raw = (
                    SAMPLES[0]
                    .read_text()
                    .replace(FIRST, accession)
                    .replace("20230314", day.strftime("%Y%m%d"))
                    .replace("2023-03-14", day.isoformat())
                )
                bodies[accession] = raw.encode()
                return httpx.Response(
                    200,
                    text=(
                        "CIK|Company Name|Form Type|Date Filed|File Name\n"
                        f"316709|Issuer|4|{day}|edgar/data/316709/{accession}.txt"
                    ),
                )
            return httpx.Response(200, content=bodies[Path(path).stem])

        client_type = httpx.Client

        def mock_client(**kwargs):
            return client_type(transport=httpx.MockTransport(respond), **kwargs)

        with (
            patch("ledger.discovery.httpx.Client", mock_client),
            patch("ledger.discovery.time.sleep"),
        ):
            self.assertEqual(backfill(self.db, through)["days_matched"], 9)
            missing.clear()
            requests.clear()
            self.assertTrue(backfill(self.db, through)["complete"])
            self.assertEqual(len(requests), 2)
            requests.clear()
            self.assertTrue(backfill(self.db, through)["complete"])
            self.assertFalse(requests)
        self.assertTrue(package(self.db, through, output)["built"])
        self.assertIn("14-day filing coverage", output.read_text(encoding="utf8"))
        with TestClient(app) as client:
            self.assertEqual(
                client.get(f"/api/coverage?through={through}").json()["matched"], 10
            )
        self.db.execute("DELETE FROM daily_members WHERE filing_day=%s", (through,))
        changed = coverage(self.db, through)
        self.assertEqual(changed["days"][-1]["extra"], 1)
        self.assertFalse(changed["complete"])

    def test_scheduler_avoids_weekend_polls_and_repeated_indexes(self):
        monday = datetime(2026, 12, 21, 6, tzinfo=EASTERN)
        self.assertEqual(
            next_poll(datetime(2026, 12, 18, 22, 10, tzinfo=EASTERN)), monday
        )
        self.assertEqual(previous_weekday(monday.date()), date(2026, 12, 18))
        with patch("ledger.monitor.poll") as run:
            sunday = datetime(2026, 12, 20, 12, tzinfo=EASTERN)
            cycle(self.db, sunday, 10)
            run.assert_called_once_with(self.db, date(2026, 12, 18), 10)
            run.reset_mock()
            discover(self.db, daily_entries(DAILY), "2026-12-18")
            cycle(self.db, sunday, 10)
            run.assert_not_called()
            cycle(self.db, monday, 10)
            run.assert_called_once_with(self.db, None, 10)

    def test_watch_stops_on_sec_throttling_and_processes_saved_documents(self):
        self.seed()
        error = httpx.HTTPStatusError(
            "rate limited",
            request=httpx.Request("GET", "https://www.sec.gov"),
            response=httpx.Response(429),
        )
        with patch("ledger.monitor.poll", side_effect=error) as run:
            self.assertEqual(watch(self.db, 10), 1)
            run.assert_called_once()
        self.assertIsNone(process_one(self.db))
        state = self.db.execute(
            "SELECT status,next_check FROM monitor_state"
        ).fetchone()
        self.assertEqual(state, {"status": "Paused: HTTP 429", "next_check": None})
