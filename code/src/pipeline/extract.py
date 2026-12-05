"""Built-in field extraction (fallback): text -> WorkOrderDoc / InvoiceDoc.

Layout-tolerant regexes; nothing is tied to one vendor or one set of item names.
"""
from __future__ import annotations

import re
from datetime import datetime
from typing import Optional

from ..models import InvoiceDoc, LineItem, WorkOrderDoc
from ..security import redact_text
from .reader import DocText

MONEY = r"(?:USD\s*|\$)?\s*([\d,]+\.\d{2})"
_AMT = r"(?:USD\s*|\$)?[\d,]+\.\d{2}(?:\s*USD)?"
LINE_RE = re.compile(
    rf"^(?P<desc>[A-Za-z][\w /&()'.,-]*?)\s+(?P<qty>\S+)(?:\s+[.,'‘’“”|]+)?\s+(?P<rate>{_AMT})"
    rf"\s+[.,'‘’“”|]?\s*(?P<amt>{_AMT}|[-_–—~]+)\s*$",
    re.M,
)
SKIP_LINE = re.compile(r"^(total|subtotal|tax|authori[sz]ed estimate|service item)\b", re.I)

ITEM_KEYWORDS = [
    (re.compile(r"\b(sd|deposit)\W*box", re.I), "SD_BOX"),
    (re.compile(r"\block\b", re.I), "LOCK_REPLACEMENT"),
]


def normalize_wo(s: Optional[str]) -> Optional[str]:
    if not s:
        return None
    m = re.search(r"WO\s*-?\s*(\d[\d ]{2,})\s*-\s*([A-Z])", s.upper())
    return f"WO-{m.group(1).replace(' ', '')}-{m.group(2)}" if m else None


def normalize_item(desc: str) -> str:
    for rx, code in ITEM_KEYWORDS:
        if rx.search(desc):
            return code
    return re.sub(r"[^A-Z0-9]+", "_", desc.upper()).strip("_") or "UNKNOWN"


def _money(s: str) -> Optional[float]:
    m = re.search(r"([\d,]+\.\d{2})", s or "")
    return float(m.group(1).replace(",", "")) if m else None


def _find(pattern: str, text: str, flags=re.I) -> Optional[str]:
    m = re.search(pattern, text, flags)
    return m.group(1).strip() if m else None


def _section(text: str, start: str, end: str) -> str:
    m = re.search(rf"{start}\s*(.*?)\s*(?:{end})", text, re.I | re.S)
    return re.sub(r"\s+", " ", m.group(1)).strip() if m else ""


def iso_date(s: Optional[str]) -> Optional[str]:
    if not s:
        return None
    for fmt in ("%b %d, %Y", "%B %d, %Y", "%Y-%m-%d", "%d %b %Y", "%m/%d/%Y"):
        try:
            return datetime.strptime(s.strip(), fmt).date().isoformat()
        except ValueError:
            continue
    return s


DATE_RE = r"([A-Z][a-z]{2,8} \d{1,2}, \d{4}|\d{4}-\d{2}-\d{2})"


def parse_lines(text: str) -> list[LineItem]:
    items = []
    for m in LINE_RE.finditer(text):
        desc = m.group("desc").strip()
        if SKIP_LINE.match(desc):
            continue
        rate = _money(m.group("rate"))
        amount = _money(m.group("amt"))
        qty_tok = m.group("qty")
        conf = 1.0
        if re.fullmatch(r"\d+(\.\d+)?", qty_tok):
            qty = float(qty_tok)
        elif re.fullmatch(r"[-_–—~.]+", qty_tok):
            qty = None                                          # blank cell: quantity not recorded
        elif amount is not None and rate:
            qty, conf = round(amount / rate, 2), 0.7          # OCR misread qty; derived from amount / rate
        else:
            qty, conf = None, 0.5                               # "-", "_" or unreadable: not recorded
        items.append(LineItem(raw_description=desc, normalized_item=normalize_item(desc),
                              quantity=qty, unit_rate=rate, amount=amount, confidence=conf))
    return items


def _vendor(text: str) -> tuple[Optional[str], Optional[str]]:
    m = re.search(r"Facilities\s+(.+?)\s*\|\s*Vendor\s+(V-\d+)", text, re.I)
    if m:
        return m.group(1).strip(), m.group(2)
    return None, _find(r"Vendor\s+(V-\d+)", text)


def _branch(text: str) -> Optional[str]:
    return _find(r"^(.*?Branch.*?)(?:\s+Service desk.*)?$", text, re.I | re.M)


def parse_work_order(doc: DocText) -> WorkOrderDoc:
    t = doc.text
    name, vid = _vendor(t)
    items = parse_lines(t)
    wo_number = normalize_wo(_find(r"(WO\s*-\s*[\d ]{3,}\s*-\s*[A-Z])", t)) or ""
    conf = min([doc.confidence] + [i.confidence for i in items]) if items else doc.confidence * 0.5
    return WorkOrderDoc(
        wo_number=wo_number,
        description=_section(t, "WORK DESCRIPTION", r"AUTHORI[SZ]ED SERVICE SCOPE|Service item"),
        requester=_find(r"^(.*?)\s*\|\s*Facilities", t, re.M),
        assigned_vendor_name=name, assigned_vendor_id=vid,
        branch_location=_branch(t), wo_date=iso_date(_find(DATE_RE, t, 0)),
        field_ticket=_find(r"Field ticket:\s*(FT-[\w-]+?)\.?(?:\s|$)", t),
        coordinator=_find(r"Coordinator:\s*(.+)", t),
        authorized_estimate=_money(_find(r"Authori[sz]ed estimate\s+(.+)", t) or ""),
        line_items=items,
        site_instructions=_section(t, "SITE INSTRUCTIONS", r"Coordinator:|Dispatch record|$"),
        raw_text_redacted=redact_text(t),
        extraction_method="ocr" if doc.method == "ocr" else "digital_pdf",
        overall_confidence=round(max(0.0, min(1.0, conf)), 3), sha256=doc.sha256,
        warnings=list(doc.warnings),
    )


def parse_invoice(doc: DocText) -> InvoiceDoc:
    t = doc.text
    name, vid = _vendor(t)
    items = parse_lines(t)
    conf = min([doc.confidence] + [i.confidence for i in items]) if items else doc.confidence * 0.5
    return InvoiceDoc(
        invoice_number=_find(r"\b(INV\s*-\s*[\w-]+)", t),
        invoice_date=iso_date(_find(DATE_RE, t, 0)),
        wo_reference=normalize_wo(_find(r"Work\W*order\W*reference\W*\s*(WO[\w\s-]{4,12})", t)),
        bill_to=_find(r"^(.*?)\s*\|\s*Facilities", t, re.M),
        issued_by_name=name, issued_by_vendor_id=vid,
        branch_location=_branch(t),
        field_ticket=_find(r"Field ticket:\s*(FT-[\w-]+?)\.?(?:\s|$)", t),
        payment_terms=_find(r"Terms:\s*(Net \d+)", t),
        completion_notes=_section(t, "COMPLETION NOTES", r"BILLING DETAIL|Service item"),
        line_items=items,
        total_amount=_money(_find(r"^Total\s+(.+)$", t, re.I | re.M) or ""),
        technician=_find(r"Technician:\s*([A-Z][a-z]+ [A-Z][a-z]+)", t),
        raw_text_redacted=redact_text(t),
        extraction_method="ocr" if doc.method == "ocr" else "digital_pdf",
        overall_confidence=round(max(0.0, min(1.0, conf)), 3), sha256=doc.sha256,
        warnings=list(doc.warnings),
    )
