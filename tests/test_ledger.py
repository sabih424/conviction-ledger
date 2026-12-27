import json
import os
import time
import unittest
from dataclasses import replace
from datetime import date, timedelta
from decimal import Decimal
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from defusedxml.common import DTDForbidden

from ledger.demo import ROOT, build, render, replay
from ledger.edgar import flag, parse, trade_date
from ledger.signals import (
    ELIGIBLE,
    PREVIOUS_VERSION,
    RULES,
    Buy,
    Rule,
    classify,
    detect,
    number,
)

EXAMPLES = sorted((ROOT / "examples").glob("*.txt"))
SCHW = parse(EXAMPLES[0].read_text(encoding="utf-8"))
FIRST = SCHW.rows[0]


class FilingTests(unittest.TestCase):
    def test_xml_calendar_date_preserves_local_day(self):
        # 0001477932-26-007649 reports a date with an XML Schema timezone.
        for suffix in ("", "-05:00", "+14:00", "Z"):
            self.assertEqual(trade_date("2026-12-18" + suffix), date(2026, 12, 18))
        self.assertIsNone(trade_date(""))
        for bad in ("2026-02-29", "2026-12-18+14:01", "2026-12-18T00:00:00"):
            with self.assertRaises(ValueError):
                trade_date(bad)

    def test_six_original_submissions(self):
        cases = replay(reversed(EXAMPLES))
        self.assertEqual(len(cases["TOI"]), 3)
        self.assertEqual([r["trigger"] for r in cases["SCHW"]], [False, False, True])
        self.assertEqual(cases["SCHW"][-1]["at"], "07:07:47 PM ET")
        self.assertIn("weighted average", cases["SCHW"][-1]["note"])
        self.assertEqual(sum(Decimal(r["value"]) for r in cases["SCHW"]), 3829912)
        self.assertEqual(
            sum(Decimal(r["value"]) for r in cases["TOI"]), Decimal("127356.1586")
        )
        for r in cases["TOI"]:
            self.assertEqual(r["reason"], "private purchase language")
            self.assertFalse(r["trigger"])

    def test_holdings_and_warrants_are_not_transactions(self):
        self.assertEqual(len(SCHW.rows), 1)
        toi = parse(EXAMPLES[-1].read_text(encoding="utf-8"))
        self.assertEqual(len(toi.rows), 1)
        self.assertEqual(toi.rows[0].price, Decimal("1.0417"))
        self.assertEqual(toi.rows[0].ownership, "D")

    def test_plan_is_document_level_and_nullable(self):
        self.assertIsNone(SCHW.plan)
        for value in ["true", "1", "TRUE"]:
            self.assertNotEqual(
                classify(replace(SCHW, plan=flag(value)), FIRST), ELIGIBLE
            )
        for value in ["false", "0"]:
            self.assertIs(flag(value), False)

    def test_document_exclusions(self):
        for edits in [
            {"form": "4/A"},
            {"owners": SCHW.owners * 2},
            {"owners": (replace(SCHW.owners[0], eligible=False),)},
        ]:
            self.assertNotEqual(classify(replace(SCHW, **edits), FIRST), ELIGIBLE)

    def test_trade_notes_are_not_holdings_notes(self):
        raw = EXAMPLES[0].read_text(encoding="utf-8")
        note = "Shares acquired through the reinvestment of dividends."
        raw = raw.replace(
            "</ownershipDocument>",
            f'<footnotes><footnote id="F1">{note}</footnote></footnotes></ownershipDocument>',
        )
        for field, included in [
            ("transactionCoding", False),
            ("transactionShares", False),
            ("sharesOwnedFollowingTransaction", True),
        ]:
            tagged = raw.replace(f"</{field}>", f'<footnoteId id="F1"/></{field}>', 1)
            f = parse(tagged)
            self.assertIn(note, f.rows[0].notes)
            self.assertEqual(classify(f, f.rows[0]) == ELIGIBLE, included)

    def test_row_exclusions(self):
        for code in "AMFGS":
            self.assertNotEqual(classify(SCHW, replace(FIRST, code=code)), ELIGIBLE)
        for edits in [
            {"price": None},
            {"price": Decimal(0)},
            {"ownership": "I"},
            {"side": "D"},
            {"traded": None},
            {"security": "Common Stock Warrants"},
            {"notes": ("Purchased in a directed share program.",)},
        ]:
            self.assertNotEqual(classify(SCHW, replace(FIRST, **edits)), ELIGIBLE)
        for text in ["NaN", "", "Infinity", "unknown", "1E999999", "1E-999999"]:
            self.assertIsNone(number(text))

    def test_version_3_reads_trade_notes_for_deals_and_ignores_currency_notes(self):
        def decide(note, attached=True, **edits):
            row = replace(FIRST, notes=(note,), trade_notes=(note,) if attached else ())
            return classify(replace(SCHW, **edits), row)

        # Wording from 2025 filings.
        for note, reason in {
            "Represents a private purchase of common stock": "private deal note",
            "Purchased pursuant to a Securities Purchase Agreement": "private deal note",
            "purchased these shares in a PIPE offering": "private deal note",
            "in a registered direct offering of common stock": "offering or conversion note",
            "at a conversion price of $26.00 per share": "offering or conversion note",
            "Shares purchased through the Director Stock Purchase Plan.": "plan or director pay note",
            "acquired from the issuer with proceeds of a quarterly retainer": "plan or director pay note",
        }.items():
            self.assertEqual(decide(note), reason)
            self.assertEqual(decide(note, attached=False), ELIGIBLE)
        for note in (
            "Converted into US Dollars at the conversion rate of the trade date",
            "Weighted average price; purchased in multiple transactions",
            "Acquired in the open market under the Insider Trading Policy",
        ):
            self.assertEqual(decide(note), ELIGIBLE)
        self.assertEqual(decide("", ticker="NONE"), "no listed ticker")
        row = replace(FIRST, trade_notes=("a private sale",))
        self.assertEqual(classify(SCHW, row, PREVIOUS_VERSION), ELIGIBLE)

    def test_long_whitespace_is_parsed_in_linear_time(self):
        raw = EXAMPLES[0].read_text(encoding="utf-8")
        gap = " " * 3_000_000
        started = time.monotonic()
        padded = raw.replace("<ownershipDocument>", "<ownershipDocument>" + gap, 1)
        self.assertEqual(parse(padded), SCHW)
        with self.assertRaisesRegex(ValueError, "No XML"):
            parse(raw.replace("<XML>", "<XML>" + gap, 1).replace("</XML>", ""))
        self.assertLess(time.monotonic() - started, 5)

    def test_rejects_notes_that_multiply_and_impossible_filing_dates(self):
        raw = EXAMPLES[0].read_text(encoding="utf-8")
        note = f'<footnotes><footnote id="F1">{"x" * 5_000_000}</footnote></footnotes>'
        cited = raw.replace("</ownershipDocument>", note + "</ownershipDocument>")
        cited = cited.replace(
            "</transactionShares>", '<footnoteId id="F1"/></transactionShares>', 1
        )
        with self.assertRaisesRegex(ValueError, "Notes too large"):
            parse(cited)
        with self.assertRaisesRegex(ValueError, "out of range"):
            parse(
                raw.replace("FILED AS OF DATE:\t\t2023", "FILED AS OF DATE:\t\t9999", 1)
            )

    def test_rejects_dtd_and_missing_metadata(self):
        raw = EXAMPLES[0].read_text(encoding="utf-8")
        with self.assertRaises(DTDForbidden):
            parse(
                raw.replace(
                    "<ownershipDocument>",
                    "<!DOCTYPE ownershipDocument><ownershipDocument>",
                )
            )
        with self.assertRaises(ValueError):
            parse(raw.replace("ACCEPTANCE-DATETIME", "UNKNOWN"))


