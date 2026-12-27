"""Shared screening rules. No network, database, prices or wall clock."""

import re
from collections import Counter, defaultdict, deque
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from decimal import Decimal, InvalidOperation
from itertools import groupby


def number(text: str) -> Decimal | None:
    try:
        value = Decimal(text)
        # An absurd magnitude is unusable, and would overflow when multiplied or summed.
        return value if value.is_finite() and abs(value.adjusted()) < 30 else None
    except InvalidOperation:
        return None


@dataclass(frozen=True)
class Owner:
    cik: str
    name: str
    role: str
    eligible: bool


@dataclass(frozen=True)
class Row:
    key: str
    traded: date | None
    security: str
    code: str
    side: str
    ownership: str
    shares: Decimal | None
    price: Decimal | None
    notes: tuple[str, ...] = ()
    # Only notes attached to the trade, not the resulting holdings or ownership.
    trade_notes: tuple[str, ...] = ()

    @property
    def value(self) -> Decimal | None:
        if self.shares and self.price and self.shares > 0 and self.price > 0:
            return self.shares * self.price
        return None


@dataclass(frozen=True)
class Filing:
    accession: str
    issuer: str
    ticker: str
    filed: date
    accepted: datetime | None
    form: str
    plan: bool | None
    owners: tuple[Owner, ...]
    rows: tuple[Row, ...]
    company: str = ""


COMMON = re.compile(r"\b(?:common (?:stock|shares?)|ordinary shares?)\b", re.IGNORECASE)
OTHER = re.compile(
    r"\b(?:warrants?|units?|preferred|options?|rights?|restricted)\b", re.IGNORECASE
)
PRIVATE = re.compile(
    r"\b(?:private[- ]placement|privately negotiated|PIPE financing)\b", re.IGNORECASE
)
OFFERING = re.compile(
    r"\b(?:public offering|IPO|directed share program|subscription agreement)\b",
    re.IGNORECASE,
)
PROGRAM = re.compile(
    r"\b(?:reinvestment of dividends|dividend reinvestment|employee stock purchase plan|"
    r"in lieu of cash compensation|compensation plan)\b",
    re.IGNORECASE,
)
# Version 3 reads notes attached to the trade for these. Notes on the holdings often
# describe how other shares were acquired.
DEAL = re.compile(
    r"\bprivate (?:purchase|sale|offering|(?:secondary )?transaction)\b|\bPIPE\b|"
    r"\b(?:purchase|sale|assignment|subscription) agreement\b",
    re.IGNORECASE,
)
ISSUANCE = re.compile(
    r"\boffering\b|\bsubscription\b|\block-?up agreement\b|"
    r"\bconversion (?:agreement|price)\b|"
    r"\bconversion of (?:[\w-]+ ){0,4}(?:notes?|interest|debt|principal|loan)\b",
    re.IGNORECASE,
)
PAYMENT = re.compile(
    r"\b(?:stock|share) purchase plan\b|\bDRIP\b|\breinvest|\bdividend investment plan\b|"
    r"\bretainers?\b|\bdirector(?:'?s|s')? fees?\b|\bin lieu of (?:a )?cash\b|"
    r"\b16b-3\(d\)",
    re.IGNORECASE,
)
UNLISTED = {"", "none", "n/a", "na"}
RULE_VERSION = "direct-purchase-v3"
PREVIOUS_VERSION = "direct-purchase-v2"
ELIGIBLE = "candidate"


def classify(f: Filing, row: Row, version: str = RULE_VERSION) -> str:
    """First exclusion reason; passing this screen does not prove trade venue."""
    reason = classify_v2(f, row)
    if reason != ELIGIBLE or version == PREVIOUS_VERSION:
        return reason
    if f.ticker.strip().lower() in UNLISTED:
        return "no listed ticker"
    for pattern, reason in (
        (DEAL, "private deal note"),
        (ISSUANCE, "offering or conversion note"),
        (PAYMENT, "plan or director pay note"),
    ):
        if any(pattern.search(note) for note in row.trade_notes):
            return reason
    return ELIGIBLE


