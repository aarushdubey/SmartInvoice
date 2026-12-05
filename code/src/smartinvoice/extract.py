"""Extract canonical fields and interpret maintenance scope with a local vocabulary."""
from dataclasses import replace
from datetime import date
from decimal import Decimal, InvalidOperation
import re

from .documents import INJECTION, redact

ID = r"[A-Z0-9]+(?:[-_][A-Z0-9]+)+"
WO_ID = r"WO\s*[-–—]\s*[A-Z0-9]+(?:\s*[-–—]\s*[A-Z0-9]+)*"
INV_ID = r"INV\s*[-–—]\s*[A-Z0-9]+(?:\s*[-–—]\s*[A-Z0-9]+)*"
MONTHS = "jan feb mar apr may jun jul aug sep oct nov dec".split()
DATE = r"\b(?:\d{4}-\d{2}-\d{2}|(?:Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)[a-z]*\.?\s+\d{1,2},?\s+\d{4})\b"
MONEY = r"\$?\s*-?\d[\d,]*[.]\d{2}"
WHOLE = r"[0-9]+"
COUNT_WORDS = {
    "zero": 0, "one": 1, "two": 2, "three": 3, "four": 4, "five": 5, "six": 6, "seven": 7,
    "eight": 8, "nine": 9, "ten": 10, "eleven": 11, "twelve": 12, "thirteen": 13,
    "fourteen": 14, "fifteen": 15, "sixteen": 16, "seventeen": 17, "eighteen": 18,
    "nineteen": 19, "twenty": 20, "thirty": 30, "forty": 40, "fifty": 50,
    "sixty": 60, "seventy": 70, "eighty": 80, "ninety": 90, "dozen": 12, "none": 0,
}
COUNT = r"(?:[0-9]+|" + "|".join(sorted(COUNT_WORDS, key=len, reverse=True)) + r"|no)"
UNIT = r"(?:safe\s+dep[o0]sit\s+|s[ .]*d[ .]+\s*|deposit\s+)?(?:box(?:es|s)?|b[o0]x(?:es)?)|(?:dual[\s-]+custody\s+)?l[o0]cks?"
NO_WORK = re.compile(
    r"\b(?:no (?:work|maintenance|service|repairs?) (?:was |were )?(?:done|performed|completed|carried out)"
    r"|(?:work|service|maintenance) (?:was |were )?not (?:done|performed|completed)"
    r"|(?:unable|could not|did not|failed) to (?:perform|complete|access)"
    r"|(?:all )?work (?:deferred|cancelled|canceled)|visit (?:cancelled|canceled))\b", re.I
)
UNCERTAIN = re.compile(
    r"\b(?:unclear|uncertain|ambiguous|pending (?:confirmation|verification)|unable to (?:confirm|verify)"
    r"|approximately|several|various|some|about \d+|as needed|not sure|might have"
    r"|unknown (?:number|count)|may (?:instead have|belong|have)|(?:another|wrong) branch"
    r"|scheduled to|will (?:complete|replace|maintain|service)|pending (?:service|replacement|maintenance))\b", re.I
)

def money(text):
    return int(Decimal(text.replace("$", "").replace(",", "").replace(" ", "")) * 100)


def normal_id(text):
    return re.sub(r"\s+", "", text.upper().replace("–", "-").replace("—", "-"))


def date_value(text):
    if text[:4].isdigit():
        return date.fromisoformat(text).isoformat()
    name, day, year = text.replace(",", " ").replace(".", "").split()
    return date(int(year), MONTHS.index(name[:3].lower()) + 1, int(day)).isoformat()


def asset(text):
    if re.search(r"b[o0]x", text, re.I):
        return "box_maintenance"
    if re.search(r"l[o0]ck", text, re.I):
        return "lock_replacement"
    return None