DAY = date(2025, 1, 1)


def obs(i, *, traded=0, known=15, amount=30000, owner=None, issuer="x", price=None):
    return DAY + timedelta(days=known), Buy(
        issuer,
        owner or str(i),
        str(i),
        "I:1",
        DAY + timedelta(days=traded),
        Decimal(amount),
        Decimal(price or i),
    )


class SignalTests(unittest.TestCase):
    def test_inclusive_end_and_floor(self):
        first = [obs(1), obs(2)]
        self.assertEqual(
            len(list(detect(first + [obs(3, traded=13, amount=40000)]))), 1
        )
        self.assertFalse(list(detect(first + [obs(3, traded=14, amount=40000)])))
        self.assertFalse(list(detect(first + [obs(3, amount="39999.99")])))

    def test_distinct_buyers_and_issuers(self):
        for extra in [
            obs(3, owner="2", amount=50000),
            obs(3, issuer="y", amount=50000),
        ]:
            self.assertFalse(list(detect([obs(1), obs(2), extra])))

    def test_duplicate_observations_and_distinct_source_rows(self):
        observations = [obs(1), obs(2), obs(3)]
        self.assertFalse(list(detect(observations * 2)))
        when, first = observations[0]
        observations.append((when, replace(first, key="I:2")))
        result = list(detect(observations))
        self.assertEqual(result, list(detect(reversed(observations * 3))))
        self.assertEqual(result[0].total, 120000)
        with self.assertRaises(ValueError):
            list(detect(observations + [obs(1, amount=1)]))

    def test_late_disclosure_and_frozen_membership(self):
        data = [
            obs(1, known=1),
            obs(2, traded=13),
            obs(3, traded=7, known=22, amount=50000),
        ]
        (signal,) = detect(data)
        self.assertEqual(signal.known_at, DAY + timedelta(days=22))
        self.assertEqual(list(detect(data + [obs(4, traded=9, known=23)])), [signal])
        later = [obs(i, traded=40, known=42, amount=50000) for i in range(4, 7)]
        self.assertEqual(len(list(detect(data + later))), 2)

    def test_buyers_at_one_shared_price_count_for_nothing(self):
        deal = [obs(i, price=9, amount=50000) for i in (1, 2, 3)]
        self.assertFalse(list(detect(deal)))
        self.assertEqual(len(list(detect(deal, RULES[PREVIOUS_VERSION]))), 1)
        market = [obs(i, traded=1, amount=50000) for i in (4, 5, 6)]
        (signal,) = detect(deal + market)
        self.assertEqual({b.owner for b in signal.members}, {"4", "5", "6"})
        # Two buyers can share a price by chance, and tiny prices are too coarse.
        self.assertEqual(len(list(detect([*deal[:2], market[0]]))), 1)
        coarse = [obs(i, price="0.07", amount=50000) for i in (1, 2, 3)]
        self.assertEqual(len(list(detect(coarse))), 1)

    def test_later_shared_price_does_not_undo_a_signal(self):
        first = [obs(1, price=9), obs(2, price=9), obs(3, price=8, amount=50000)]
        (signal,) = detect(first)
        late = [obs(i, price=9, known=20) for i in (4, 5)]
        self.assertEqual(list(detect(first + late)), [signal])

    def test_invalid_rule(self):
        with self.assertRaises(ValueError):
            Rule(days=0)


