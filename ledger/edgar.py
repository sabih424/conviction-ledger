"""Read an EDGAR complete-submission text file, keeping Table I rows only."""

import re
from datetime import date, datetime
from zoneinfo import ZoneInfo

from defusedxml.ElementTree import fromstring

from .signals import Filing, Owner, Row, number

EASTERN = ZoneInfo("America/New_York")


def flag(text):
    return {"true": True, "false": False, "1": True, "0": False}.get(
        text.strip().lower()
    )


def text(node, path):
    return node.findtext(path, "").strip()


def cik(value):
    if not re.fullmatch("[0-9]{1,10}", value) or not int(value):
        raise ValueError("Invalid CIK")
    return value.zfill(10)


def trade_date(value: str) -> date | None:
    """An XML Schema date can carry a zone; it still denotes a local trade day."""
    if not value:
        return None
    if not re.fullmatch(
        r"[0-9]{4}-[0-9]{2}-[0-9]{2}(?:Z|[+-](?:(?:0[0-9]|1[0-3]):[0-5][0-9]|14:00))?",
        value,
    ):
        raise ValueError("Invalid XML trade date")
    return date.fromisoformat(value[:10])


def owner(node):
    rel = "reportingOwnerRelationship/"
    director = flag(text(node, rel + "isDirector"))
    officer = flag(text(node, rel + "isOfficer"))
    title = text(node, rel + "officerTitle") or "Officer"
    return Owner(
        cik(text(node, "reportingOwnerId/rptOwnerCik")),
        text(node, "reportingOwnerId/rptOwnerName"),
        title if officer else "Director" if director else "Other",
        bool(director or officer),
    )


def transaction(node, ordinal, footnotes):
    amounts = "transactionAmounts/"
    traded = text(node, "transactionDate/value")
    references = dict.fromkeys(n.attrib["id"] for n in node.iter("footnoteId"))
    trade_refs = dict.fromkeys(
        ref.attrib["id"]
        for field in node
        if field.tag in {"transactionDate", "transactionCoding", "transactionAmounts"}
        for ref in field.iter("footnoteId")
    )
    return Row(
        f"I:{ordinal}",
        trade_date(traded),
        text(node, "securityTitle/value"),
        text(node, "transactionCoding/transactionCode"),
        text(node, amounts + "transactionAcquiredDisposedCode/value"),
        text(node, "ownershipNature/directOrIndirectOwnership/value"),
        number(text(node, amounts + "transactionShares/value")),
        number(text(node, amounts + "transactionPricePerShare/value")),
        tuple(footnotes[ref] for ref in references),
        tuple(footnotes[ref] for ref in trade_refs),
    )


def parse(raw: str) -> Filing:
    header, _, documents = raw.partition("</SEC-HEADER>")

    def required(pattern):
        match = re.search(pattern, header)
        if not match:
            raise ValueError(f"Missing EDGAR header field: {pattern}")
        return match[1]

    accession = required(r"ACCESSION NUMBER:\s*(\d{10}-\d{2}-\d{6})")
    stamp = required(r"<ACCEPTANCE-DATETIME>(\d{14})")
    filed = required(r"FILED AS OF DATE:\s*(\d{8})")
    xml = re.search(r"<XML>\s*(.*?)\s*</XML>", documents, re.DOTALL)
    if not xml:
        raise ValueError(f"No XML in {accession}")
    root = fromstring(xml[1], forbid_dtd=True)
    form = text(root, "documentType")
    issuer = text(root, "issuer/issuerCik")
    if (
        root.tag != "ownershipDocument"
        or form not in {"4", "4/A"}
        or not issuer.isdigit()
    ):
        raise ValueError(f"Unsupported filing: {accession}")
    notes = {
        f.attrib["id"]: "".join(f.itertext())
        for f in root.findall("footnotes/footnote")
    }
    rows = root.findall("nonDerivativeTable/nonDerivativeTransaction")
    return Filing(
        accession,
        cik(issuer),
        text(root, "issuer/issuerTradingSymbol"),
        date.fromisoformat(filed),
        datetime.strptime(stamp, "%Y%m%d%H%M%S").replace(tzinfo=EASTERN),
        form,
        flag(text(root, "aff10b5One")),
        tuple(owner(node) for node in root.findall("reportingOwner")),
        tuple(transaction(node, i, notes) for i, node in enumerate(rows, 1)),
        text(root, "issuer/issuerName"),
    )
