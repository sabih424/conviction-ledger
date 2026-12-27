"""Weekdays on which EDGAR accepts no filings."""

from datetime import date, timedelta

MONDAY, THURSDAY = 0, 3
# One-off closures. The 2025 SEC archives hold no Form 4 filed on any of them.
SPECIAL = {date(2025, 1, 9), date(2025, 12, 24), date(2025, 12, 26)}


def nth(year, month, weekday, n):
    first = date(year, month, 1)
    return first + timedelta(days=(weekday - first.weekday()) % 7 + 7 * (n - 1))


def observed(day):
    """A Saturday holiday closes EDGAR on Friday, and a Sunday one on Monday."""
    return day + timedelta(days={5: -1, 6: 1}.get(day.weekday(), 0))


def federal_holidays(year):
    last_of_may = date(year, 5, 31)
    return {
        observed(date(year, 1, 1)),
        nth(year, 1, MONDAY, 3),
        nth(year, 2, MONDAY, 3),
        last_of_may - timedelta(days=last_of_may.weekday()),
        observed(date(year, 6, 19)),
        observed(date(year, 7, 4)),
        nth(year, 9, MONDAY, 1),
        nth(year, 10, MONDAY, 2),
        observed(date(year, 11, 11)),
        nth(year, 11, THURSDAY, 4),
        observed(date(year, 12, 25)),
    }


def closed(day):
    # January 1 on a Saturday is observed on December 31 of the year before.
    return (
        day in SPECIAL
        or day in federal_holidays(day.year)
        or day in federal_holidays(day.year + 1)
    )


def accepts_filings(day):
    return day.weekday() < 5 and not closed(day)


def previous_filing_day(day):
    day -= timedelta(days=1)
    while not accepts_filings(day):
        day -= timedelta(days=1)
    return day