def section(lines, start, end, *, inline=False):
    active = False
    result = []
    for line in lines:
        heading = re.search(start, line.text, re.I)
        if heading:
            active = True
            if inline:
                text = line.text[heading.end():].lstrip(" :–—-")
                if text:
                    evidence = line.selected(len(line.text) - len(text), len(line.text))
                    result.append(replace(evidence, text=text, tokens=()))
        elif active:
            if re.search(end, line.text, re.I):
                break
            result.append(line)
    return result


def extract(doc, invoice=True):
    fields = {}
    lines = doc.lines
    def put(key, value, evidence):
        if value is not None and evidence:
            fields[key] = {"value": value, "confidence": min(l.confidence for l in evidence),
                           "source": [l.evidence() for l in evidence[:6]]}

    def find(key, pattern, transform=str, subset=None):
        for line in (lines if subset is None else subset):
            match = re.search(pattern, line.text, re.I)
            if match:
                try:
                    put(key, transform(match.group(1)), [line.selected(*match.span(1))])
                except (ValueError, InvalidOperation):
                    continue
                return

    if invoice:
        find("invoiceNumber", rf"\b({INV_ID})\b", normal_id)
        find("workOrderNumber", rf"\b({WO_ID})\b", normal_id)
        find("invoiceDate", rf"\bInvoice\s+Date\s*:?\s*({DATE})", date_value)
        if "invoiceDate" not in fields:
            find("invoiceDate", f"({DATE})", date_value, lines[:12])
    else:
        find("workOrderNumber", rf"\b({WO_ID})\b", normal_id)
        find("orderDate", f"({DATE})", date_value, lines[:12])

    find("supplierId", r"\bVendor\s+(V\s*[-–—]\s*\d+)\b", normal_id)
    find("supplierName", r"\b([A-Za-z0-9][A-Za-z0-9 &.,'-]{1,70}?)\s*[|¦I]\s*Vendor\s+V\s*[-–—]\s*\d+",
         lambda s: s.split("   ")[-1].strip())
    find("site", r"\b([A-Za-z ]+\bBranch\s*(?:[-–—]\s*)?(?:Main Vault|Vault|Secure Room))\b",
         lambda s: s.strip())
    find("fieldTicket", r"\b(FT\s*[-–—]\s*[A-Z0-9]+\s*[-–—]\s*[A-Z0-9]+)\b", normal_id)
    find("currency", r"(?:BILLING DETAIL|AUTHORIZED SERVICE SCOPE)\s*\(([A-Z]{3})\)", str.upper)
    find("contractReference", rf"\bContract(?: reference| ref| number)?\s*:\s*({ID})\b", normal_id)

    if invoice:
        find("amount", rf"^\s*(?:Invoice\s+|Grand\s+|Amount\s+due\s+)?T[o0]ta[l1]\s*:?\s*({MONEY})\s*$", money)
        find("tax", rf"\b(?:sales\s+)?tax\s*:?\s*({MONEY})\s*$", money)
        if "tax" not in fields:
            find("tax", r"\b(no tax (?:was )?charged|tax exempt)\b", lambda _: 0)
        find("paymentTerms", r"\bTerms\s*:\s*(Net\s+\d{1,3}|Due on Receipt)\b",
             lambda s: " ".join(s.lower().split()).title())
        find("serviceDate", rf"\bService date\s*:\s*({DATE})", date_value)
        find("bankDetailsChanged",
             r"\b((?:bank|banking|remittance|routing|account)\b.{0,35}\b(?:changed?|updated?|new)\b"
             r"|(?:new|updated?|changed?)\b.{0,25}\b(?:bank|banking|routing|remittance|beneficiary)\b)",
             lambda _: True)
        text_lines = section(lines, r"^\s*COMPLETION\s+NOTES\b", r"^\s*(?:BILLING\s+DETAIL|SERVICE\s+RECORD)\b",
                             inline=True)
        text_key = "completionNotes"
        rows = section(lines, r"^\s*BILLING\s+DETAIL\b", r"^\s*SERVICE\s+RECORD\b")
    else:
        find("amount", rf"^\s*Authorized\s+estimate\s*:?\s*({MONEY})", money)
        text_lines = section(lines, r"^\s*WORK\s+DESCRIPTION\b", r"^\s*AUTHORIZED\s+SERVICE\s+SCOPE\b", inline=True)
        text_key = "description"
        rows = section(lines, r"^\s*AUTHORIZED\s+SERVICE\s+SCOPE\b", r"^\s*SITE\s+INSTRUCTIONS\b")

    description = " ".join(re.sub(r"\s+", " ", l.text) for l in text_lines).strip()
    description = re.split(r"(?i)\b(?:site contact|please call|refer billing questions)\s*:?\s*", description)[0].strip()
    if description:
        put(text_key, redact(description), text_lines)

    items = []
    item_lines = []
    unreadable_items = []
    row_pattern = re.compile(rf"^(.+?)\s+({WHOLE})\s+({MONEY})\s+({MONEY})\s*$")
    for line in rows:
        match = row_pattern.match(line.text)
        if not match:
            if re.search(r"\b(?:maintenance|replacement|servicing)\b", line.text, re.I):
                unreadable_items.append(line.evidence())
            continue
        name, count, rate, amount = match.groups()
        items.append({"description": redact(name.strip()), "asset": asset(name),
                      "quantity": int(count), "unitPriceCents": money(rate),
                      "amountCents": money(amount), "source": line.evidence()})
        item_lines.append(line)
    if items:
        put("lineItems", items, item_lines)

    references = list(dict.fromkeys(
        normal_id(m.group(0)) for line in lines for m in re.finditer(WO_ID, line.text, re.I)
    ))
    return {"fields": fields, "digest": doc.digest, "methods": list(dict.fromkeys(doc.methods)),
            "issue": doc.issue, "injection": any(INJECTION.search(l.text) for l in lines),
            "unreadableItems": unreadable_items, "references": references}


