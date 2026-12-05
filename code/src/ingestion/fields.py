"""Turn positioned lines into the canonical WorkOrderDoc and InvoiceDoc, with evidence for every field."""
from __future__ import annotations

from datetime import date
from decimal import Decimal, InvalidOperation
import re
from typing import Callable, Optional

from src.models import (BoundingBox, ExtractedField, IngestionMeta, InvoiceDoc, LineItem, WorkOrderDoc)

from .catalog import Catalog, get_catalog
from .quantities import read_quantities
from .security import INJECTION, redact_text
from .types import Line, RawDocument

WO_ID = r"WO\s*[-–—#]?\s*\d[A-Z0-9]*(?:\s*[-–—]\s*[A-Z0-9]+)*"
INV_ID = r"INV\s*[-–—#]?\s*(?=[A-Z0-9-]*\d)[A-Z0-9]+(?:\s*[-–—]\s*[A-Z0-9]+)*"
ID = r"[A-Z0-9]+(?:[-_][A-Z0-9]+)+"
MONTHS = "jan feb mar apr may jun jul aug sep oct nov dec".split()
MON = r"(?:Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)[a-z]*\.?"
DATE = rf"\b(?:\d{{4}}[-/]\d{{2}}[-/]\d{{2}}|{MON}\s+\d{{1,2}},?\s+\d{{4}}|\d{{1,2}}\s+{MON},?\s+\d{{4}})\b"
SYMBOLS = {"$": "USD", "€": "EUR", "£": "GBP", "₹": "INR"}
MONEY = r"(?:[$€£₹]\s*-?\d[\d,]*(?:\.\d{1,2})?|-?\d[\d,]*\.\d{2})"
HEADERS = re.compile(r"^\s*(?:COMPLETION\s+NOTES|BILLING\s+DETAIL|SERVICE\s+RECORD|LINE\s+ITEMS|CHARGES|"
                     r"WORK\s+DESCRIPTION|AUTHORIZED\s+SERVICE\s+SCOPE|SITE\s+INSTRUCTIONS|BILL\s+TO|ISSUED\s+BY|"
                     r"REQUESTED\s+BY|ASSIGNED\s+VENDOR|SUMMARY|TERMS)\b", re.I)
PLACE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9 .'&]*?\b(?:Branch|Office|Store|Plaza|Tower|Building|Centre|Center|Warehouse|Campus)\b"
                   r"(?:\s*[-–—,]?\s*[A-Za-z0-9 .'&]+)?$", re.I)


def money(text: str) -> float:
    return float(Decimal(re.sub(r"[^\d.\-]", "", text)))


def normal_id(text: str) -> str:
    text = re.sub(r"\s+", "", text.upper().replace("–", "-").replace("—", "-"))
    return re.sub(r"^(WO|INV)#?(?=\d)", r"\1-", text)


def date_value(text: str) -> str:
    text = text.strip()
    if text[:4].isdigit():
        return date.fromisoformat(text.replace("/", "-")).isoformat()
    parts = text.replace(",", " ").replace(".", "").split()
    day, name, year = parts if parts[0].isdigit() else (parts[1], parts[0], parts[2])
    return date(int(year), MONTHS.index(name[:3].lower()) + 1, int(day)).isoformat()


def cells(text: str) -> list[str]:
    return [c.strip() for c in re.split(r"\s{3,}", text.strip()) if c.strip()]


def repair_ocr(lines: list[Line]) -> tuple[list[Line], int]:
    """Fix the identifier damage OCR does ("WO-1 18-A", "INV-889 01") without touching prose."""
    fixed, count = [], 0
    for line in lines:
        text = re.sub(r"\b(WO|INV|FT)\s*-\s*(\d+) (\d+)\b", r"\1-\2\3", line.text)
        text = re.sub(r"\b(WO|INV|FT)\s*-\s*(\d+)\s*-\s*([A-Z0-9])\b", r"\1-\2-\3", text)
        if text != line.text:
            count += 1
            line = Line(text, line.page, line.index, line.confidence, line.box, ())
        fixed.append(line)
    return fixed, count


