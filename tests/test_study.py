from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from zipfile import ZipFile

from ledger.study import study


def fixture(path, first, last):
    """Two artificial quarterly files let a single episode span the boundary."""
    submissions = [
        "ACCESSION_NUMBER\tDOCUMENT_TYPE\tISSUERCIK\tISSUERNAME\tISSUERTRADINGSYMBOL\tFILING_DATE\tAFF10B5ONE\tDATE_OF_ORIG_SUB"
    ]
    owners = ["ACCESSION_NUMBER\tRPTOWNERCIK\tRPTOWNERNAME\tRPTOWNER_RELATIONSHIP"]
    rows = [
        "ACCESSION_NUMBER\tNONDERIV_TRANS_SK\tTRANS_CODE\tSECURITY_TITLE\tTRANS_DATE\tTRANS_ACQUIRED_DISP_CD\tDIRECT_INDIRECT_OWNERSHIP\tTRANS_SHARES\tTRANS_PRICEPERSHARE\tTRANS_DATE_FN"
    ]
    notes = ["ACCESSION_NUMBER\tFOOTNOTE_ID\tFOOTNOTE_TXT"]
    for i in range(first, last + 1):
        filed = "31-MAR-2025" if i < 3 else "01-APR-2025"
        form = "4/A" if i == 6 else "4"
        original = "31-MAR-2025" if i == 6 else ""
        submissions.append(
            f"{i}\t{form}\t111\tTest Company\tXYZ\t{filed}\t0\t{original}"
        )
        owners.append(f"{i}\t{1 if i == 6 else i}\tTest {i}\tDirector,Officer")
        rows.append(f"{i}\t1\tP\tCommon Stock\t{filed}\tA\tD\t10000\t{4 + i}\tF1, F2")
        notes.append(f"{i}\tF1\tUnrelated note")
        if i != 5:
            note = "directed share program" if i == 4 else "ordinary purchase"
            notes.append(f"{i}\tF2\t{note}")
    with ZipFile(path, "w") as z:
        for name, lines in [
            ("SUBMISSION", submissions),
            ("REPORTINGOWNER", owners),
            ("NONDERIV_TRANS", rows),
            ("FOOTNOTES", notes),
        ]:
            z.writestr(name + ".tsv", "\n".join(lines))


class StudyTests(TestCase):
    def test_quarter_boundary_note_resolution_and_amendment(self):
        with TemporaryDirectory() as tmp:
            a, b = Path(tmp) / "a.zip", Path(tmp) / "b.zip"
            fixture(a, 1, 2)
            fixture(b, 3, 6)
            data = study([b, a])
            counts = data["filings_and_coverage"]
            self.assertEqual(counts["amendments_held_out"], 1)
            self.assertEqual(counts["unresolved_footnote_rows"], 1)
            self.assertEqual(counts["candidate_filings"], 3)
            self.assertEqual(
                data["table_i_p_rows_by_first_decision"]["offering language"], 1
            )
            (event,) = data["baseline"]
            self.assertEqual(event["reported_value"], "180000")
            self.assertEqual(event["filing_date"], "2025-04-01")
            # Filing 6 amends filing 1. It is flagged, and its rows are not used.
            self.assertEqual(event["amended_by"], ["6"])
            with self.assertRaisesRegex(ValueError, "Duplicate submission"):
                study([a, a])
