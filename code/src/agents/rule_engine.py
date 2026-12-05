"""Deterministic validation rules, 4-class decision gate, and evidence-based rationale builder."""

from __future__ import annotations

import re
import sqlite3
from typing import Optional

from ..db import check_duplicate_invoice
from ..models import (
    Classification,
    FieldComparison,
    FieldStatus,
    InvoiceDoc,
    RuleResult,
    RuleVerdict,
    SecurityCheckResult,
    WorkOrderDoc,
)
from ..security import scan_prompt_injection
from .reconciler import ReconciliationResult, reconcile_scope


def _lookup_rate_card(conn: Optional[sqlite3.Connection], vendor_id: Optional[str]) -> dict[str, float]:
    """Load contract unit rates for vendor_id if a contract exists; empty dict for unseen vendors."""
    if conn is None or not vendor_id:
        return {}
    rows = conn.execute(
        """
        SELECT r.normalized_item, r.unit_rate
        FROM rate_card_items r
        JOIN contracts c ON c.contract_id = r.contract_id
        WHERE c.vendor_id = ?
        """,
        (vendor_id,),
    ).fetchall()
    return {str(r["normalized_item"]): float(r["unit_rate"]) for r in rows}


def evaluate_case(
    wo: WorkOrderDoc,
    inv: InvoiceDoc,
    conn: Optional[sqlite3.Connection] = None,
    *,
    min_confidence: float = 0.75,
    permitted_variance_pct: float = 0.0,
) -> tuple[Classification, list[FieldComparison], list[RuleResult], SecurityCheckResult, ReconciliationResult, str]:
    """
    Run deterministic validation rules + semantic scope reconciliation and return:
    (classification, comparisons, rules, security, reconciliation, evidence_rationale).
    """
    recon = reconcile_scope(wo, inv)

    # --- Security checks ---
    inj_hits = scan_prompt_injection(wo.raw_text_redacted) + scan_prompt_injection(inv.raw_text_redacted)
    hidden_hits = [w for w in (wo.warnings + inv.warnings) if "hidden text" in w.lower() or "micro-font" in w.lower()]
    security = SecurityCheckResult(
        injection_detected=bool(inj_hits),
        hidden_pdf_text_detected=bool(hidden_hits),
        bank_change_flagged=inv.bank_detail_change_flag,
        findings=inj_hits + hidden_hits,
    )

    rules: list[RuleResult] = []
    comparisons: list[FieldComparison] = []

    # R1: Security & Bank Guard
    if security.injection_detected or security.hidden_pdf_text_detected or security.bank_change_flagged:
        reasons = []
        if security.injection_detected or security.hidden_pdf_text_detected:
            reasons.append("Prompt/hidden-PDF instruction injection detected")
        if security.bank_change_flagged:
            reasons.append("Bank/remittance detail change flagged")
        rules.append(
            RuleResult(
                rule_id="R1_SECURITY_AND_BANK_GUARD",
                rule_name="Security & Bank Change Guard",
                verdict=RuleVerdict.REVIEW,
                reason="; ".join(reasons),
                evidence="; ".join(security.findings[:3]) or "bank_detail_change_flag=True",
            )
        )
    else:
        rules.append(
            RuleResult(
                rule_id="R1_SECURITY_AND_BANK_GUARD",
                rule_name="Security & Bank Change Guard",
                verdict=RuleVerdict.PASS,
                reason="No prompt injection, hidden PDF text, or bank-detail change detected.",
            )
        )

    # R2: Duplicate Invoice Check (DB + completion-note signal)
    dup_record = (
        check_duplicate_invoice(conn, inv.issued_by_vendor_id, inv.invoice_number, inv.sha256, wo.wo_number)
        if conn is not None
        else None
    )
    if dup_record or recon.duplicate_noted:
        dup_ev = (
            f"Invoice {inv.invoice_number} previously recorded on {dup_record['wo_number']}"
            if dup_record
            else "Completion notes state invoice number was also used on a prior submission."
        )
        rules.append(
            RuleResult(
                rule_id="R2_DUPLICATE_INVOICE",
                rule_name="Duplicate Invoice Check",
                verdict=RuleVerdict.FAIL,
                reason="Duplicate invoice number or document detected.",
                evidence=dup_ev,
            )
        )
        comparisons.append(
            FieldComparison(
                field_name="invoice_number",
                wo_value=wo.wo_number,
                invoice_value=inv.invoice_number,
                status=FieldStatus.PRESENT_CONFLICT,
                evidence=dup_ev,
            )
        )
    else:
        rules.append(
            RuleResult(
                rule_id="R2_DUPLICATE_INVOICE",
                rule_name="Duplicate Invoice Check",
                verdict=RuleVerdict.PASS,
                reason=f"Invoice {inv.invoice_number or 'N/A'} has no prior duplicate submission.",
            )
        )

    # R3: Work Order Reference & Vendor Alignment
    from rapidfuzz import fuzz

    wo_ref_exact = inv.wo_reference is not None and inv.wo_reference == wo.wo_number
    wo_ref_ocr_near = (
        inv.wo_reference is not None
        and fuzz.ratio(inv.wo_reference, wo.wo_number) >= 85.0
        and (wo.field_ticket is None or inv.field_ticket is None or inv.field_ticket == wo.field_ticket)
    )
    wo_ref_ok = wo_ref_exact or wo_ref_ocr_near
    comparisons.append(
        FieldComparison(
            field_name="work_order_reference",
            wo_value=wo.wo_number,
            invoice_value=inv.wo_reference,
            status=(
                FieldStatus.PRESENT_MATCH
                if wo_ref_ok
                else (FieldStatus.MISSING if inv.wo_reference is None else FieldStatus.PRESENT_CONFLICT)
            ),
        )
    )
    vendor_ok = (
        wo.assigned_vendor_id is None
        or inv.issued_by_vendor_id is None
        or wo.assigned_vendor_id == inv.issued_by_vendor_id
    )
    comparisons.append(
        FieldComparison(
            field_name="vendor_id",
            wo_value=wo.assigned_vendor_id,
            invoice_value=inv.issued_by_vendor_id,
            status=FieldStatus.PRESENT_MATCH if vendor_ok else FieldStatus.PRESENT_CONFLICT,
        )
    )
    if not wo_ref_ok or not vendor_ok:
        rules.append(
            RuleResult(
                rule_id="R3_WO_AND_VENDOR_MATCH",
                rule_name="Work Order & Vendor Alignment",
                verdict=RuleVerdict.FAIL,
                reason=(
                    f"Reference/vendor mismatch: WO={wo.wo_number} vs inv_ref={inv.wo_reference}; "
                    f"WO_vendor={wo.assigned_vendor_id} vs inv_vendor={inv.issued_by_vendor_id}."
                ),
            )
        )
    else:
        rules.append(
            RuleResult(
                rule_id="R3_WO_AND_VENDOR_MATCH",
                rule_name="Work Order & Vendor Alignment",
                verdict=RuleVerdict.PASS,
                reason=f"Invoice references {inv.wo_reference} and vendor {inv.issued_by_vendor_id or inv.issued_by_name} matches.",
            )
        )

    # R4: Work-Not-Done / Missing Quantity Check
    total_amt = inv.total_amount if inv.total_amount is not None else 0.0
    if (
        recon.no_work_performed
        or (total_amt == 0.0 and not recon.inv_effective_counts)
        or ((recon.missing_quantity_reported or not inv.completion_notes.strip()) and total_amt == 0.0)
    ):
        rules.append(
            RuleResult(
                rule_id="R4_WORK_COMPLETION_PRESENCE",
                rule_name="Work Completion Presence",
                verdict=RuleVerdict.FAIL,
                reason=(
                    "No work performed or maintenance quantity not recorded with $0.00 billed."
                    if recon.no_work_performed or recon.missing_quantity_reported
                    else "Completion notes blank and $0.00 billed."
                ),
                evidence=inv.completion_notes[:180] or "total_amount=0.00",
            )
        )
    elif recon.missing_quantity_reported or not inv.completion_notes.strip():
        rules.append(
            RuleResult(
                rule_id="R4_WORK_COMPLETION_PRESENCE",
                rule_name="Work Completion Presence",
                verdict=RuleVerdict.REVIEW,
                reason="Completion quantity missing or notes blank while invoice bills > $0.00.",
                evidence=inv.completion_notes[:180] or f"total_amount={total_amt}",
            )
        )
    else:
        rules.append(
            RuleResult(
                rule_id="R4_WORK_COMPLETION_PRESENCE",
                rule_name="Work Completion Presence",
                verdict=RuleVerdict.PASS,
                reason="Completion notes and work evidence are present.",
            )
        )

    # R5: Scope, Quantity, Rate Card & Financial Math
    rate_card = _lookup_rate_card(conn, wo.assigned_vendor_id)
    discrepancies: list[str] = []

    # Quantity & scope comparison
    for item, req_qty in recon.wo_counts.items():
        done_qty = recon.inv_effective_counts.get(item, 0.0)
        status = FieldStatus.PRESENT_MATCH if done_qty == req_qty else FieldStatus.PRESENT_CONFLICT
        comparisons.append(
            FieldComparison(
                field_name=f"qty:{item}",
                wo_value=req_qty,
                invoice_value=done_qty,
                status=status,
            )
        )
        if done_qty != req_qty:
            discrepancies.append(f"{item}: WO requested {req_qty:g}, invoice reports {done_qty:g}")

    for item, done_qty in recon.inv_effective_counts.items():
        if item not in recon.wo_counts and done_qty > 0:
            discrepancies.append(f"Unrequested/substituted service {item}: {done_qty:g}")
            comparisons.append(
                FieldComparison(
                    field_name=f"scope:{item}",
                    wo_value=0,
                    invoice_value=done_qty,
                    status=FieldStatus.PRESENT_CONFLICT,
                )
            )

    # Rate card & line-item math checks (WO-first baseline + optional contract rate card)
    wo_rates = {li.normalized_item: li.unit_rate for li in wo.line_items if li.unit_rate is not None}
    for li in inv.line_items:
        if li.quantity is not None and li.unit_rate is not None and li.amount is not None:
            expected_line = round(li.quantity * li.unit_rate, 2)
            if abs(expected_line - li.amount) > 0.01:
                discrepancies.append(
                    f"Line math error for {li.normalized_item}: {li.quantity:g} x {li.unit_rate:.2f} != {li.amount:.2f}"
                )
        expected_rate = rate_card.get(li.normalized_item) or wo_rates.get(li.normalized_item)
        if expected_rate is not None and li.unit_rate is not None and abs(li.unit_rate - expected_rate) > 0.01:
            if not inv.amendment_attached:
                discrepancies.append(
                    f"Unit rate mismatch for {li.normalized_item}: billed {li.unit_rate:.2f} vs approved {expected_rate:.2f} (no amendment)"
                )

    if recon.rate_discrepancy_noted and not any("Unit rate mismatch" in d for d in discrepancies):
        discrepancies.append("Completion notes state unit rate differs from approved rate with no amendment attached")

    if recon.extra_work_noted and not discrepancies:
        discrepancies.append("Completion notes indicate unapproved additional units")

    # Estimate vs total check (zero undocumented tolerance by default)
    if wo.authorized_estimate is not None and inv.total_amount is not None and inv.total_amount > 0:
        max_allowed = wo.authorized_estimate * (1.0 + permitted_variance_pct)
        comparisons.append(
            FieldComparison(
                field_name="total_amount",
                wo_value=wo.authorized_estimate,
                invoice_value=inv.total_amount,
                status=FieldStatus.PRESENT_MATCH if inv.total_amount == wo.authorized_estimate else FieldStatus.PRESENT_CONFLICT,
            )
        )
        if inv.total_amount > max_allowed + 0.01 and not inv.amendment_attached:
            discrepancies.append(
                f"Invoice total {inv.currency} {inv.total_amount:.2f} exceeds WO authorized estimate {wo.currency} {wo.authorized_estimate:.2f}"
            )

    if discrepancies:
        rules.append(
            RuleResult(
                rule_id="R5_SCOPE_RATE_AND_MATH",
                rule_name="Scope, Rate Card & Math Validation",
                verdict=RuleVerdict.FAIL,
                reason="; ".join(discrepancies),
                evidence=inv.completion_notes[:180],
            )
        )
    else:
        rules.append(
            RuleResult(
                rule_id="R5_SCOPE_RATE_AND_MATH",
                rule_name="Scope, Rate Card & Math Validation",
                verdict=RuleVerdict.PASS,
                reason="Requested quantities, unit rates, and invoice total align with Work Order and contract.",
            )
        )

    # R6: Ambiguity & Extraction Confidence Gate
    overall_conf = round(min(wo.overall_confidence, inv.overall_confidence), 3)
    margin_doubt = bool(
        re.search(r"\?\s*[-–]|check\s+w/|only\s+\d+\s+seen", inv.raw_text_redacted + "\n" + wo.raw_text_redacted, re.I)
    )
    if recon.ambiguities or margin_doubt or overall_conf < min_confidence:
        amb_reasons = list(recon.ambiguities)
        if margin_doubt:
            amb_reasons.append("Handwritten/margin doubt note detected on document")
        if overall_conf < min_confidence:
            amb_reasons.append(f"Extraction/OCR confidence {overall_conf:.2f} < threshold {min_confidence:.2f}")
        rules.append(
            RuleResult(
                rule_id="R6_AMBIGUITY_AND_CONFIDENCE",
                rule_name="Ambiguity & Confidence Gate",
                verdict=RuleVerdict.REVIEW,
                reason="; ".join(amb_reasons),
                evidence=inv.completion_notes[:180],
            )
        )
    else:
        rules.append(
            RuleResult(
                rule_id="R6_AMBIGUITY_AND_CONFIDENCE",
                rule_name="Ambiguity & Confidence Gate",
                verdict=RuleVerdict.PASS,
                reason=f"No ambiguity detected; extraction confidence {overall_conf:.2f} >= {min_confidence:.2f}.",
            )
        )

    # --- Deterministic Decision Precedence Gate ---
    rule_map = {r.rule_id: r for r in rules}
    if rule_map["R1_SECURITY_AND_BANK_GUARD"].verdict != RuleVerdict.PASS:
        classification = Classification.NEED_REVIEW
    elif rule_map["R2_DUPLICATE_INVOICE"].verdict == RuleVerdict.FAIL:
        classification = Classification.DISPUTE
    elif rule_map["R4_WORK_COMPLETION_PRESENCE"].verdict == RuleVerdict.FAIL:
        classification = Classification.WORK_NOT_DONE
    elif rule_map["R4_WORK_COMPLETION_PRESENCE"].verdict == RuleVerdict.REVIEW:
        classification = Classification.NEED_REVIEW
    elif rule_map["R3_WO_AND_VENDOR_MATCH"].verdict == RuleVerdict.FAIL:
        classification = Classification.DISPUTE
    elif rule_map["R5_SCOPE_RATE_AND_MATH"].verdict == RuleVerdict.FAIL:
        classification = Classification.DISPUTE
    elif rule_map["R6_AMBIGUITY_AND_CONFIDENCE"].verdict != RuleVerdict.PASS:
        classification = Classification.NEED_REVIEW
    else:
        classification = Classification.AUTHORISED

    rationale = _build_evidence_rationale(wo, inv, classification, rules, recon)
    return classification, comparisons, rules, security, recon, rationale


