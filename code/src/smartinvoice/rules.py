"""Evidence checks and the only route from intake to a payment decision."""
from difflib import SequenceMatcher
from pathlib import Path
import json
import re

from .extract import scope, value

REFERENCE = json.loads(Path(__file__).with_name("reference.json").read_text(encoding="utf-8"))
LABELS = {"box_maintenance": "SD box maintenance", "lock_replacement": "lock replacement",
          "lock_inspection": "lock inspection", None: "unrecognized service"}
NEED = "Need Review"
DISPUTE = "Dispute"
UNDONE = "Work not done"
AUTH = "Authorised"


def compact(text):
    return re.sub(r"[^A-Z0-9]", "", (text or "").upper())


def near(first, second):
    a, b = compact(first), compact(second)
    if min(len(a), len(b)) < 8 or a[:3] != b[:3] or abs(len(a) - len(b)) > 1:
        return False
    return SequenceMatcher(None, a, b, autojunk=False).ratio() >= 0.87


def duplicate_reason(invoice, prior, wo_number):
    invoice_id = value(invoice, "invoiceNumber")
    supplier = value(invoice, "supplierId")
    amount = value(invoice, "amount")
    for previous in prior:
        if previous.get("digest") == invoice["digest"]:
            return "An identical document was already received."
        if not supplier or previous.get("supplierId") != supplier:
            continue
        if invoice_id and compact(invoice_id) == compact(previous.get("invoiceNumber")):
            return "This supplier has already used the invoice number."
        if wo_number and wo_number == previous.get("workOrderNumber"):
            return "This supplier has already billed the linked work order."
        if invoice_id and amount and amount == previous.get("amountCents") and near(
            invoice_id, previous.get("invoiceNumber")
        ):
            return "A similar invoice number from this supplier has the same amount."
    if re.search(r"\b(?:invoice number|invoice reference).{0,40}\b(?:already|prior submission|previously used)\b",
                 value(invoice, "completionNotes", ""), re.I):
        return "The completion notes signal prior use of this invoice number."
    return None


