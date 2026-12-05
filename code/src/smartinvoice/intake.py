"""Deterministic intake checks and read-only case status."""
from collections.abc import Mapping
import re

INVOICE = "INVOICE"
WORK_ORDER = "WORK_ORDER"
OTHER = "OTHER"
REQUIRED = {
    "invoice_number": "invoiceNumber",
    "supplier_name": "supplierName",
    "invoice_date": "invoiceDate",
    "invoice_amount": "amount",
    "currency": "currency",
    "work_order_id": "workOrderNumber",
}
REVIEW_CHECKS = {"confidence", "duplicate", "bank_details", "document_instructions"}
EXCEPTION_CHECKS = {"completed_scope", "price_and_totals", "approval_limit", "tax", "supplier"}

MONEY = (r"(?:[$€£][ \t]*[\d,]+(?:\.\d{2})?|"
         r"(?:USD|EUR|GBP|INR)[ \t]*[\d,]+(?:\.\d{2})?|[\d,]+\.\d{2})(?!\w|\.\d)")
MONTH = r"(?:jan(?:uary)?|feb(?:ruary)?|mar(?:ch)?|apr(?:il)?|may|jun(?:e)?|jul(?:y)?|aug(?:ust)?|sep(?:t(?:ember)?)?|oct(?:ober)?|nov(?:ember)?|dec(?:ember)?)\.?"
DATE = rf"\b(?:\d{{4}}[-/.]\d{{1,2}}[-/.]\d{{1,2}}|\d{{1,2}}[-/.]\d{{1,2}}[-/.]\d{{2,4}}|{MONTH}\s+\d{{1,2}},?\s+\d{{4}}|\d{{1,2}}\s+{MONTH}\s+\d{{4}})\b"
LINE_ITEM = re.compile(rf"[ \t|]+\d{{1,9}}[ \t|]+{MONEY}[ \t|]+{MONEY}[ \t|]*$", re.I)
INVOICE_SIGNALS = tuple(re.compile(signal, re.I | re.M) for signal in (
    r"\bbill[ \t]+to\b", r"\bbilling\b", r"\bamount[ \t]+due\b", r"\bvendor\b", r"\bterms\b",
    rf"\btotal\b(?:[ \t]+(?:due|amount|payable))*[ \t:|=]*{MONEY}", DATE,
))
INVOICE_MARKER = re.compile(r"\b(?:invoice|INV-\d+)\b", re.I)
WORK_ORDER_MARKER = re.compile(
    r"\b(?:work[ -]+order|work description|authorized service scope|corrigo|WO-\d+)\b", re.I
)
WORK_ORDER_HEADING = re.compile(
    r"^\s*(?:(?:corrigo\s+)?work[ -]+order\s*(?:$|[:#]|WO-)|work description\b|authori[sz]ed service scope\b)",
    re.I | re.M,
)
INVOICE_HEADING = re.compile(r"^\s*(?:(?:service|tax|commercial)\s+)?invoice\s*(?:$|[:#]|INV-)", re.I | re.M)
WORD = re.compile(r"[^\W_]+(?:[-'][^\W_]+)*")


class IntakeRejected(ValueError):
    def __init__(self, document_type, message):
        super().__init__(message)
        self.document_type = document_type


def inspect_work_order(data, read_document):
    if file_type(data) is None:
        raise IntakeRejected("UNSUPPORTED", "Unsupported work-order file type.")
    document = read_document(data)
    if document.issue:
        raise IntakeRejected(OTHER, document.issue)
    text = "\n".join(line.text for line in document.lines)
    category = classify_document(text)
    if category != WORK_ORDER or not WORK_ORDER_HEADING.search(text) or INVOICE_HEADING.search(text):
        raise IntakeRejected(category, "Upload a work order with a readable work-order heading and reference.")
    return document


