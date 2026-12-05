"""Outputs: payment request (exact template shape), mock SAP + mailbox, outcome.xlsx."""
from __future__ import annotations

import json
import sqlite3
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterable

from openpyxl import Workbook
from openpyxl.styles import Alignment, Font

from ..db import next_payment_request_id
from ..models import (CaseResult, Classification, InvoiceDoc, PaymentInvoiceRef, PaymentMethodDetails,
                      PaymentRequest, PaymentVendorRef, PaymentWorkOrderRef, WorkOrderDoc)

OUTCOME_COLUMNS = ["WO#", "Description", "Completion Notes", "Classification",
                   "Classification rationale", "Payment Request(JSON)"]


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def supplier(conn: sqlite3.Connection, vendor_id: str | None) -> dict | None:
    if not vendor_id:
        return None
    row = conn.execute("SELECT * FROM suppliers WHERE vendor_id = ?", (vendor_id,)).fetchone()
    return dict(row) if row else None


def contract_rates(conn: sqlite3.Connection, vendor_id: str | None, on_date: str | None) -> dict[str, float]:
    """Agreed unit rates for the vendor's contract valid on the work-order date."""
    if not vendor_id:
        return {}
    rows = conn.execute(
        """SELECT r.normalized_item, r.unit_rate FROM rate_card_items r
           JOIN contracts c ON c.contract_id = r.contract_id
           WHERE c.vendor_id = ? AND (? IS NULL OR (c.valid_from <= ? AND c.valid_to >= ?))""",
        (vendor_id, on_date, on_date, on_date)).fetchall()
    return {r["normalized_item"]: float(r["unit_rate"]) for r in rows}


def build_payment_request(conn: sqlite3.Connection, wo: WorkOrderDoc, inv: InvoiceDoc) -> PaymentRequest:
    sup = supplier(conn, inv.issued_by_vendor_id or wo.assigned_vendor_id)
    amount = inv.total_amount or sum(i.amount or 0 for i in inv.line_items)
    return PaymentRequest(
        paymentRequestId=next_payment_request_id(conn, wo.wo_number, inv.invoice_number or "NO-INVOICE"),
        currency=inv.currency or "USD",
        invoice=PaymentInvoiceRef(invoiceNumber=inv.invoice_number or "", invoiceDate=inv.invoice_date or "",
                                  amount=amount),
        workOrder=PaymentWorkOrderRef(workOrderNumber=wo.wo_number, description=wo.description),
        vendor=PaymentVendorRef(
            vendorId=sup["sap_vendor_id"] if sup else (inv.issued_by_vendor_id or wo.assigned_vendor_id or ""),
            vendorName=sup["vendor_name"] if sup else (inv.issued_by_name or wo.assigned_vendor_name or "")),
        payment=PaymentMethodDetails(paymentMethod=sup["payment_method"] if sup else "BANK_TRANSFER",
                                     paymentAmount=amount),
    )


def submit_to_sap(conn: sqlite3.Connection, case: CaseResult) -> None:
    """Mock SAP: store the payment request exactly as it would be posted."""
    pr = case.payment_request
    conn.execute(
        """INSERT INTO mock_sap_requests (payment_request_id, case_id, payload_json, status, submitted_at)
           VALUES (?, ?, ?, 'SUBMITTED', ?)
           ON CONFLICT(payment_request_id) DO UPDATE SET payload_json = excluded.payload_json""",
        (pr.paymentRequestId, case.case_id, pr.model_dump_json(), _now()))
    conn.commit()


EXCEPTION_ROUTE = {
    Classification.WORK_NOT_DONE: "FACILITIES_COORDINATOR",
    Classification.DISPUTE: "VENDOR_BILLING",
    Classification.NEED_REVIEW: "AP_SUPERVISOR",
}


def send_exception_email(conn: sqlite3.Connection, case: CaseResult) -> None:
    """Mock mailbox: one email per exception, to the right contact, with the reason (no real sending)."""
    role = EXCEPTION_ROUTE.get(case.classification)
    if not role:
        return
    contact = conn.execute("SELECT * FROM contact_directory WHERE role_key = ?", (role,)).fetchone()
    if not contact:
        return
    conn.execute("DELETE FROM mock_mailbox WHERE case_id = ?", (case.case_id,))
    conn.execute(
        """INSERT INTO mock_mailbox (email_id, case_id, recipient_role, recipient_email, subject, body, sent_at)
           VALUES (?, ?, ?, ?, ?, ?, ?)""",
        (f"MAIL-{uuid.uuid4().hex[:10]}", case.case_id, role, contact["email"],
         f"[{case.classification.value}] {case.wo_number} / {case.invoice_number or 'no invoice no.'}",
         f"Hello {contact['contact_name']},\n\nInvoice {case.invoice_number} for work order {case.wo_number} "
         f"was classified '{case.classification.value}'.\nReason: {case.rationale}\n\n"
         f"Please review it in SmartInvoice AI (case {case.case_id}).\n", _now()))
    conn.commit()


def export_outcome_xlsx(cases: Iterable[CaseResult], path: str | Path) -> Path:
    wb = Workbook()
    ws = wb.active
    ws.title = "Classification"
    ws.append(OUTCOME_COLUMNS)
    for cell in ws[1]:
        cell.font = Font(bold=True)
    for c in sorted(cases, key=lambda c: c.wo_number):
        ws.append([c.wo_number, c.work_order.description, c.invoice.completion_notes, c.classification.value,
                   c.rationale,
                   json.dumps(c.payment_request.model_dump(), indent=2) if c.payment_request else ""])
    for col, width in zip("ABCDEF", (12, 50, 60, 16, 60, 50)):
        ws.column_dimensions[col].width = width
    for row in ws.iter_rows(min_row=2):
        for cell in row:
            cell.alignment = Alignment(wrap_text=True, vertical="top")
    path = Path(path)
    wb.save(path)
    return path
