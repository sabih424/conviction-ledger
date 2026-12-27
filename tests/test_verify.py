import json
import unittest
from dataclasses import replace
from datetime import date, timedelta
from decimal import Decimal
from random import Random

from ledger.demo import ROOT
from ledger.signals import Buy, detect
from ledger.verify import reference, validate


class VerificationTests(unittest.TestCase):
    def test_reject_shared_price(self):
        report = json.loads((ROOT / "study-2025.json").read_text(encoding="utf8"))
        for row in report["baseline"][0]["rows"]:
            row.update(traded=report["baseline"][0]["filing_date"], price="5")
        with self.assertRaisesRegex(ValueError, "share one price"):
            validate(report)

    def test_reference_detects_same_episodes_after_late_filings(self):
        random = Random(723)
        observations = []
        start = date(2025, 1, 1)
        for i in range(250):
            trade = start + timedelta(days=random.randrange(120))
            reported = trade + timedelta(days=random.randrange(21))
            buy = Buy(
                str(i % 3),
                str(random.randrange(6)),
                str(i),
                "I:1",
                trade,
                Decimal(random.randrange(1, 90000)),
                Decimal(random.randrange(1, 4)),
            )
            observations.append((reported, buy))
        expected = reference(observations)
        self.assertTrue(expected)
        actual = sorted(
            (
                s.issuer,
                s.known_at.isoformat(),
                sorted((b.accession, b.key) for b in s.members),
            )
            for s in detect(reversed(observations))
        )
        self.assertEqual(actual, expected)

    def test_future_disclosures_cannot_change_the_past(self):
        trade = date(2025, 5, 1)
        buys = [
            Buy("1", str(i), str(i), "I:1", trade, Decimal(50000), Decimal(i + 1))
            for i in range(3)
        ]
        observations = [(trade, b) for b in buys]
        extra = replace(buys[0], accession="late", value=Decimal(1_000_000))
        self.assertEqual(
            list(detect(observations)),
            list(detect([*observations, (trade + timedelta(days=5), extra)])),
        )

    def test_reject_changed_total(self):
        report = json.loads((ROOT / "study-2025.json").read_text(encoding="utf8"))
        report["baseline"][0]["reported_value"] = "999999.99"
        with self.assertRaisesRegex(ValueError, "Value mismatch"):
            validate(report)