def value(record, name, default=None):
    return record.get("fields", {}).get(name, {}).get("value", default)


def quantity(word):
    if word.isdigit():
        return int(word)
    if word == "no":
        return 0
    return sum(COUNT_WORDS[part] for part in re.split(r"[- ]", word) if part in COUNT_WORDS)


def scope(notes):
    """Map quantities to maintenance vs replacement, preserving uncertainty."""
    text = notes.lower().replace("–", "-")
    result = {}
    conflict = False
    unverified_action = False
    pattern = re.compile(
        rf"\b(?P<count>(?:twenty|thirty|forty|fifty|sixty|seventy|eighty|ninety)[ -](?:one|two|three|four|five|six|seven|eight|nine)|{COUNT})"
        rf"\s+(?:of\s+the\s+{COUNT}\s+(?:specified\s+)?|additional\s+|specified\s+)?(?P<asset>{UNIT})\b"
    )
    for match in pattern.finditer(text):
        kind = asset(match["asset"])
        before = text[max(0, match.start() - 58): match.start()]
        after = text[match.end():match.end() + 35]
        recent = re.split(r"[.;]|\b(?:and|but)\b", before)[-1]
        if kind == "lock_replacement":
            if re.search(r"\b(?:inspect\w*|test\w*|check\w*|servic\w*|maintain\w*)\s*$", recent):
                kind = "lock_inspection"
            if match["count"] == "no" and re.match(r"\s+(?:were\s+)?replac", after):
                kind = "lock_replacement"
        count = quantity(match["count"])
        if count > 0:
            verbs = {
                "box_maintenance": r"servic(?:ed|ing)|maintain(?:ed|ing)|complet(?:ed|ing)|cleaned|repaired",
                "lock_replacement": r"replaced|replacement (?:completed|performed)|installed|swapped",
                "lock_inspection": r"inspected|tested|checked|serviced|maintained",
            }[kind]
            context = recent + " " + after.split(".")[0].split(";")[0]
            verified = re.search(rf"\b(?:{verbs})\b", context)
            if not verified:
                unverified_action = True
        if kind in result and result[kind] != count:
            conflict = True
        result[kind] = count
    return result, conflict, bool(NO_WORK.search(text)), unverified_action or bool(UNCERTAIN.search(text))
