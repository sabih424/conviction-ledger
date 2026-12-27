"""PostgreSQL integration tests, isolated in disposable, randomly named schemas."""

import os
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager, redirect_stdout
from datetime import date, datetime
from io import StringIO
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

from ledger import worker
from ledger.api import app
from ledger.demo import ROOT
from ledger.discovery import FETCH_LOCK, atom_entries, daily_entries, discover, poll
from ledger.edgar import EASTERN
from ledger.holidays import previous_filing_day
from ledger.monitor import (
    cycle,
    next_poll,
    set_state,
    snapshot,
    verify_day,
    watch,
)
from ledger.release import package
from ledger.signals import RULE_VERSION, classify
from ledger.store import (
    connect,
    enqueue,
    evidence,
    import_study,
    migrate,
    process_one,
    publish,
    reclassify,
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
            self.assertEqual(client.get("/api/clusters").json()["total"], 307)
            self.assertEqual(client.get("/api/clusters?ticker=unh").json()["total"], 1)
            self.assertEqual(
                client.get("/api/clusters?since=2026-01-01").json()["total"], 0
            )
            self.assertEqual(
                len(client.get("/api/clusters?offset=302").json()["items"]), 5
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

    def test_monitor_shows_live_clusters_only_from_disclosures_so_far(self):
        import_study(self.db)
        for sample in SAMPLES[:3]:
            enqueue(self.db, "edgar", sample.stem, sample.read_bytes())
        later = "0001062993-23-009999"
        amended = (
            SAMPLES[0]
            .read_text()
            .replace(FIRST, later)
            .replace("<documentType>4<", "<documentType>4/A<")
            .replace("20230314190546", "20230315110000")
            .replace("FILED AS OF DATE:\t\t20230314", "FILED AS OF DATE:\t\t20230315")
        )
        with TestClient(app) as client:

            def view(day):
                return client.get(f"/api/monitor?day={day}").json()

            drain(self.db)
            (cluster,) = view("2023-03-14")["clusters"]
            self.assertEqual((cluster["ticker"], cluster["buyers"]), ("SCHW", 3))
            self.assertEqual(cluster["filing_date"], "2023-03-14")
            self.assertFalse(cluster["review_required"])
            self.assertEqual(
                client.get(f"/api/clusters/{cluster['id']}").json()["source"], "edgar"
            )
            enqueue(self.db, "edgar", later, amended.encode())
            drain(self.db)
            self.assertTrue(view("2023-03-14")["clusters"][0]["review_required"])
            # A day before the third disclosure must not show the cluster.
            early = date(2023, 3, 13)
            discover(
                self.db,
                daily_entries(
                    DAILY.replace(b"20230314", b"20230313").replace(
                        b"2023-03-14", b"2023-03-13"
                    ),
                    early,
                ),
                early.isoformat(),
            )
            self.assertEqual(view(early)["clusters"], [])
        # The study and the guided examples never appear as live clusters.
        self.db.execute(
            "DELETE FROM episodes e USING revisions r WHERE r.id=e.revision AND r.source='edgar'"
        )
        self.assertEqual(snapshot(self.db)["clusters"], [])

    def test_holidays_do_not_block_coverage(self):
        through = date(2026, 12, 4)
        thanksgiving = date(2026, 11, 26)

        def index(day, accession):
            discover(self.db, [("316709", accession)], day.isoformat())
            raw = (
                SAMPLES[0]
                .read_text()
                .replace(FIRST, accession)
                .replace("20230314", day.strftime("%Y%m%d"))
                .replace("2023-03-14", day.isoformat())
            )
            enqueue(self.db, "edgar", accession, raw.encode())

        for i, day in enumerate(filing_days(through), 1):
            if day != thanksgiving:
                index(day, f"0001062993-26-{i:06}")
        drain(self.db)
        window = coverage(self.db, through)
        self.assertTrue(window["complete"])
        self.assertEqual((window["days_matched"], window["days_expected"]), (9, 9))
        self.assertEqual(
            [d["day"] for d in window["days"] if d["closed"]], ["2026-11-26"]
        )
        # The SEC having filings that day would prove the calendar wrong.
        self.db.execute(
            "INSERT INTO daily_members VALUES (%s,'0001062993-26-009999')",
            (thanksgiving,),
        )
        window = coverage(self.db, through)
        self.assertFalse(window["complete"])
        self.assertEqual(window["days_expected"], 10)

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
        self.assertEqual(previous_filing_day(monday.date()), date(2026, 12, 18))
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
            run.reset_mock()
            christmas = datetime(2026, 12, 25, 12, tzinfo=EASTERN)
            cycle(self.db, christmas, 10)
            run.assert_called_once_with(self.db, date(2026, 12, 24), 10)
        self.assertEqual(
            next_poll(datetime(2026, 12, 24, 22, 10, tzinfo=EASTERN)),
            datetime(2026, 12, 28, 6, tzinfo=EASTERN),
        )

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

    def run_worker(self, *args):
        with patch("sys.argv", ["worker", *args]), redirect_stdout(StringIO()):
            return worker.main()

    def inbox(self):
        return self.db.execute(
            "SELECT state,attempts,raw IS NOT NULL AS saved FROM inbox"
        ).fetchone()

    def simulated_sec(self, status):
        """Serve the feed normally and answer document requests with a mutable status."""

        def respond(request):
            if request.url.path.endswith("browse-edgar"):
                return httpx.Response(200, content=ATOM)
            return httpx.Response(status["code"], content=SAMPLES[0].read_bytes())

        client_type = httpx.Client
        self.enterContext(
            patch(
                "ledger.discovery.httpx.Client",
                lambda **kw: client_type(transport=httpx.MockTransport(respond), **kw),
            )
        )
        self.enterContext(patch("ledger.discovery.time.sleep"))

    def test_sec_block_never_discards_a_filing(self):
        status = {"code": 403}
        self.simulated_sec(status)
        for attempt in range(1, 8):
            with self.assertRaises(httpx.HTTPStatusError):
                poll(self.db, None, 1)
            self.assertEqual(
                self.inbox(), {"state": "pending", "attempts": attempt, "saved": False}
            )
            self.db.execute("UPDATE inbox SET available_at=now()")
        status["code"] = 200
        self.assertEqual(poll(self.db, None, 1)["downloaded"], 1)
        self.assertEqual(drain(self.db), {"processed": 1, "failed": 0})

    def test_failed_download_can_be_retried_or_supplied_locally(self):
        status = {"code": 410}
        self.simulated_sec(status)
        failed = {"state": "failed", "attempts": 1, "saved": False}
        poll(self.db, None, 1)
        self.assertEqual(self.inbox(), failed)
        self.assertEqual(self.run_worker("reparse", FIRST), 0)
        self.assertEqual(self.inbox(), {**failed, "state": "pending", "attempts": 0})
        poll(self.db, None, 1)
        self.assertEqual(self.inbox(), failed)
        self.assertEqual(self.run_worker("ingest", str(SAMPLES[0])), 0)
        self.assertEqual(self.inbox()["state"], "processed")
        # Bytes that are already saved still cannot be replaced.
        with self.assertRaisesRegex(ValueError, "Conflicting bytes"):
            enqueue(self.db, "edgar", FIRST, b"changed")

    def test_oversized_filing_is_held_out_and_the_pass_continues(self):
        second = "0001062993-23-009999"
        pair = ATOM.replace(b"</feed>", ATOM.split(b"\n")[1] + b"</feed>").replace(
            FIRST.encode(), second.encode(), 1
        )

        def respond(request):
            if request.url.path.endswith("browse-edgar"):
                return httpx.Response(200, content=pair)
            size = 33 * 1024 * 1024 if second in request.url.path else 10
            return httpx.Response(200, content=b"x" * size)

        client_type = httpx.Client
        with (
            patch(
                "ledger.discovery.httpx.Client",
                lambda **kw: client_type(transport=httpx.MockTransport(respond), **kw),
            ),
            patch("ledger.discovery.time.sleep"),
        ):
            self.assertEqual(poll(self.db, None, 5)["downloaded"], 1)
        states = {
            r["accession"]: (r["state"], r["raw"] is None)
            for r in self.db.execute("SELECT accession,state,raw FROM inbox")
        }
        self.assertEqual(states[second], ("failed", True))
        self.assertEqual(states[FIRST], ("pending", False))

    def test_filing_the_database_refuses_does_not_block_the_queue(self):
        for sample in SAMPLES[:2]:
            enqueue(self.db, "edgar", sample.stem, sample.read_bytes())
        real = publish

        def refuse(db, source, issuer, cause, *args):
            if cause == FIRST:
                raise psycopg.errors.ProgramLimitExceeded("too large")
            return real(db, source, issuer, cause, *args)

        with patch("ledger.store.publish", refuse):
            self.assertEqual(drain(self.db), {"processed": 1, "failed": 1})
        self.assertEqual(
            [r["accession"] for r in self.db.execute("SELECT accession FROM filings")],
            [SAMPLES[1].stem],
        )

    def test_api_rejects_extreme_values(self):
        with TestClient(app) as client:
            for path in (
                "coverage?through=9999-12-31",
                "coverage?through=0001-01-01",
                "monitor?day=9999-12-31",
                "clusters?ticker=%00",
                "clusters?offset=99999999999999999999",
            ):
                self.assertEqual(client.get("/api/" + path).status_code, 422, path)

    def test_unexpected_parse_error_does_not_block_the_queue(self):
        for sample in SAMPLES[:2]:
            enqueue(self.db, "edgar", sample.stem, sample.read_bytes())
        real = evidence

        def broken(filing):
            if filing.accession == FIRST:
                raise TypeError("unforeseen")
            return real(filing)

        with patch("ledger.store.evidence", broken):
            self.assertEqual(drain(self.db), {"processed": 1, "failed": 1})
        self.assertEqual(self.run_worker("reparse", FIRST), 0)
        self.assertEqual(self.inbox_states(), ["processed", "processed"])

    def inbox_states(self):
        return [r["state"] for r in self.db.execute("SELECT state FROM inbox")]

    def test_watch_survives_a_concurrent_download(self):
        self.seed()
        noon = datetime(2026, 12, 21, 12, tzinfo=EASTERN)
        with connect() as other:
            other.execute("SELECT pg_advisory_lock(%s::bigint)", (FETCH_LOCK,))
            with (
                patch("ledger.monitor.datetime", wraps=datetime) as clock,
                patch(
                    "ledger.monitor.time.sleep",
                    side_effect=[None] * 4 + [KeyboardInterrupt],
                ),
                patch("ledger.monitor.set_state", wraps=set_state) as states,
                redirect_stdout(StringIO()),
            ):
                clock.now.return_value = noon
                self.assertEqual(watch(self.db, 5), 0)
        self.assertIn(
            "Waiting for another download", [c.args[1] for c in states.mock_calls]
        )
        self.assertIsNone(process_one(self.db))

    def test_watch_reconnects_after_losing_the_database(self):
        passes = []

        def cycle_once(db, now, limit):
            passes.append(db.info.backend_pid)
            if len(passes) == 1:
                self.admin.execute("SELECT pg_terminate_backend(%s)", (passes[0],))
                db.execute("SELECT 1")
            raise KeyboardInterrupt

        with (
            patch("ledger.monitor.cycle", cycle_once),
            patch("ledger.monitor.time.sleep"),
        ):
            self.assertEqual(self.run_worker("watch"), 0)
        self.assertEqual(len(set(passes)), 2)
        with (
            patch.dict(os.environ, {"DATABASE_URL": "postgresql://127.0.0.1:1/none"}),
            self.assertRaises(psycopg.OperationalError),
        ):
            self.run_worker("watch")

    @contextmanager
    def rule(self, version, decide=classify):
        with (
            patch("ledger.store.RULE_VERSION", version),
            patch("ledger.store.classify", decide),
        ):
            yield

    def live_clusters(self, version):
        return self.db.execute(
            """SELECT e.id,e.payload FROM episodes e JOIN current_revisions r ON r.id=e.revision
               WHERE r.source='examples' AND r.rule_version=%s""",
            (version,),
        ).fetchall()

    def test_reclassify_applies_a_new_rule_and_keeps_the_old_results(self):
        self.seed()
        drain(self.db)
        before = self.live_clusters(RULE_VERSION)
        self.assertEqual(len(before), 1)
        with self.rule("same"):
            self.assertEqual(self.live_clusters("same"), [])
            result = reclassify(self.db)
            self.assertEqual(
                (result["issuers"], result["filings_reclassified"]), (2, 6)
            )
            self.assertEqual(reclassify(self.db)["filings_reclassified"], 0)
            (after,) = self.live_clusters("same")
            self.assertEqual(after["payload"], before[0]["payload"])
        with self.rule("strict", lambda f, row: "excluded"):
            reclassify(self.db)
            self.assertEqual(self.live_clusters("strict"), [])
            decisions = self.db.execute(
                "SELECT DISTINCT evidence->'rows'->0->>'decision' AS d FROM filings"
            ).fetchall()
            self.assertEqual(decisions, [{"d": "excluded"}])
        self.assertEqual(self.live_clusters(RULE_VERSION), before)
        # Restoring a version reuses its revisions, and the full replay check still holds.
        import_study(self.db)
        reclassify(self.db)
        self.assertEqual(self.live_clusters(RULE_VERSION), before)
        self.assertEqual(verify_database(self.db)["filing_revisions"], 6)

    def test_new_filing_never_mixes_rule_versions(self):
        for sample in SAMPLES[:2]:
            enqueue(self.db, "examples", sample.stem, sample.read_bytes())
        with self.rule("old", lambda f, row: "excluded"):
            drain(self.db)
        enqueue(self.db, "examples", SAMPLES[2].stem, SAMPLES[2].read_bytes())
        drain(self.db)
        self.assertEqual(len(self.live_clusters(RULE_VERSION)), 1)
        self.assertEqual(reclassify(self.db)["filings_reclassified"], 0)

    def test_unreadable_history_holds_out_only_the_new_filing(self):
        self.seed()
        with self.rule("old"):
            drain(self.db)
        self.db.execute("UPDATE inbox SET raw='changed' WHERE accession=%s", (FIRST,))
        accession = "0001062993-23-009999"
        raw = SAMPLES[0].read_text().replace(FIRST, accession)
        enqueue(self.db, "examples", accession, raw.encode())
        self.assertEqual(drain(self.db), {"processed": 0, "failed": 1})
        with self.rule("old"):
            self.assertEqual(len(self.live_clusters("old")), 1)

    def test_interrupted_reclassify_resumes(self):
        self.seed()
        drain(self.db)
        real, calls = publish, []

        def interrupted(*args):
            calls.append(args)
            if len(calls) == 5:
                raise RuntimeError("interrupt")
            return real(*args)

        with self.rule("next"):
            with (
                patch("ledger.store.publish", interrupted),
                self.assertRaises(RuntimeError),
            ):
                reclassify(self.db)
            self.assertEqual(reclassify(self.db)["filings_reclassified"], 3)
            self.assertEqual(len(self.live_clusters("next")), 1)

    def test_init_upgrades_a_database_without_rule_versions(self):
        self.seed()
        drain(self.db)
        self.db.execute("ALTER TABLE filings DROP COLUMN rule_version")
        migrate(self.db)
        migrate(self.db)
        rows = self.db.execute("SELECT DISTINCT rule_version FROM filings").fetchall()
        self.assertEqual(rows, [{"rule_version": RULE_VERSION}])
