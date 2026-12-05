"""Primary rules engine: WorkOrderDoc + InvoiceDoc -> one of the four classes.

Its classification is the `rules_class` handed to src.llm.apply_second_key()
(the AI can only confirm or withhold an Authorised, never grant one), and its
fields map straight onto CaseResult: classification, rationale,
overall_confidence, comparisons, rules.

Pure and deterministic: no LLM, no I/O, no clock. The policy follows the team
answer key (code/scorecard.py, code/test/fixtures/unseen/expected.json) and
the FAQ:
  - Need Review: any security finding, low extraction confidence, a reference
    mismatch (WO number, vendor, field ticket), doubtful or
    contradictory notes, or a price/amount difference on otherwise matching work.
  - Work not done: the notes say no work was done, or no requested item has a
    recorded count above zero (a missing count counts as not done, FAQ Q15).
  - Dispute: a stated quantity or service differs from the work order,
    including partial completion and unrequested extra items.
  - Authorised: only when none of the above applies.
Duplicate invoices need prior cases, so they stay with
src.db.check_duplicate_invoice in the orchestrator; only explicit duplicate
wording in the notes is caught here.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Dict, List, Optional, Set

from pydantic import BaseModel, Field

from ..models import (
    Classification,
    FieldComparison,
    FieldStatus,
    InvoiceDoc,
    LineItem,
    RuleResult,
    RuleVerdict,
    SecurityCheckResult,
    WorkOrderDoc,
)
from ..security import scan
from .text_signals import contradiction_phrase, doubt_phrase, no_work_phrase

MIN_EXTRACTION_CONFIDENCE = 0.5
MONEY_TOLERANCE = 0.01


class ClassificationOutcome(BaseModel):
    classification: Classification
    rationale: str
    confidence: float = Field(ge=0.0, le=1.0, description="Lowest extraction confidence the decision relied on.")
    comparisons: List[FieldComparison] = Field(default_factory=list)
    rules: List[RuleResult] = Field(default_factory=list)


@dataclass
class _Item:
    qty: Optional[float] = None
    rates: Set[float] = field(default_factory=set)
    confidence: float = 1.0


def _item_key(item: LineItem) -> str:
    return re.sub(r"[^A-Z0-9]+", "_", item.normalized_item.upper()).strip("_")


def _group(items: List[LineItem]) -> Dict[str, _Item]:
    grouped: Dict[str, _Item] = {}
    for item in items:
        entry = grouped.setdefault(_item_key(item), _Item())
        if item.quantity is not None:
            entry.qty = (entry.qty or 0.0) + item.quantity
        if item.unit_rate is not None:
            entry.rates.add(round(item.unit_rate, 2))
        entry.confidence = min(entry.confidence, item.confidence)
    return grouped


def _same_id(a: Optional[str], b: Optional[str]) -> Optional[bool]:
    """True/False when both values are present, None when either is missing."""
    if not a or not b:
        return None
    return re.sub(r"[^a-z0-9]", "", a.lower()) == re.sub(r"[^a-z0-9]", "", b.lower())


def _fmt(qty: Optional[float]) -> str:
    return "no count" if qty is None else f"{qty:g}"


def _rule(rule_id: str, name: str, problem: Optional[str], verdict: RuleVerdict, ok: str) -> RuleResult:
    return RuleResult(rule_id=rule_id, rule_name=name, verdict=verdict if problem else RuleVerdict.PASS,
                      reason=problem or ok)


def classify(
    wo: WorkOrderDoc, invoice: InvoiceDoc, security: Optional[SecurityCheckResult] = None
) -> ClassificationOutcome:
    """Classify one work-order/invoice pair. `security` is an optional upstream scan to honour too."""
    rules: List[RuleResult] = []
    comparisons: List[FieldComparison] = []
    requested, invoiced = _group(wo.line_items), _group(invoice.line_items)
    notes = f"{invoice.completion_notes}\n{invoice.consolidated_work_summary}"
    confidence = min(
        [wo.overall_confidence, invoice.overall_confidence]
        + [i.confidence for i in requested.values()]
        + [i.confidence for i in invoiced.values()]
    )

    # ---- Gates: any problem here means the comparison itself can't be trusted -> Need Review ----
    own_scan = scan(wo.description, wo.site_instructions or "", wo.raw_text_redacted,
                    invoice.completion_notes, invoice.consolidated_work_summary, invoice.raw_text_redacted)
    scans = [own_scan] + ([security] if security else [])
    findings = [f for s in scans for f in s.findings]
    if invoice.bank_detail_change_flag:
        findings.append("invoice marked as a bank-detail change")
    if any(s.hidden_pdf_text_detected for s in scans):
        findings.append("hidden PDF text detected")
    flagged = bool(findings) or any(s.injection_detected or s.bank_change_flagged for s in scans)
    security_problem = f"Security finding: {'; '.join(findings) or 'flag raised upstream'}" if flagged else None
    rules.append(_rule("SECURITY", "No injection or bank-detail change", security_problem, RuleVerdict.REVIEW,
                       "No injection, hidden text or bank-detail change found."))

    low_conf = confidence < MIN_EXTRACTION_CONFIDENCE
    conf_problem = (f"Extraction confidence {confidence:.2f} is below {MIN_EXTRACTION_CONFIDENCE}"
                    if low_conf else None)
    rules.append(_rule("EXTRACTION_CONFIDENCE", "Extracted fields are reliable", conf_problem, RuleVerdict.REVIEW,
                       f"Lowest extraction confidence {confidence:.2f}."))

    reference_problems = []
    for name, wo_value, inv_value in (
        ("wo_reference", wo.wo_number, invoice.wo_reference),
        ("vendor_id", wo.assigned_vendor_id, invoice.issued_by_vendor_id),
        ("field_ticket", wo.field_ticket, invoice.field_ticket),
    ):
        same = _same_id(wo_value, inv_value)
        status = {True: FieldStatus.PRESENT_MATCH, False: FieldStatus.PRESENT_CONFLICT,
                  None: FieldStatus.MISSING}[same]
        comparisons.append(FieldComparison(field_name=name, wo_value=wo_value, invoice_value=inv_value, status=status))
        if same is False:
            reference_problems.append(f"{name} differs (work order '{wo_value}', invoice '{inv_value}')")
    reference_problem = "; ".join(reference_problems) or None
    rules.append(_rule("REFERENCES", "Invoice belongs to this work order", reference_problem, RuleVerdict.REVIEW,
                       "Work order number, vendor and field ticket are consistent."))

    doubt_text = "\n".join([notes, invoice.raw_text_redacted, *wo.warnings, *invoice.warnings])
    doubt, contradiction = doubt_phrase(doubt_text), contradiction_phrase(notes)
    notes_problem = (f"Notes contradict themselves: \"{contradiction}\"" if contradiction
                     else f"Notes raise doubt: \"{doubt}\"" if doubt else None)
    rules.append(_rule("NOTES_CERTAINTY", "Completion notes are unambiguous", notes_problem, RuleVerdict.REVIEW,
                       "No doubt, duplicate hint or contradiction in the notes."))

    gate_problems = [p for p in (security_problem, conf_problem, reference_problem, notes_problem) if p]

    # ---- Item-by-item comparison ----
    statuses: Dict[str, str] = {}
    for key, req in requested.items():
        got = invoiced.get(key)
        got_qty = got.qty if got else None
        if req.qty is None:
            statuses[key] = "unknown_request"
        elif got is None:
            statuses[key] = "absent"
        elif got_qty is None:
            statuses[key] = "no_count"
        elif got_qty == 0:
            statuses[key] = "zero"
        elif abs(got_qty - req.qty) < 1e-9:
            statuses[key] = "match"
        else:
            statuses[key] = "mismatch"
        comparisons.append(FieldComparison(
            field_name=f"quantity:{key}", wo_value=req.qty, invoice_value=got_qty,
            status=FieldStatus.PRESENT_MATCH if statuses[key] == "match"
            else FieldStatus.MISSING if statuses[key] in ("absent", "no_count", "unknown_request")
            else FieldStatus.PRESENT_CONFLICT,
            evidence=f"requested {_fmt(req.qty)}, invoiced {_fmt(got_qty) if got else 'not listed'}",
        ))

    extras = {k: v for k, v in invoiced.items() if k not in requested and v.qty != 0}
    for key, extra in extras.items():
        comparisons.append(FieldComparison(field_name=f"quantity:{key}", wo_value=None, invoice_value=extra.qty,
                                           status=FieldStatus.PRESENT_CONFLICT,
                                           evidence="invoiced but not on the work order"))

    any_done = any(s in ("match", "mismatch") for s in statuses.values()) or any(
        (e.qty or 0) > 0 for e in extras.values())
    shortfalls = [f"{k}: requested {_fmt(requested[k].qty)}, invoiced "
                  f"{_fmt(invoiced[k].qty) if k in invoiced else 'not listed'}"
                  for k, s in statuses.items() if s in ("mismatch", "zero", "absent", "no_count")]
    extra_problems = [f"{k}: invoiced {_fmt(e.qty)} but not on the work order" for k, e in extras.items()]
    unknown = [k for k, s in statuses.items() if s == "unknown_request"]

    no_work = no_work_phrase(notes)
    rules.append(_rule("WORK_PERFORMED", "Notes do not state that no work was done",
                       f"Notes state no work: \"{no_work}\"" if no_work else None, RuleVerdict.FAIL,
                       "Notes do not state that the work was not done."))
    dispute_problems = extra_problems + (shortfalls if any_done else [])
    rules.append(_rule("SCOPE_AND_QUANTITY", "Invoiced items and quantities match the work order",
                       "; ".join(dispute_problems) or None, RuleVerdict.FAIL,
                       "Every requested item invoiced in the requested quantity, nothing extra."))

    # ---- Price checks: only decisive when everything else matches ----
    price_problems = []
    for key, req in requested.items():
        got = invoiced.get(key)
        if got and req.rates and got.rates and not got.rates <= req.rates:
            price_problems.append(f"{key}: unit rate {sorted(got.rates)} vs authorised {sorted(req.rates)}")
    if (invoice.total_amount is not None and wo.authorized_estimate is not None
            and invoice.total_amount > wo.authorized_estimate + MONEY_TOLERANCE):
        price_problems.append(f"total {invoice.total_amount:.2f} exceeds authorised estimate "
                              f"{wo.authorized_estimate:.2f}")
    comparisons.append(FieldComparison(
        field_name="total_vs_estimate", wo_value=wo.authorized_estimate, invoice_value=invoice.total_amount,
        status=FieldStatus.NOT_APPLICABLE if invoice.total_amount is None or wo.authorized_estimate is None
        else FieldStatus.PRESENT_CONFLICT if invoice.total_amount > wo.authorized_estimate + MONEY_TOLERANCE
        else FieldStatus.PRESENT_MATCH,
    ))
    rules.append(_rule("PRICING", "Unit rates and total within authorisation", "; ".join(price_problems) or None,
                       RuleVerdict.REVIEW, "Unit rates match and total is within the authorised estimate."))

    # ---- Decision, most cautious first: never fall through to Authorised on doubt ----
    if gate_problems:
        label, reasons = Classification.NEED_REVIEW, gate_problems
    elif no_work and any_done:
        label, reasons = Classification.NEED_REVIEW, [
            f"Notes state no work (\"{no_work}\") but the invoice records completed quantities"]
    elif no_work:
        label, reasons = Classification.WORK_NOT_DONE, [f"Notes state no work was done: \"{no_work}\""]
    elif not requested or unknown:
        label, reasons = Classification.NEED_REVIEW, [
            "Work order has no requested quantities to compare against" if not requested
            else f"Requested quantity not readable for: {', '.join(unknown)}"]
    elif extra_problems:
        label, reasons = Classification.DISPUTE, dispute_problems
    elif not any_done:
        label, reasons = Classification.WORK_NOT_DONE, [
            f"No requested item has a completed count above zero ({'; '.join(shortfalls)})"]
    elif shortfalls:
        label, reasons = Classification.DISPUTE, dispute_problems
    elif price_problems:
        label, reasons = Classification.NEED_REVIEW, price_problems
    else:
        matched = ", ".join(f"{k} {requested[k].qty:g}/{requested[k].qty:g}" for k in requested)
        label, reasons = Classification.AUTHORISED, [
            f"Every requested item was invoiced in the requested quantity at the authorised rate ({matched}), "
            "with nothing extra and no doubt in the notes"]

    return ClassificationOutcome(classification=label, rationale="; ".join(reasons) + ".",
                                 confidence=round(confidence, 4), comparisons=comparisons, rules=rules)