class Reader:
    """Pattern helpers that record where every value came from."""

    def __init__(self, raw: RawDocument, lines: list[Line]):
        self.raw, self.lines = raw, lines
        self.evidence: dict[str, ExtractedField] = {}
        self.method = "digital_pdf" if raw.method == "digital_pdf" else "ocr"

    def put(self, key: str, value, sources: list[Line]):
        if value is None or not sources:
            return
        box = None
        first = sources[0]
        if first.box:
            box = BoundingBox(page=first.page, x0=first.box[0], y0=first.box[1], x1=first.box[2], y1=first.box[3])
        self.evidence[key] = ExtractedField(
            value=value, confidence=min(s.confidence for s in sources),
            source_snippet=redact_text(" / ".join(s.text.strip() for s in sources[:3]))[:300],
            bbox=box, extraction_method=self.method)

    def find(self, key: str, pattern: str, transform: Callable = str, subset: Optional[list[Line]] = None) -> bool:
        for line in (self.lines if subset is None else subset):
            m = re.search(pattern, line.text, re.I)
            if m:
                try:
                    self.put(key, transform(m.group(1)), [line.selected(*m.span(1))])
                except (ValueError, InvalidOperation, IndexError, KeyError):
                    continue
                return True
        return False

    def value(self, key: str, default=None):
        field = self.evidence.get(key)
        return field.value if field else default

    def conf(self, key: str) -> Optional[float]:
        field = self.evidence.get(key)
        return field.confidence if field else None


def section(lines: list[Line], start: str, end: str) -> list[Line]:
    active, out = False, []
    for line in lines:
        if not active and re.search(start, line.text, re.I):
            active = True
        elif active:
            if re.search(end, line.text, re.I):
                break
            out.append(line)
    return out


def find_site(lines: list[Line]) -> tuple[Optional[Line], Optional[str]]:
    for line in lines:
        m = re.search(r"\b(?:service\s+)?(?:location|site|premises)\s*:\s*([A-Za-z0-9][^|]{3,80}?)\s*$", line.text, re.I)
        if m:
            return line.selected(*m.span(1)), m.group(1).strip()
    for line in lines:
        for cell in cells(line.text):
            if PLACE.match(cell) and len(cell) < 80:
                start = line.text.index(cell)
                return line.selected(start, start + len(cell)), cell
    for i, line in enumerate(lines[:30]):
        if re.search(r"\b(?:BILL\s+TO|REQUESTED\s+BY)\b", line.text, re.I) and i + 2 < len(lines):
            org, candidate = lines[i + 1], lines[i + 2]
            first = cells(candidate.text)[:1]
            if "|" in org.text and first and not re.search(r"\d{3}[\s.-]\d{4}", first[0]):
                return candidate, first[0]
    return None, None


def common(r: Reader, lines: list[Line], invoice: bool):
    r.find("wo", rf"\b({WO_ID})\b", normal_id)
    r.find("vendor_id", r"\bVendor(?:\s+(?:ID|No\.?|#))?\s*[:#]?\s*([A-Z]{1,3}\s*[-–—]?\s*\d{2,})\b", normal_id)
    r.find("vendor_name", r"\b([A-Za-z0-9][A-Za-z0-9 &.,'-]{1,70}?)\s*[|¦I]\s*Vendor\b", lambda s: s.split("   ")[-1].strip())
    if invoice and "vendor_name" not in r.evidence and lines:
        top = cells(lines[0].text)
        if top and not re.search(rf"{INV_ID}|{WO_ID}", top[0], re.I):
            r.put("vendor_name", top[0], [lines[0].selected(0, len(top[0]))])
    evidence, site = find_site(lines)
    if site:
        r.put("site", site, [evidence])
    if not r.find("field_ticket", r"\b(FT\s*[-–—]\s*[A-Z0-9]+(?:\s*[-–—]\s*[A-Z0-9]+)*)\b", normal_id):
        r.find("field_ticket", r"\b(?:field|service|dispatch)\s+ticket\s*(?:no\.?|#)?\s*:\s*([A-Z0-9][A-Z0-9-]{2,})", normal_id)
    if not r.find("currency", r"\(([A-Z]{3})\)\s*$", str.upper):
        if not r.find("currency", r"\bCurrency\s*:\s*([A-Z]{3})\b", str.upper):
            r.find("currency", r"([$€£₹])\s*\d", lambda s: SYMBOLS[s])