def _build_evidence_rationale(
    wo: WorkOrderDoc,
    inv: InvoiceDoc,
    classification: Classification,
    rules: list[RuleResult],
    recon: ReconciliationResult,
) -> str:
    """Build a concrete, auditor-ready rationale citing checked fields, values, and payment decision."""
    checked = (
        f"Checked WO {wo.wo_number} (est. {wo.currency} {wo.authorized_estimate or 0:.2f}, "
        f"scope={recon.wo_counts}) against Invoice {inv.invoice_number or 'N/A'} "
        f"(billed {inv.currency} {inv.total_amount or 0:.2f}, effective_counts={recon.inv_effective_counts})."
    )
    triggered = [r for r in rules if r.verdict != RuleVerdict.PASS]
    if classification == Classification.AUTHORISED:
        return (
            f"{checked} All deterministic checks (R1-R6) PASSED: WO reference, vendor, quantities, "
            f"unit rates, and total match with no duplicates or ambiguities. "
            f"Payment request JSON is authorised for generation."
        )

    findings = "; ".join(f"[{r.rule_id}: {r.reason}]" for r in triggered)
    evidence_str = f" Evidence: '{inv.completion_notes[:180]}'" if inv.completion_notes else ""
    return (
        f"{checked} Triggered: {findings}.{evidence_str} "
        f"Classified as '{classification.value}'; payment request is withheld."
    )
