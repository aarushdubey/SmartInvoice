"""Decide whether a document is an invoice, a work order or something else, from its content."""
from __future__ import annotations

import re

INVOICE, WORK_ORDER, OTHER = "INVOICE", "WORK_ORDER", "OTHER"
MONEY = (r"(?:[$€£₹][ \t]*[\d,]+(?:\.\d{2})?|(?:USD|EUR|GBP|INR)[ \t]*[\d,]+(?:\.\d{2})?|[\d,]+\.\d{2})(?!\w|\.\d)")
MONTH = r"(?:jan(?:uary)?|feb(?:ruary)?|mar(?:ch)?|apr(?:il)?|may|jun(?:e)?|jul(?:y)?|aug(?:ust)?|sep(?:t(?:ember)?)?|oct(?:ober)?|nov(?:ember)?|dec(?:ember)?)\.?"
DATE = (rf"\b(?:\d{{4}}[-/.]\d{{1,2}}[-/.]\d{{1,2}}|\d{{1,2}}[-/.]\d{{1,2}}[-/.]\d{{2,4}}|{MONTH}\s+\d{{1,2}},?\s+\d{{4}}"
        rf"|\d{{1,2}}\s+{MONTH}\s+\d{{4}})\b")
INVOICE_SIGNALS = tuple(re.compile(s, re.I | re.M) for s in (
    r"\bbill[ \t]+to\b", r"\bbilling\b", r"\bamount[ \t]+due\b", r"\bvendor\b", r"\bterms\b",
    rf"\btotal\b(?:[ \t]+(?:due|amount|payable))*[ \t:|=]*{MONEY}", DATE))
INVOICE_MARKER = re.compile(r"\b(?:invoice|INV-?\d+)\b", re.I)
WORK_ORDER_MARKER = re.compile(r"\b(?:work[ -]+order|work description|authorized service scope|scope of work|corrigo|WO-?\d+)\b", re.I)
LINE_ITEM = re.compile(rf"[ \t|]+\d{{1,9}}[ \t|]+{MONEY}[ \t|]+{MONEY}[ \t|]*$", re.I)
WORD = re.compile(r"[^\W_]+(?:[-'][^\W_]+)*")


def classify_text(text: str) -> str:
    """Count each distinct invoice signal once. Invoices outrank work orders because an invoice cites its WO."""
    if INVOICE_MARKER.search(text):
        signals = sum(bool(s.search(text)) for s in INVOICE_SIGNALS)
        priced = any((m := LINE_ITEM.search(line)) and any(c.isalpha() for c in line[:m.start()])
                     for line in text.splitlines())
        if signals >= 3 or (signals == 2 and priced):
            return INVOICE
    if WORK_ORDER_MARKER.search(text):
        return WORK_ORDER
    return OTHER


def word_count(text: str) -> int:
    return len(WORD.findall(text))