def classify_v2(f: Filing, row: Row) -> str:
    """Kept unchanged, so version 3 can be measured against it."""
    if f.form != "4":
        return "amendment requires review"
    if (row.code, row.side) != ("P", "A"):
        return "not a purchase"
    if len(f.owners) != 1:
        return "unresolved ownership"
    owner = f.owners[0]
    if not owner.cik or not owner.eligible:
        return "ineligible owner"
    if not row.traded or row.traded > f.filed or row.value is None:
        return "unusable date or value"
    if not COMMON.search(row.security) or OTHER.search(row.security):
        return "security outside scope"
    if any(PRIVATE.search(note) for note in row.notes):
        return "private purchase language"
    if any(OFFERING.search(note) for note in row.notes):
        return "offering language"
    if row.ownership != "D":
        return "not direct"
    if f.plan:
        return "plan flagged on document"
    if any(PROGRAM.search(note) for note in row.trade_notes):
        return "reinvestment or compensation language"
    return ELIGIBLE


@dataclass(frozen=True)
class Rule:
    buyers: int = 3
    days: int = 14
    floor: int = 100_000
    # This many buyers at one exact price on one day look like a single deal, such as
    # an offering, and count for nothing. None turns the check off.
    same_price: int | None = 3

    def __post_init__(self):
        if min(self.buyers, self.days, self.floor, self.same_price or 1) <= 0:
            raise ValueError("All thresholds must be positive")


BASELINE = Rule()
RULES = {RULE_VERSION: BASELINE, PREVIOUS_VERSION: Rule(same_price=None)}


@dataclass(frozen=True)
class Buy:
    issuer: str
    owner: str
    accession: str
    key: str
    traded: date
    value: Decimal
    price: Decimal


def purchase(f: Filing, row: Row) -> Buy:
    """Called only for classified rows with a single eligible owner."""
    return Buy(
        f.issuer,
        f.owners[0].cik,
        f.accession,
        row.key,
        row.traded,
        row.value,
        row.price,
    )


@dataclass(frozen=True)
class Signal:
    issuer: str
    known_at: date | datetime
    members: tuple[Buy, ...]

    @property
    def buyers(self):
        return len({b.owner for b in self.members})

    @property
    def total(self):
        return sum(b.value for b in self.members)


# The archives round to a cent, so unrelated trades below this often show one price.
COARSE = Decimal("0.10")


def shared_prices(buys: Iterable[Buy], limit: int | None):
    """Trade day and price pairs reported by at least this many different buyers."""
    buyers = defaultdict(set)
    for b in buys:
        if b.price >= COARSE:
            buyers[b.traded, b.price].add(b.owner)
    return {key for key, owners in buyers.items() if limit and len(owners) >= limit}


def detect(observations: Iterable[tuple[date | datetime, Buy]], rule: Rule = BASELINE):
    """Use either acceptance datetimes or daily batches, never an invented timestamp.

    Recheck transaction windows on every disclosure, including late purchases.
    Once an episode fires, consume the trade dates through its end for this issuer.
    A shared price is judged on the purchases disclosed so far, never on later ones.
    """
    pending = defaultdict(list)
    through = {}
    seen = {}
    ordered = sorted(observations, key=lambda item: (item[0], item[1].issuer))
    for (when, issuer), batch in groupby(
        ordered, lambda item: (item[0], item[1].issuer)
    ):
        active = pending[issuer]
        for _, buy in batch:
            key = (buy.accession, buy.key)
            if key in seen:
                if seen[key] != (when, buy):
                    raise ValueError(f"Conflicting source row: {key}")
                continue
            seen[key] = (when, buy)
            if buy.traded > through.get(issuer, date.min):
                active.append(buy)
        active.sort(key=lambda b: (b.traded, b.accession, b.key))
        shared = shared_prices(active, rule.same_price)
        separate = [b for b in active if (b.traded, b.price) not in shared]
        window = deque()
        counts = Counter()
        total = Decimal(0)
        for end, trades in groupby(separate, lambda b: b.traded):
            while window and end - window[0].traded >= timedelta(days=rule.days):
                old = window.popleft()
                total -= old.value
                counts[old.owner] -= 1
                if not counts[old.owner]:
                    del counts[old.owner]
            for buy in trades:
                window.append(buy)
                total += buy.value
                counts[buy.owner] += 1
            if len(counts) >= rule.buyers and total >= rule.floor:
                through[issuer] = end
                yield Signal(issuer, when, tuple(window))
                window.clear()
                counts.clear()
                total = Decimal(0)
        if issuer in through:
            pending[issuer] = [b for b in active if b.traded > through[issuer]]