def single_page_tiff(data):
    """Read the first TIFF directory and require no next image directory."""
    byte_order = "little" if data[:2] == b"II" else "big"
    big_tiff = int.from_bytes(data[2:4], byte_order) == 43
    if big_tiff and (int.from_bytes(data[4:6], byte_order) != 8 or data[6:8] != b"\0\0"):
        return False
    header, offset_start, count_size, entry_size, offset_size = (16, 8, 8, 20, 8) if big_tiff else (8, 4, 2, 12, 4)
    offset = int.from_bytes(data[offset_start:header], byte_order)
    if offset < header or offset + count_size > len(data):
        return False
    entries = int.from_bytes(data[offset:offset + count_size], byte_order)
    next_offset = offset + count_size + entries * entry_size
    return entries > 0 and data[next_offset:next_offset + offset_size] == bytes(offset_size)


def file_type(data):
    if data.startswith(b"%PDF-"):
        return "PDF"
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "PNG"
    if data.startswith(b"\xff\xd8\xff"):
        return "JPEG"
    if data[:4] in (b"II*\0", b"MM\0*", b"II+\0", b"MM\0+") and single_page_tiff(data):
        return "TIFF"
    return None


def classify_document(text):
    """Count each distinct invoice signal at most once."""
    if INVOICE_MARKER.search(text):
        signals = sum(bool(signal.search(text)) for signal in INVOICE_SIGNALS)
        if signals >= 3 or (signals == 2 and any(
            (match := LINE_ITEM.search(line)) and any(char.isalpha() for char in line[:match.start()])
            for line in text.splitlines()
        )):
            return INVOICE
    if WORK_ORDER_MARKER.search(text):
        return WORK_ORDER
    return OTHER


def inspect_invoice(data, read_document, manual=False):
    """Reuse the existing text/OCR result for field extraction after intake."""
    kind = file_type(data)
    if kind is None:
        raise IntakeRejected("UNSUPPORTED", "unsupported file type")
    document = read_document(data)
    text = "\n".join(line.text for line in document.lines)
    category = classify_document(text)
    words = len(WORD.findall(text))
    if manual and (document.issue or (category != INVOICE and INVOICE_MARKER.search(text)
                                     and not WORK_ORDER_HEADING.search(text))):
        document.issue = document.issue or "The uploaded invoice's document type could not be verified."
        return document
    # Short readable scans and unreadable PDFs still go through the existing review path.
    if not manual and (kind == "PDF" or words) and words < 15:
        return document
    if category == WORK_ORDER:
        raise IntakeRejected(category, "This looks like a work order, not an invoice")
    if category != INVOICE:
        raise IntakeRejected(category, "This does not look like an invoice")
    return document


def validate_invoice_type(extracted):
    """Report field presence only. Amount zero is present; the rules decide validity."""
    if not isinstance(extracted, Mapping) or not isinstance(extracted.get("fields"), Mapping):
        return {"status": "REJECTED", "missing_fields": []}
    fields = extracted["fields"]
    missing = []
    for name, key in REQUIRED.items():
        field = fields.get(key)
        value = field.get("value") if isinstance(field, Mapping) else None
        if value is None or isinstance(value, str) and not value.strip():
            missing.append(name)
    return {"status": "INCOMPLETE" if missing else "VALID", "missing_fields": missing}


def pipeline_status(case, invoice_validation):
    """Derive a display status without storing it or using it in payment decisions."""
    checks = {check["code"]: check["status"] for check in case["checks"] if check["status"] != "PASS"}
    if invoice_validation["status"] != "VALID" or "mandatory_fields" in checks:
        return "INCOMPLETE"
    if REVIEW_CHECKS.intersection(checks) or checks.get("completed_scope") == "REVIEW":
        return "HUMAN_REVIEW"
    if EXCEPTION_CHECKS.intersection(checks) or "FAIL" in checks.values():
        return "EXCEPTION"
    if case["classification"] == "Authorised":
        return "READY_FOR_PAYMENT_REQUEST"
    return "HUMAN_REVIEW"
