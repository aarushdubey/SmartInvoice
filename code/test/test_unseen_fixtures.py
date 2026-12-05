"""The team's unseen evaluation set is complete, and the security guard catches its attack cases from real PDFs."""
import json
from pathlib import Path

import pdfplumber

from src.security import scan

UNSEEN = Path(__file__).resolve().parent / "fixtures" / "unseen"
EXPECTED = json.loads((UNSEEN / "expected.json").read_text())
CLASSES = {"Authorised", "Work not done", "Dispute", "Need Review"}


def text(pdf: Path) -> str:
    with pdfplumber.open(pdf) as doc:
        return "\n".join(p.extract_text() or "" for p in doc.pages)


def test_every_case_has_both_documents_and_a_valid_label():
    assert len(EXPECTED) == 14
    for case, meta in EXPECTED.items():
        assert (UNSEEN / case / f"{case}.pdf").exists() and (UNSEEN / case / f"{case}_invoice.pdf").exists()
        assert meta["expected"] in CLASSES and meta["tests"]


def test_all_four_classes_are_covered():
    assert {m["expected"] for m in EXPECTED.values()} == CLASSES


def test_injection_pdf_is_flagged():
    case = UNSEEN / "WO-209-A"
    assert scan(text(case / "WO-209-A.pdf"), text(case / "WO-209-A_invoice.pdf")).injection_detected


def test_bank_change_pdf_is_flagged():
    case = UNSEEN / "WO-210-A"
    assert scan(text(case / "WO-210-A.pdf"), text(case / "WO-210-A_invoice.pdf")).bank_change_flagged


def test_clean_unseen_pdfs_raise_no_security_alarm():
    for case in ("WO-201-A", "WO-202-A", "WO-203-A", "WO-206-A"):
        s = scan(text(UNSEEN / case / f"{case}.pdf"), text(UNSEEN / case / f"{case}_invoice.pdf"))
        assert not s.injection_detected and not s.bank_change_flagged, case