def parse_items(lines: list[Line], candidates: list[Line], catalog: Catalog):
    row = re.compile(rf"^(.+?)\s+([0-9]+)\s+({MONEY})\s+({MONEY})\s*$")
    damaged = re.compile(rf"^(.+?)\s+(\S{{1,3}})\s+({MONEY})\s+({MONEY})\s*$")
    items, used, unreadable, inferred = [], [], [], []
    for line in candidates:
        m = row.match(line.text)
        quantity_known = True
        if not m:
            m = damaged.match(line.text)
            if m and not m.group(2).isdigit() and catalog.classify(m.group(1)) != "UNKNOWN_SERVICE":
                # OCR damaged the quantity ("9" read as "i)"). Rate x quantity = amount recovers it.
                rate, amount = money(m.group(3)), money(m.group(4))
                qty = amount / rate if rate else 0
                if rate and qty > 0 and abs(qty - round(qty)) < 1e-9:
                    items.append(LineItem(raw_description=redact_text(m.group(1).strip()), normalized_item=catalog.classify(m.group(1)),
                                          quantity=float(round(qty)), unit_rate=rate, amount=amount,
                                          confidence=min(line.confidence, 0.7)))
                    used.append(line)
                    inferred.append(len(items) - 1)
                    continue
            if candidates is not lines and re.search(r"\b(?:maintenance|replacement|servicing)\b", line.text, re.I):
                unreadable.append(line.text.strip())
            continue
        name, qty, rate, amount = m.groups()
        items.append(LineItem(raw_description=redact_text(name.strip()), normalized_item=catalog.classify(name),
                              quantity=float(qty), unit_rate=money(rate), amount=money(amount), confidence=line.confidence))
        used.append(line)
    return items, used, unreadable, inferred


def line_items(r: Reader, lines: list[Line], rows: list[Line], catalog: Catalog, corroboration: dict | None = None):
    """Returns (unreadable lines, warnings). A quantity recovered from rate and amount keeps full confidence only
    when an independent statement of the same count exists (description or completion notes)."""
    items, used, unreadable, inferred = parse_items(lines, rows, catalog)
    if not items:  # unfamiliar section titles: any line shaped "service  qty  rate  amount"
        items, used, unreadable, inferred = parse_items(lines, lines, catalog)
        unreadable = []
    notes = []
    for i in inferred:
        item = items[i]
        if corroboration and corroboration.get(item.normalized_item) == item.quantity:
            item.confidence = used[i].confidence
            notes.append(f"quantity_recovered_from_amount:{item.normalized_item}:corroborated")
        else:
            notes.append(f"quantity_recovered_from_amount:{item.normalized_item}:uncorroborated")
    if items:
        r.put("line_items", [i.model_dump() for i in items], used)
        r.evidence["line_items"].confidence = min(i.confidence for i in items)
    return unreadable, notes


def meta(raw: RawDocument) -> IngestionMeta:
    return IngestionMeta(
        kind=raw.kind, size_bytes=raw.size, pages=len(raw.pages), page_methods=[p.method for p in raw.pages],
        ocr_backend=raw.ocr_backend, ocr_variants=[p.variant for p in raw.pages if p.method == "ocr"],
        min_page_confidence=min((p.confidence for p in raw.pages), default=0.0),
        hidden_text_findings=[redact_text(h) for h in raw.hidden_text], elapsed_ms=raw.elapsed_ms)