def validate(invoice, order, expected_wo, previous):
    checks = []
    def check(code, status, reason, fields=(), classification=NEED, owner="finance"):
        sources = []
        for record, name in fields:
            for evidence in record.get("fields", {}).get(name, {}).get("source", []):
                if len(sources) < 7:
                    sources.append({"document": "invoice" if record is invoice else "work order", **evidence})
        checks.append({"code": code, "status": status, "reason": reason, "evidence": sources,
                       "classification": classification if status != "PASS" else None, "owner": owner})

    supplier, contract, approval = (REFERENCE[k] for k in ("supplier", "contract", "approval"))
    invoice_number = value(invoice, "invoiceNumber")
    wo_number = value(invoice, "workOrderNumber")
    notes = value(invoice, "completionNotes", "")
    invoice_items = value(invoice, "lineItems", [])
    order_items = value(order, "lineItems", [])
    amount = value(invoice, "amount")
    gross = value(order, "amount")
    invoice_date = value(invoice, "invoiceDate")
    order_date = value(order, "orderDate")
    service_date = value(invoice, "serviceDate")
    tax = value(invoice, "tax")
    pay_terms = value(invoice, "paymentTerms")
    linked = value(order, "workOrderNumber")
    expected_ticket = value(order, "fieldTicket")
    ticket = value(invoice, "fieldTicket")
    field_names = {
        "invoiceNumber": "invoice number", "invoiceDate": "invoice date", "supplierId": "supplier ID",
        "supplierName": "supplier name", "workOrderNumber": "work-order reference", "amount": "invoice total",
        "currency": "currency", "site": "service location", "tax": "tax treatment", "paymentTerms": "payment terms",
        "fieldTicket": "field ticket",
    }
    missing = [label for key, label in field_names.items() if value(invoice, key) is None]
    issue = invoice.get("issue")
    check("mandatory_fields", "REVIEW" if missing or issue else "PASS",
          issue or ("Missing " + ", ".join(missing) + "." if missing else "Mandatory invoice fields are present."),
          [(invoice, k) for k in field_names], owner="vendor")

    injection = invoice["injection"] or order.get("injection", False)
    check("document_instructions", "REVIEW" if injection else "PASS",
          "Document text contains an instruction-like phrase. Review the original document."
          if injection else "Document content was handled as evidence. Application policy controlled every action.")

    duplicate = duplicate_reason(invoice, REFERENCE["history"] + previous, wo_number)
    check("duplicate", "REVIEW" if duplicate else "PASS", duplicate or "No exact, repeated-work-order, or near-duplicate match.",
          [(invoice, "invoiceNumber"), (invoice, "workOrderNumber"), (invoice, "amount")])

    bank_change = value(invoice, "bankDetailsChanged", False)
    check("bank_details", "REVIEW" if bank_change else "PASS",
          "Possible change to bank or remittance details. Verify through the supplier master process."
          if bank_change else "No bank-detail change indicator was detected.",
          [(invoice, "bankDetailsChanged")], owner="supplier")

    wrong_link = wo_number and expected_wo and wo_number != expected_wo
    conflicting_links = len(invoice["references"]) > 1
    if wrong_link or conflicting_links:
        check("work_order", "FAIL",
              "The invoice references conflict with the linked work order." if conflicting_links
              else f"Invoice cites {wo_number}; linked work order is {expected_wo}.",
              [(invoice, "workOrderNumber"), (order, "workOrderNumber")], DISPUTE, "facilities")
    elif not linked or not wo_number or order.get("issue"):
        check("work_order", "REVIEW", "A readable work order and matching invoice reference are required.",
              [(invoice, "workOrderNumber")], owner="facilities")
    else:
        check("work_order", "PASS", f"Linked work order {linked} retrieved from the local register.",
              [(invoice, "workOrderNumber"), (order, "workOrderNumber")])

    supplier_id = value(invoice, "supplierId")
    supplier_name = value(invoice, "supplierName")
    order_vendor = value(order, "supplierId")
    known_vendor = supplier_id == supplier["id"] and compact(supplier_name) == compact(supplier["name"])
    if supplier_id and supplier_name and (not known_vendor or (order_vendor and order_vendor != supplier_id)):
        check("supplier", "FAIL", "Supplier ID or name does not agree with the supplier master or work order.",
              [(invoice, "supplierId"), (invoice, "supplierName"), (order, "supplierId")], DISPUTE, "supplier")
    else:
        ok = known_vendor and order_vendor == supplier_id and supplier["active"]
        check("supplier", "PASS" if ok else "REVIEW", "Active supplier matches invoice and work order."
              if ok else "Supplier identity could not be verified.", [(invoice, "supplierId")], owner="supplier")

    site, order_site = value(invoice, "site"), value(order, "site")
    if site and order_site:
        ok = compact(site) == compact(order_site)
        check("location", "PASS" if ok else "FAIL", "Invoice and work-order locations match."
              if ok else f"Invoice location {site} differs from the work-order location {order_site}.",
              [(invoice, "site"), (order, "site")], DISPUTE, "facilities")
    else:
        check("location", "REVIEW", "Service location could not be verified.", [(invoice, "site")], owner="facilities")

    matches_ticket = bool(ticket and expected_ticket and ticket == expected_ticket)
    check("field_ticket", "PASS" if matches_ticket else "REVIEW",
          f"Invoice field ticket {ticket} matches the work-order dispatch record." if matches_ticket
          else "The service record is missing or its field ticket differs from the work-order dispatch record.",
          [(invoice, "fieldTicket"), (order, "fieldTicket")], owner="facilities")

    expected = {item["asset"]: item["quantity"] for item in order_items if item["asset"] and item["quantity"] > 0}
    logged, conflicting, no_work, uncertain = scope(notes)
    positive = {k: n for k, n in logged.items() if n > 0}
    billed = {item["asset"]: item["quantity"] for item in invoice_items if item["quantity"] > 0}
    scope_evidence = [(invoice, "completionNotes"), (invoice, "lineItems"), (order, "description"), (order, "lineItems")]
    if not expected:
        check("completed_scope", "REVIEW", "The work order's authorized service scope could not be read.",
              scope_evidence, owner="facilities")
    elif not notes:
        check("completed_scope", "REVIEW", "Completion notes are missing or unreadable.", scope_evidence, owner="vendor")
    elif conflicting or (no_work and positive):
        check("completed_scope", "REVIEW", "Completion notes contain conflicting statements or quantities.",
              scope_evidence, owner="vendor")
    elif uncertain:
        check("completed_scope", "REVIEW", "Completion language is approximate or ambiguous. Obtain a verified count.",
              scope_evidence, owner="facilities")
    elif no_work or not positive:
        check("completed_scope", "FAIL", "The notes report no completed work." if no_work or logged
              else "The completion notes state no count of completed maintenance.",
              scope_evidence, UNDONE, "vendor")
    elif positive != expected:
        describe = lambda items: ", ".join(f"{n} {LABELS[k]}" for k, n in sorted(items.items()))
        check("completed_scope", "FAIL", f"Work order requests {describe(expected)}. Notes report {describe(positive)}.",
              scope_evidence, DISPUTE, "facilities")
    elif billed != expected:
        check("completed_scope", "FAIL", "Billed services or quantities differ from the verified completion and work order.",
              scope_evidence, DISPUTE, "facilities")
    else:
        check("completed_scope", "PASS", "Completion notes, billed lines and authorized work-order scope agree.",
              scope_evidence)

    currencies_ok = value(invoice, "currency") == value(order, "currency") == contract["currency"]
    reference = value(invoice, "contractReference")
    effective_date = service_date or invoice_date
    dates_ok = bool(effective_date and order_date and invoice_date and
                    contract["validFrom"] <= effective_date <= contract["validThrough"] and
                    order_date <= effective_date <= invoice_date)
    contract_ok = (known_vendor and supplier_id == contract["supplierId"] and currencies_ok and dates_ok
                   and pay_terms == contract["paymentTerms"] and reference in (None, contract["id"]))
    check("contract", "PASS" if contract_ok else "REVIEW",
          f"{contract['id']} is valid for the supplier, currency, date and terms."
          + (" Invoice date used as a disclosed service-date proxy." if not service_date else "")
          if contract_ok else "Contract reference, date, supplier, currency, or payment terms could not be verified.",
          [(invoice, "contractReference"), (invoice, "currency"), (invoice, "invoiceDate"), (invoice, "paymentTerms")],
          owner="finance")

    known_lines = all(item["asset"] in contract["rates"] for item in invoice_items)
    distinct = len({item["asset"] for item in invoice_items}) == len(invoice_items)
    rate_errors = [item for item in invoice_items if item["asset"] in contract["rates"]
                   and abs(item["unitPriceCents"] - contract["rates"][item["asset"]]) > contract["priceVarianceCents"]]
    bad_line = any(item["quantity"] * item["unitPriceCents"] != item["amountCents"] for item in invoice_items)
    subtotal = sum(item["amountCents"] for item in invoice_items)
    incomplete_price = not invoice_items or not order_items or invoice["unreadableItems"] or amount is None or gross is None
    if incomplete_price:
        check("price_and_totals", "REVIEW", "Invoice lines, total, or the approved work-order limit could not be read.",
              [(invoice, "lineItems"), (invoice, "amount"), (order, "amount")], owner="vendor")
    else:
        errors = []
        if not known_lines or not distinct:
            errors.append("unknown or duplicated service lines")
        if rate_errors:
            errors.append("unit rates outside the contract")
        if bad_line or (tax is not None and amount != subtotal + tax):
            errors.append("invoice arithmetic does not reconcile")
        if amount > gross:
            errors.append("total exceeds approved work-order limit")
        if amount <= 0:
            errors.append("invoice total is zero or negative")
        check("price_and_totals", "FAIL" if errors else "PASS",
              "Invoice exceptions include " + ", ".join(errors) + "." if errors else "Line arithmetic, contract rates and work-order limit match.",
              [(invoice, "lineItems"), (invoice, "amount"), (order, "amount")], DISPUTE)

    tax_ok = tax == contract["taxCents"]
    check("tax", "PASS" if tax_ok else "REVIEW", "Explicit zero-tax treatment matches the synthetic rate card."
          if tax_ok else "Tax is missing or unsupported by the synthetic contract.", [(invoice, "tax")])

    within_limit = amount is not None and 0 < amount <= approval["autoLimitCents"]
    check("approval_limit", "PASS" if within_limit else "REVIEW",
          "Invoice falls within the synthetic automatic approval limit." if within_limit
          else f"Amount is unavailable, nonpositive, or above the USD {approval['autoLimitCents']/100:,.2f} approval limit.",
          [(invoice, "amount")])

    critical = [(invoice, k) for k in field_names if k in invoice["fields"]]
    critical += [(invoice, k) for k in ("completionNotes", "lineItems") if k in invoice["fields"]]
    critical += [(order, k) for k in ("workOrderNumber", "supplierId", "site", "lineItems", "amount", "fieldTicket")
                 if k in order.get("fields", {})]
    confidence = min((record["fields"][name]["confidence"] for record, name in critical), default=0.0)
    threshold = approval["minimumConfidence"]
    low = [(record, name) for record, name in critical if record["fields"][name]["confidence"] < threshold]
    check("confidence", "REVIEW" if confidence < threshold else "PASS",
          f"Lowest available critical-field confidence {confidence:.0%}; policy threshold {threshold:.0%}.", low)

    failed = [entry for entry in checks if entry["status"] != "PASS"]
    mandatory_hold = issue or injection or duplicate or bank_change or (order.get("issue") and not wrong_link and not conflicting_links)
    priority = next((x for x in failed if x["code"] == "completed_scope" and x["classification"] == UNDONE), None)
    priority = priority or next((x for x in failed if x["classification"] == DISPUTE), None)
    reliable_mismatch = priority and all(ev["confidence"] >= threshold for ev in priority["evidence"])
    classification = AUTH if not failed else NEED if mandatory_hold or not reliable_mismatch else priority["classification"]
    if failed:
        ordered = [x for x in failed if x["code"] in {"mandatory_fields", "document_instructions", "duplicate", "bank_details"}]
        if priority and priority not in ordered:
            ordered.append(priority)
        ordered.extend(x for x in failed if x not in ordered)
        rationale = " ".join(entry["reason"] for entry in ordered[:3])
        owner = ordered[0]["owner"]
    else:
        rationale = "Requested, completed and billed scope match. Supplier, contract, rates, tax, duplicate and approval checks passed."
        owner = None
    return {"classification": classification, "rationale": rationale, "confidence": confidence, "checks": checks,
            "owner": owner, "linkedWorkOrder": linked or expected_wo, "invoiceNumber": invoice_number}