class ArchiveTests(unittest.TestCase):
    def test_preview_name_is_escaped_and_does_not_modify_study(self):
        with patch.dict(os.environ, {"LEDGER_DISPLAY_NAME": "Third <Filer> & Co"}):
            html = render({"source": "Conviction Ledger"})
        self.assertEqual(html.count("Third &lt;Filer&gt; &amp; Co"), 2)
        self.assertNotIn("__BRAND__", html)
        self.assertIn('"source":"Conviction Ledger"', html)

    def test_all_published_episodes_reconcile(self):
        data = json.loads((ROOT / "study-2025.json").read_text(encoding="utf-8"))
        episodes = data["baseline"]
        self.assertEqual(len(episodes), sum(data["baseline_by_filing_month"].values()))
        self.assertEqual(data["episodes_before_program_screen"], 371)
        self.assertEqual(data["episodes_under_version_2"], 365)
        self.assertEqual(len(episodes), 307)
        self.assertEqual(len({s["issuer_cik"] for s in episodes}), 230)
        used = set()
        for episode in episodes:
            rows = episode["rows"]
            buyers = {r["owner_cik"] for r in rows}
            self.assertGreaterEqual(len(buyers), 3)
            self.assertEqual(len(buyers), episode["buyers"])
            dates = [date.fromisoformat(r["traded"]) for r in rows]
            self.assertLess((max(dates) - min(dates)).days, 14)
            self.assertEqual(max(r["filed"] for r in rows), episode["filing_date"])
            value = sum(Decimal(r["value"]) for r in rows)
            self.assertEqual(value, Decimal(episode["reported_value"]))
            self.assertGreaterEqual(value, 100000)
            for row in rows:
                key = row["accession"], row["row"]
                self.assertNotIn(key, used)
                used.add(key)
                self.assertLessEqual(row["traded"], row["filed"])

    def test_portable_build(self):
        with TemporaryDirectory() as temp:
            output = Path(temp) / "demo.html"
            build(output)
            html = output.read_text(encoding="utf-8")
            self.assertNotIn("__STUDY__", html)
            payload = html.split('id="data">')[1].split("</script>")[0]
            self.assertEqual(set(json.loads(payload)["cases"]), {"SCHW", "TOI"})
