from datetime import date, timedelta
from unittest import TestCase

from ledger.holidays import accepts_filings, closed, previous_filing_day


def closures(year):
    days = (date(year, 1, 1) + timedelta(days=i) for i in range(366))
    return [
        d.strftime("%m-%d")
        for d in days
        if d.year == year and d.weekday() < 5 and closed(d)
    ]


class HolidayTests(TestCase):
    def test_matches_every_weekday_without_filings_in_the_2025_archives(self):
        self.assertEqual(
            closures(2025),
            [
                "01-01",
                "01-09",
                "01-20",
                "02-17",
                "05-26",
                "06-19",
                "07-04",
                "09-01",
                "10-13",
                "11-11",
                "11-27",
                "12-24",
                "12-25",
                "12-26",
            ],
        )

    def test_matches_the_2026_edgar_calendar(self):
        self.assertEqual(
            closures(2026),
            [
                "01-01",
                "01-19",
                "02-16",
                "05-25",
                "06-19",
                "07-03",
                "09-07",
                "10-12",
                "11-11",
                "11-26",
                "12-25",
            ],
        )

    def test_weekend_holidays_and_year_boundary(self):
        self.assertTrue(closed(date(2027, 12, 31)))
        self.assertFalse(closed(date(2028, 1, 3)))
        self.assertTrue(closed(date(2023, 1, 2)))
        self.assertFalse(accepts_filings(date(2026, 12, 26)))
        self.assertEqual(previous_filing_day(date(2026, 12, 28)), date(2026, 12, 24))