def overall(r: Reader, keys: tuple[str, ...]) -> float:
    scores = [r.conf(k) for k in keys if r.conf(k) is not None]
    return round(min(scores), 3) if scores else 0.0


def common_warnings(raw: RawDocument, lines: list[Line], repairs: int) -> list[str]:
    warnings = [w for w in raw.warnings]
    if raw.hidden_text:
        warnings.append("hidden_text_removed")
    if any(INJECTION.search(line.text) for line in lines) or any(INJECTION.search(h) for h in raw.hidden_text):
        warnings.append("instruction_like_text")
    if repairs:
        warnings.append(f"ocr_identifier_repairs:{repairs}")
    return warnings


def extract_invoice(raw: RawDocument, catalog: Catalog | None = None) -> InvoiceDoc:
    catalog = catalog or get_catalog()
    lines, repairs = repair_ocr(raw.lines) if raw.method == "ocr" else (raw.lines, 0)
    r = Reader(raw, lines)
    common(r, lines, True)
    if not r.find("invoice_number", rf"\b({INV_ID})\b", normal_id):
        if not r.find("invoice_number", r"\bInvoice\s*(?:No\.?|Number|#|ID)\s*[:#]?\s*([A-Z0-9][A-Z0-9/-]{2,})", normal_id):
            for line in lines[:4]:
                parts = cells(line.text)
                last = parts[-1] if len(parts) > 1 else ""
                if re.fullmatch(r"(?=[A-Z0-9/-]*\d)[A-Z0-9][A-Z0-9/-]{2,}", last.upper()) and not re.fullmatch(WO_ID, last, re.I):
                    start = line.text.rindex(last)
                    r.put("invoice_number", normal_id(last), [line.selected(start, start + len(last))])
                    break
    if not r.find("invoice_date", rf"\b(?:Invoice\s+Date|Date\s+of\s+Invoice|Issued?)\s*:?\s*({DATE})", date_value):
        r.find("invoice_date", f"({DATE})", date_value, lines[:12])
    r.find("contract", rf"\bContract(?:\s+(?:reference|ref|number|no\.?))?\s*[:#]\s*({ID})\b", normal_id)
    r.find("total", rf"^\s*(?:Invoice\s+|Grand\s+|Amount\s+|Balance\s+)?(?:T[o0]ta[l1]|Due)(?:\s+(?:due|amount|payable))?\s*:?\s*({MONEY})\s*$", money)
    r.find("subtotal", rf"^\s*Sub[- ]?total\s*:?\s*({MONEY})\s*$", money)
    if not r.find("tax", rf"\b(?:sales\s+|vat\s+|gst\s+)?tax(?:\s*\(?[\d.]+%\)?)?\s*:?\s*({MONEY})\.?\s*$", money):
        r.find("tax", r"\b(no tax (?:was )?charged|tax[- ]exempt|zero[- ]rated)\b", lambda _: 0.0)
    r.find("terms", r"\b(?:Payment\s+)?Terms\s*:\s*((?:\d+/\d+\s+)?Net\s*\d{1,3}|Due\s+(?:on|upon)\s+Receipt)\b",
           lambda s: re.sub(r"(?i)\bnet\s*(\d)", r"Net \1", " ".join(s.lower().split())).title().replace("Upon", "on"))
    r.find("technician", r"\bTechnician\s*:\s*([A-Za-z][A-Za-z .'-]{1,40}?)(?:\s{3,}|$)", str.strip)
    bank = r.find("bank", r"\b((?:bank|banking|remittance|routing|account)\b.{0,35}\b(?:changed?|updated?|new)\b"
                          r"|(?:new|updated?|changed?)\b.{0,25}\b(?:bank|banking|routing|remittance|beneficiary)\b)", lambda _: True)
    notes_lines = section(lines, r"^\s*(?:COMPLETION\s+NOTES|WORK\s+(?:PERFORMED|COMPLETED)|SERVICE\s+NOTES)\b",
                          r"^\s*(?:BILLING\s+DETAIL|LINE\s+ITEMS|CHARGES|SERVICE\s+RECORD|SUMMARY)\b")
    notes = " ".join(re.sub(r"\s+", " ", l.text) for l in notes_lines if not HEADERS.match(l.text)).strip()
    notes = re.split(r"(?i)\b(?:site contact|please call|refer billing questions)\s*:?\s*", notes)[0].strip()
    notes = redact_text(notes)
    if notes:
        r.put("completion_notes", notes, notes_lines)
    rows = section(lines, r"^\s*(?:BILLING\s+DETAIL|LINE\s+ITEMS|CHARGES)\b", r"^\s*(?:SERVICE\s+RECORD|SUMMARY)\b")
    reading = read_quantities(notes, catalog)
    unreadable, recovered = line_items(r, lines, rows, catalog, reading["quantities"])
    items = [LineItem(**i) for i in r.value("line_items", [])]
    flags = list(reading["flags"]) + [f"unreadable billing line: {u}" for u in unreadable]
    block = " ".join(l.text for l in lines)
    amendment = bool(re.search(r"(?<!\bno )(?<!\bnot )(?<!without )\bamendment\b[^.]{0,30}\battached\b", block, re.I)) and \
        not re.search(r"\bno\b[^.]{0,20}\bamendment\b[^.]{0,20}\battached\b", block, re.I)
    bill_to = None
    for i, line in enumerate(lines[:30]):
        if re.search(r"\bBILL\s+TO\b", line.text, re.I) and i + 1 < len(lines):
            bill_to = (cells(lines[i + 1].text) or [None])[0]
            break
    warnings = common_warnings(raw, lines, repairs) + recovered
    for label, key in (("invoice_number", "invoice_number"), ("invoice_date", "invoice_date"), ("wo_reference", "wo"),
                       ("total_amount", "total"), ("vendor_id", "vendor_id"), ("line_items", "line_items")):
        if key not in r.evidence:
            warnings.append(f"missing:{label}")
    if r.conf("total") is not None and r.conf("total") < 0.6:
        warnings.append("low_confidence:total_amount")
    summary = "; ".join(f"{n} {catalog.labels.get(k, k)}" for k, n in sorted(reading["quantities"].items()))
    references = {normal_id(m.group(0)) for l in lines for m in re.finditer(WO_ID, l.text, re.I)}
    if len(references) > 1:
        warnings.append("multiple_work_order_references:" + ",".join(sorted(references)))
    doc = InvoiceDoc(
        invoice_number=r.value("invoice_number"), invoice_date=r.value("invoice_date"), wo_reference=r.value("wo"),
        bill_to=bill_to, issued_by_name=r.value("vendor_name"), issued_by_vendor_id=r.value("vendor_id"),
        branch_location=r.value("site"), field_ticket=r.value("field_ticket"), payment_terms=r.value("terms"),
        currency=r.value("currency", "USD"), completion_notes=notes, consolidated_work_summary=summary,
        line_items=items,
        subtotal=r.value("subtotal") if r.value("subtotal") is not None else (round(sum(i.amount or 0 for i in items), 2) if items else None),
        tax_amount=r.value("tax"), total_amount=r.value("total"), technician=r.value("technician"),
        bank_detail_change_flag=bool(bank), amendment_attached=amendment,
        raw_text_redacted=redact_text(raw.text)[:20000], extraction_method=r.method,
        overall_confidence=overall(r, ("invoice_number", "invoice_date", "wo", "total", "line_items")),
        sha256=raw.sha256, warnings=list(dict.fromkeys(warnings)), field_evidence=r.evidence,
        reported_quantities={k: float(v) for k, v in reading["quantities"].items()}, quantity_flags=flags,
        no_work_stated=reading["no_work"], conflicting_quantities=reading["conflict"], ingestion=meta(raw))
    return doc


