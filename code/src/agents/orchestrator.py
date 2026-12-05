"""Case processing orchestrator with guarded optional LLM polishing and audit persistence."""

from __future__ import annotations

import os
import re
import sqlite3
import uuid
from typing import Callable, Optional

from ..db import append_audit_log, next_payment_request_id, record_prior_invoice, save_case
from ..models import (
    CaseResult,
    CaseStatus,
    Classification,
    InvoiceDoc,
    PaymentInvoiceRef,
    PaymentMethodDetails,
    PaymentRequest,
    PaymentVendorRef,
    PaymentWorkOrderRef,
    WorkOrderDoc,
)
from .rule_engine import evaluate_case


def _resolve_sap_vendor_id(conn: Optional[sqlite3.Connection], vendor_id: Optional[str]) -> str:
    if conn is not None and vendor_id:
        row = conn.execute("SELECT sap_vendor_id FROM suppliers WHERE vendor_id = ?", (vendor_id,)).fetchone()
        if row:
            return str(row["sap_vendor_id"])
    return vendor_id or "UNKNOWN"


def _guarded_polish_rationale(
    deterministic_rationale: str,
    classification: Classification,
    wo: WorkOrderDoc,
    inv: InvoiceDoc,
    llm_fn: Optional[Callable[[str], str]] = None,
) -> str:
    """
    Optional LLM rationale polisher with hard anti-hallucination guardrails:
    - Never runs unless llm_fn is explicitly provided (or configured)
    - Rejects any polished text that introduces new numbers not in source docs/rationale
    - Falls back cleanly to deterministic_rationale on any error or timeout
    """
    if llm_fn is None or os.environ.get("LLM_MODE", "offline_fallback") == "offline_fallback":
        return deterministic_rationale

    prompt = (
        "<system>Rewrite the audit rationale concisely for a human reviewer. "
        "Quote only facts present in <evidence>. Do NOT invent any numbers, dates, or IDs. "
        f"Classification is locked to: {classification.value}.</system>\n"
        f"<evidence>{deterministic_rationale}\nNotes: {inv.completion_notes}</evidence>"
    )
    try:
        candidate = (llm_fn(prompt) or "").strip()
        if not candidate or len(candidate) < 20:
            return deterministic_rationale
        # Anti-hallucination check: reject if LLM introduces numbers absent from source evidence
        allowed_nums = set(
            re.findall(r"\d+(?:\.\d+)?", f"{deterministic_rationale} {wo.raw_text_redacted} {inv.raw_text_redacted}")
        )
        candidate_nums = set(re.findall(r"\d+(?:\.\d+)?", candidate))
        if not candidate_nums.issubset(allowed_nums):
            return deterministic_rationale
        return candidate
    except Exception:
        return deterministic_rationale


def build_payment_request(
    wo: WorkOrderDoc,
    inv: InvoiceDoc,
    conn: Optional[sqlite3.Connection] = None,
) -> Optional[PaymentRequest]:
    """Build strict PaymentRequest matching payment-request-template.json. Returns None if required data missing."""
    if not inv.invoice_number or not inv.invoice_date or inv.total_amount is None or inv.total_amount <= 0:
        return None
    pr_id = (
        next_payment_request_id(conn, wo.wo_number, inv.invoice_number)
        if conn is not None
        else f"PR-{wo.wo_number}-{inv.invoice_number}"
    )
    return PaymentRequest(
        paymentRequestId=pr_id,
        currency=inv.currency or wo.currency or "USD",
        invoice=PaymentInvoiceRef(
            invoiceNumber=inv.invoice_number,
            invoiceDate=inv.invoice_date,
            amount=inv.total_amount,
        ),
        workOrder=PaymentWorkOrderRef(
            workOrderNumber=wo.wo_number,
            description=wo.description or f"Work Order {wo.wo_number}",
        ),
        vendor=PaymentVendorRef(
            vendorId=_resolve_sap_vendor_id(conn, inv.issued_by_vendor_id or wo.assigned_vendor_id),
            vendorName=inv.issued_by_name or wo.assigned_vendor_name or "UNKNOWN",
        ),
        payment=PaymentMethodDetails(
            paymentMethod="BANK_TRANSFER",
            paymentAmount=inv.total_amount,
        ),
    )


def process_pair(
    wo: WorkOrderDoc,
    inv: InvoiceDoc,
    conn: Optional[sqlite3.Connection] = None,
    *,
    llm_fn: Optional[Callable[[str], str]] = None,
    persist: bool = True,
) -> CaseResult:
    """Run full validation pipeline on a Work Order + Invoice pair."""
    classification, comparisons, rules, security, recon, det_rationale = evaluate_case(wo, inv, conn=conn)
    rationale = _guarded_polish_rationale(det_rationale, classification, wo, inv, llm_fn=llm_fn)

    payment_req: Optional[PaymentRequest] = None
    if classification == Classification.AUTHORISED:
        payment_req = build_payment_request(wo, inv, conn=conn)
        if payment_req is None:
            # Never invent missing payment fields; downgrade safely to Need Review
            classification = Classification.NEED_REVIEW
            rationale += " Downgraded to Need Review because required payment-request fields (invoice number/date/amount) were missing."

    status = CaseStatus.AUTHORISED if classification == Classification.AUTHORISED else CaseStatus.EXCEPTION
    overall_conf = round(min(wo.overall_confidence, inv.overall_confidence), 3)
    case_id = f"CASE-{wo.wo_number}-{uuid.uuid5(uuid.NAMESPACE_DNS, f'{wo.sha256}:{inv.sha256}').hex[:8].upper()}"

    case = CaseResult(
        case_id=case_id,
        wo_number=wo.wo_number,
        invoice_number=inv.invoice_number,
        status=status,
        classification=classification,
        rationale=rationale,
        overall_confidence=overall_conf,
        work_order=wo,
        invoice=inv,
        comparisons=comparisons,
        rules=rules,
        security=security,
        payment_request=payment_req,
    )

    if persist and conn is not None:
        save_case(conn, case)
        if inv.invoice_number:
            record_prior_invoice(
                conn,
                inv.issued_by_vendor_id or wo.assigned_vendor_id or "UNKNOWN",
                inv.invoice_number,
                wo.wo_number,
                inv.total_amount,
                inv.sha256,
            )
        append_audit_log(
            conn,
            case_id=case_id,
            actor="POLICY_ORCHESTRATOR",
            event_type="CASE_CLASSIFIED",
            pii_redacted_payload={
                "wo_number": wo.wo_number,
                "invoice_number": inv.invoice_number,
                "classification": classification.value,
                "confidence": overall_conf,
                "payment_request_id": payment_req.paymentRequestId if payment_req else None,
            },
            evidence={
                "rules_triggered": [r.rule_id for r in rules if r.verdict.value != "PASS"],
                "wo_sha256": wo.sha256,
                "inv_sha256": inv.sha256,
            },
        )

    return case
