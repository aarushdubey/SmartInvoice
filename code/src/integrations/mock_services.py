"""Mock SAP payment-request endpoint and Mock Mailbox exception notification service."""

from __future__ import annotations

import json
import sqlite3
import uuid
from datetime import datetime, timezone
from typing import Any, Optional

from ..db import append_audit_log
from ..models import CaseResult, Classification, RuleVerdict


def submit_mock_sap_payment(conn: sqlite3.Connection, case: CaseResult) -> dict[str, Any]:
    """
    Idempotently record a payment-request artifact in mock_sap_requests.
    Strictly refuses non-Authorised cases (never executes real payments).
    """
    if case.classification != Classification.AUTHORISED or case.payment_request is None:
        raise ValueError(
            f"Refused SAP payment request for {case.case_id}: classification is {case.classification.value}."
        )

    pr_id = case.payment_request.paymentRequestId
    existing = conn.execute(
        "SELECT * FROM mock_sap_requests WHERE payment_request_id = ?", (pr_id,)
    ).fetchone()
    if existing:
        return {
            "payment_request_id": existing["payment_request_id"],
            "case_id": existing["case_id"],
            "status": existing["status"],
            "submitted_at": existing["submitted_at"],
            "idempotent_replay": True,
        }

    now = datetime.now(timezone.utc).isoformat()
    payload_str = case.payment_request.model_dump_json()
    conn.execute(
        """
        INSERT INTO mock_sap_requests (payment_request_id, case_id, payload_json, status, submitted_at)
        VALUES (?, ?, ?, 'SUBMITTED', ?)
        """,
        (pr_id, case.case_id, payload_str, now),
    )
    conn.commit()
    append_audit_log(
        conn,
        case_id=case.case_id,
        actor="MOCK_SAP_INTEGRATION",
        event_type="SAP_PAYMENT_REQUEST_SUBMITTED",
        pii_redacted_payload={"payment_request_id": pr_id, "amount": case.payment_request.payment.paymentAmount},
        evidence={"wo_number": case.wo_number, "invoice_number": case.invoice_number},
    )
    return {
        "payment_request_id": pr_id,
        "case_id": case.case_id,
        "status": "SUBMITTED",
        "submitted_at": now,
        "idempotent_replay": False,
    }


def _select_responsible_role(case: CaseResult) -> str:
    triggered_ids = {r.rule_id for r in case.rules if r.verdict != RuleVerdict.PASS}
    if "R2_DUPLICATE_INVOICE" in triggered_ids or "R1_SECURITY_AND_BANK_GUARD" in triggered_ids:
        return "AP_SUPERVISOR"
    if "R6_AMBIGUITY_AND_CONFIDENCE" in triggered_ids:
        return "FACILITIES_COORDINATOR"
    return "VENDOR_BILLING"


def send_mock_exception_email(conn: sqlite3.Connection, case: CaseResult) -> Optional[dict[str, Any]]:
    """
    Generate and store an exception notification in mock_mailbox for non-Authorised cases.
    Returns None if case is Authorised.
    """
    if case.classification == Classification.AUTHORISED:
        return None

    role_key = _select_responsible_role(case)
    contact = conn.execute(
        "SELECT contact_name, email FROM contact_directory WHERE role_key = ?", (role_key,)
    ).fetchone()
    recipient_name = str(contact["contact_name"]) if contact else role_key
    recipient_email = str(contact["email"]) if contact else "exceptions@abc-synthetic.example"

    triggered = [r for r in case.rules if r.verdict != RuleVerdict.PASS]
    issues_text = "\n".join(f"- [{r.rule_id}] {r.reason}" for r in triggered) or "- Manual review required."

    subject = (
        f"[SmartInvoice Exception] {case.classification.value} | "
        f"WO: {case.wo_number} | Invoice: {case.invoice_number or 'N/A'} | Case: {case.case_id}"
    )
    body = (
        f"Hello {recipient_name},\n\n"
        f"Automated validation flagged the following invoice for action:\n"
        f"- Case ID: {case.case_id}\n"
        f"- Work Order: {case.wo_number}\n"
        f"- Invoice Number: {case.invoice_number or 'N/A'}\n"
        f"- Classification: {case.classification.value}\n\n"
        f"Findings:\n{issues_text}\n\n"
        f"Rationale:\n{case.rationale}\n\n"
        f"Required Action: Please review evidence and submit clarification or corrected documentation.\n"
    )

    email_id = f"MAIL-{uuid.uuid5(uuid.NAMESPACE_DNS, f'{case.case_id}:{case.classification.value}').hex[:8].upper()}"
    now = datetime.now(timezone.utc).isoformat()
    conn.execute(
        """
        INSERT OR IGNORE INTO mock_mailbox
            (email_id, case_id, recipient_role, recipient_email, subject, body, sent_at)
        VALUES (?, ?, ?, ?, ?, ?, ?)
        """,
        (email_id, case.case_id, role_key, recipient_email, subject, body, now),
    )
    conn.commit()
    append_audit_log(
        conn,
        case_id=case.case_id,
        actor="MOCK_MAILBOX",
        event_type="EXCEPTION_EMAIL_SENT",
        pii_redacted_payload={"email_id": email_id, "recipient_role": role_key},
        evidence={"classification": case.classification.value},
    )
    return {
        "email_id": email_id,
        "case_id": case.case_id,
        "recipient_role": role_key,
        "recipient_email": recipient_email,
        "subject": subject,
        "body": body,
        "sent_at": now,
    }


def list_mock_mailbox(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    rows = conn.execute("SELECT * FROM mock_mailbox ORDER BY sent_at DESC").fetchall()
    return [dict(r) for r in rows]


def list_mock_sap_requests(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    rows = conn.execute("SELECT * FROM mock_sap_requests ORDER BY submitted_at DESC").fetchall()
    out = []
    for r in rows:
        d = dict(r)
        d["payload"] = json.loads(d.pop("payload_json"))
        out.append(d)
    return out