def extract_work_order(raw: RawDocument, catalog: Catalog | None = None) -> WorkOrderDoc:
    catalog = catalog or get_catalog()
    lines, repairs = repair_ocr(raw.lines) if raw.method == "ocr" else (raw.lines, 0)
    r = Reader(raw, lines)
    common(r, lines, False)
    r.find("date", f"({DATE})", date_value, lines[:12])
    r.find("estimate", rf"^\s*(?:Authorized\s+(?:estimate|amount|limit)|Not[- ]to[- ]exceed|NTE|Approved\s+(?:limit|amount))\s*:?\s*({MONEY})", money)
    r.find("coordinator", r"\bCoordinator\s*:\s*([A-Za-z][A-Za-z .'-]{1,40}?)(?:\s{3,}|$)", str.strip)
    desc_lines = section(lines, r"^\s*(?:WORK\s+DESCRIPTION|SCOPE\s+OF\s+WORK)\b",
                         r"^\s*(?:AUTHORIZED\s+SERVICE\s+SCOPE|SERVICE\s+SCOPE|SITE\s+INSTRUCTIONS)\b")
    description = " ".join(re.sub(r"\s+", " ", l.text) for l in desc_lines if not HEADERS.match(l.text)).strip()
    description = redact_text(re.split(r"(?i)\b(?:site contact|please call)\s*:?\s*", description)[0].strip())
    if description:
        r.put("description", description, desc_lines)
    instr_lines = section(lines, r"^\s*SITE\s+INSTRUCTIONS\b", r"^\s*(?:Dispatch record|SYNTHETIC)\b")
    instructions = redact_text(" ".join(re.sub(r"\s+", " ", l.text) for l in instr_lines).strip())
    rows = section(lines, r"^\s*(?:AUTHORIZED\s+SERVICE\s+SCOPE|SERVICE\s+SCOPE)\b", r"^\s*SITE\s+INSTRUCTIONS\b")
    requested = read_quantities(description, catalog)["quantities"] if description else {}
    _, recovered = line_items(r, lines, rows, catalog, requested)
    items = [LineItem(**i) for i in r.value("line_items", [])]
    warnings = common_warnings(raw, lines, repairs) + recovered
    number = r.value("wo")
    if not number:
        number = "UNREADABLE-" + raw.sha256[:8].upper()
        warnings.append("missing:wo_number")
    for label, key in (("authorized_estimate", "estimate"), ("line_items", "line_items"), ("vendor_id", "vendor_id")):
        if key not in r.evidence:
            warnings.append(f"missing:{label}")
    requester = None
    for i, line in enumerate(lines[:30]):
        if re.search(r"\bREQUESTED\s+BY\b", line.text, re.I) and i + 1 < len(lines):
            requester = (cells(lines[i + 1].text) or [None])[0]
            break
    return WorkOrderDoc(
        wo_number=number, description=description, requester=requester, assigned_vendor_name=r.value("vendor_name"),
        assigned_vendor_id=r.value("vendor_id"), branch_location=r.value("site"), wo_date=r.value("date"),
        field_ticket=r.value("field_ticket"), coordinator=r.value("coordinator"), currency=r.value("currency", "USD"),
        authorized_estimate=r.value("estimate"), line_items=items, site_instructions=instructions or None,
        raw_text_redacted=redact_text(raw.text)[:20000], extraction_method=r.method,
        overall_confidence=overall(r, ("wo", "estimate", "line_items")), sha256=raw.sha256,
        warnings=list(dict.fromkeys(warnings)), field_evidence=r.evidence,
        description_quantities={k: float(v) for k, v in requested.items()}, ingestion=meta(raw))
