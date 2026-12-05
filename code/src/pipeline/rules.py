"""Built-in deterministic rules engine (fallback). The rules decide; the AI only reads and explains.

Order of precedence when rules disagree: Need Review > Work not done > Dispute > Authorised.
Every rule returns a RuleResult with the evidence it used, so each decision is explainable.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Optional

from ..models import (Classification, FieldComparison, FieldStatus, InvoiceDoc, RuleResult, RuleVerdict,
                      SecurityCheckResult, WorkOrderDoc)

AUTO_APPROVE_MIN_CONFIDENCE = 0.6

NUMBER_WORDS = {
    "zero": 0, "no": 0, "none": 0, "a": 1, "an": 1, "one": 1, "single": 1, "two": 2, "couple": 2,
    "three": 3, "four": 4, "five": 5, "six": 6, "seven": 7, "eight": 8, "nine": 9, "ten": 10,
    "eleven": 11, "twelve": 12, "dozen": 12, "a dozen": 12, "half a dozen": 6, "fifteen": 15, "twenty": 20,
}
NUM = r"(half a dozen|a dozen|\d+|" + "|".join(sorted((k for k in NUMBER_WORDS if " " not in k), key=len, reverse=True)) + r")"

ITEM_NOUNS = {"SD_BOX": r"box(?:es)?", "LOCK_REPLACEMENT": r"locks?"}
GENERIC = {"maintenance", "replacement", "service", "services", "repair", "inspection", "the", "and", "of", "on"}

NOT_DONE = re.compile(
    r"no work (?:was )?performed|no service performed|not performed|visit cancel+ed|could not access|"
    r"inaccessible|quantity (?:was )?not recorded|no quantity recorded|no unit count|count not captured", re.I)
PARTIAL = re.compile(
    r"remaining .*?(?:not|unavailable)|were not serviced|no locks? replaced|only inspected|"
    r"replacement was not required|not replaced|additional|also (?:repaired|replaced|serviced)|blocked|"
    r"\bof the \w+ specified", re.I)
DOUBT = re.compile(
    r"\?|\bcheck\b|unknown number|may belong|another branch|different branch|not sure|unclear|illegible", re.I)
DUPLICATE_HINT = re.compile(r"(?:used|submitted|billed) (?:on|in|with) a prior|duplicate invoice|previously billed", re.I)


@dataclass
class Decision:
    classification: Classification
    rationale: str
    confidence: float
    rules: list[RuleResult] = field(default_factory=list)
    comparisons: list[FieldComparison] = field(default_factory=list)


def _num(tok: str) -> Optional[float]:
    tok = tok.lower()
    return float(tok) if tok.isdigit() else NUMBER_WORDS.get(tok)


def _item_noun(item) -> str:
    if item.normalized_item in ITEM_NOUNS:
        return ITEM_NOUNS[item.normalized_item]
    words = [w.rstrip("s") for w in re.findall(r"[a-z]+", item.raw_description.lower()) if w not in GENERIC]
    return "(?:" + "|".join(re.escape(w) + "s?" for w in words) + ")" if words else r"units?"


def notes_count(notes: str, item) -> Optional[float]:
    """Count stated in the completion notes for this item: '5 boxes', 'three safe deposit boxes', 'a dozen SD boxes'."""
    hits = list(re.finditer(rf"\b{NUM}\s+(?:[\w-]+\s+){{0,3}}?[^\w\s]?{_item_noun(item)}\b", notes, re.I))
    if not hits:
        return None
    return _num(hits[0].group(1))


def _rule(rid, name, verdict, reason, evidence=None) -> RuleResult:
    return RuleResult(rule_id=rid, rule_name=name, verdict=verdict, reason=reason, evidence=evidence)


def classify(wo: WorkOrderDoc, inv: InvoiceDoc, security: SecurityCheckResult,
             duplicate: Optional[dict] = None, contract_rates: Optional[dict[str, float]] = None) -> Decision:
    rules: list[RuleResult] = []
    comps: list[FieldComparison] = []
    review: list[str] = []
    dispute: list[str] = []
    not_done: list[str] = []
    notes = inv.completion_notes or ""
    all_text = f"{wo.raw_text_redacted}\n{inv.raw_text_redacted}"
    P, F, R = RuleVerdict.PASS, RuleVerdict.FAIL, RuleVerdict.REVIEW

    # R1 security: injected instructions or bank-detail changes never auto-pay
    if security.injection_detected or security.bank_change_flagged:
        msg = "Security guard: " + "; ".join(security.findings)
        rules.append(_rule("R1_SECURITY", "Injection / bank-change guard", R, msg))
        review.append(msg)
    else:
        rules.append(_rule("R1_SECURITY", "Injection / bank-change guard", P, "No injected instructions or bank changes"))

    # R2 invoice must reference this work order, same vendor
    ref_ok = inv.wo_reference == wo.wo_number
    comps.append(FieldComparison(field_name="wo_reference", wo_value=wo.wo_number, invoice_value=inv.wo_reference,
                                 status=FieldStatus.PRESENT_MATCH if ref_ok else
                                 (FieldStatus.MISSING if not inv.wo_reference else FieldStatus.PRESENT_CONFLICT)))
    if not ref_ok:
        msg = f"Invoice references {inv.wo_reference or 'no work order'}, not {wo.wo_number}"
        rules.append(_rule("R2_REFERENCE", "Invoice references this work order", R, msg))
        review.append(msg)
    else:
        rules.append(_rule("R2_REFERENCE", "Invoice references this work order", P, f"Matches {wo.wo_number}"))
    if wo.assigned_vendor_id and inv.issued_by_vendor_id and wo.assigned_vendor_id != inv.issued_by_vendor_id:
        msg = f"Invoice vendor {inv.issued_by_vendor_id} is not the assigned vendor {wo.assigned_vendor_id}"
        rules.append(_rule("R2_VENDOR", "Invoice from assigned vendor", R, msg))
        review.append(msg)

    # R3 duplicate invoice (database) or the invoice itself says it was billed before
    hint = DUPLICATE_HINT.search(notes)
    if duplicate or hint:
        msg = (f"Invoice {inv.invoice_number} already billed on {duplicate['wo_number']}" if duplicate
               else f"Invoice notes say: '{hint.group(0)}'")
        rules.append(_rule("R3_DUPLICATE", "Duplicate invoice check", R, msg))
        review.append(msg)
    else:
        rules.append(_rule("R3_DUPLICATE", "Duplicate invoice check", P, "Invoice number and document not seen before"))

    # R4 work not done: nothing billed, nothing recorded, or notes say no work
    billed = [i for i in inv.line_items if i.quantity]
    nd = NOT_DONE.search(notes)
    if nd or (inv.line_items and not billed) or inv.total_amount == 0:
        msg = f"Completion notes: '{nd.group(0)}'" if nd else "No quantity billed / recorded on the invoice"
        rules.append(_rule("R4_WORK_DONE", "Work completed and recorded", F, msg, nd.group(0) if nd else None))
        not_done.append(msg)
    else:
        rules.append(_rule("R4_WORK_DONE", "Work completed and recorded", P, "Work recorded with quantities"))

    # R5 rates: contract rate card first, work order rate as the baseline for unseen vendors
    for li in inv.line_items:
        agreed = (contract_rates or {}).get(li.normalized_item)
        if agreed is None:
            agreed = next((w.unit_rate for w in wo.line_items if w.normalized_item == li.normalized_item), None)
        if agreed is not None and li.unit_rate is not None and abs(li.unit_rate - agreed) > 0.005:
            msg = f"{li.raw_description}: billed rate ${li.unit_rate:.2f} vs agreed ${agreed:.2f}"
            rules.append(_rule("R5_RATE", "Rate matches contract", R, msg))
            comps.append(FieldComparison(field_name=f"rate:{li.normalized_item}", wo_value=agreed,
                                         invoice_value=li.unit_rate, status=FieldStatus.PRESENT_CONFLICT))
            review.append(msg)
    if not any(r.rule_id == "R5_RATE" for r in rules):
        rules.append(_rule("R5_RATE", "Rate matches contract", P, "All billed rates match the agreed rates"))

    # R6 doubt: handwritten / field notes questioning the work
    doubt = DOUBT.search(all_text)
    if doubt:
        line = next((ln for ln in all_text.splitlines() if doubt.group(0).lower() in ln.lower()), doubt.group(0))
        msg = f"Note casts doubt on the work: '{line.strip()[:120]}'"
        rules.append(_rule("R6_DOUBT", "No unresolved field notes", R, msg, line.strip()[:200]))
        review.append(msg)
    else:
        rules.append(_rule("R6_DOUBT", "No unresolved field notes", P, "No questioning notes found"))

    # R7 scope and quantity: billed and stated counts must equal the authorised scope
    wo_items = {w.normalized_item: w for w in wo.line_items}
    for w in wo.line_items:
        if w.quantity is None:
            msg = f"Work order quantity for '{w.raw_description}' is unreadable"
            rules.append(_rule("R7_SCOPE", "Billed = authorised scope", R, msg))
            review.append(msg)
            continue
        b = next((i for i in inv.line_items if i.normalized_item == w.normalized_item), None)
        stated = notes_count(notes, w)
        bq = b.quantity if b else 0
        status = FieldStatus.PRESENT_MATCH if bq == w.quantity else FieldStatus.PRESENT_CONFLICT
        comps.append(FieldComparison(field_name=f"qty:{w.normalized_item}", wo_value=w.quantity, invoice_value=bq,
                                     status=status, evidence=f"notes state {stated}" if stated is not None else None))
        if bq and bq != w.quantity:
            dispute.append(f"{w.raw_description}: billed {bq:g}, authorised {w.quantity:g}")
        elif stated is not None and stated != w.quantity and not not_done:
            dispute.append(f"{w.raw_description}: notes state {stated:g}, authorised {w.quantity:g}")
        elif not bq and billed:
            dispute.append(f"{w.raw_description}: authorised {w.quantity:g}, none billed")
    for i in inv.line_items:
        if i.quantity and i.normalized_item not in wo_items:
            dispute.append(f"'{i.raw_description}' billed but not on the work order")
    partial = PARTIAL.search(notes)
    if partial and not not_done:
        dispute.append(f"Completion notes: '{partial.group(0)}'")
    if dispute:
        for d in dispute:
            rules.append(_rule("R7_SCOPE", "Billed = authorised scope", F, d))
    elif not any(r.rule_id == "R7_SCOPE" for r in rules):
        rules.append(_rule("R7_SCOPE", "Billed = authorised scope", P, "Quantities and items match the work order"))

    # R8 reading confidence
    conf = round(min(wo.overall_confidence, inv.overall_confidence), 3)
    if conf < AUTO_APPROVE_MIN_CONFIDENCE:
        msg = f"Document reading confidence {conf:.2f} below {AUTO_APPROVE_MIN_CONFIDENCE}"
        rules.append(_rule("R8_CONFIDENCE", "Documents read reliably", R, msg))
        review.append(msg)
    else:
        rules.append(_rule("R8_CONFIDENCE", "Documents read reliably", P, f"Reading confidence {conf:.2f}"))

    if review:
        cls, why = Classification.NEED_REVIEW, review
    elif not_done:
        cls, why = Classification.WORK_NOT_DONE, not_done
    elif dispute:
        cls, why = Classification.DISPUTE, dispute
    else:
        cls, why = Classification.AUTHORISED, ["Invoice matches the work order scope, quantities and agreed rates"]
    return Decision(cls, "; ".join(why), conf, rules, comps)


def compute_confidence(
    decision: Decision,
    ai_available: Optional[bool] = None,
    ai_agrees: Optional[bool] = None,
) -> float:
    """Compute a rule-based confidence score in [0.0, 1.0].

    - Authorised + AI second key verified: keeps base extraction confidence.
    - Authorised + Ollama/internet unavailable (ai_available is False): applies
      conservative rules-only multiplier (0.85x) so offline decisions are
      distinguishable and marginal extractions (< 0.706) drop below the 0.60 gate.
    - Need Review: penalizes base confidence by 0.15 per REVIEW rule.
    - Dispute / Work not done: high certainty in deterministic FAIL rules,
      penalized by 0.10 per co-occurring REVIEW rule.
    """
    base = max(0.0, min(1.0, float(decision.confidence)))
    review_hits = sum(1 for r in decision.rules if r.verdict == RuleVerdict.REVIEW)

    if decision.classification == Classification.AUTHORISED:
        if ai_available is False:
            score = base * 0.85
        elif ai_available is True and not ai_agrees:
            score = max(0.1 if base > 0 else 0.0, base - 0.15 * max(1, review_hits))
        else:
            score = base
    elif decision.classification == Classification.NEED_REVIEW:
        score = max(0.1 if base > 0 else 0.0, base - 0.15 * max(1, review_hits))
    else:
        score = max(0.1 if base > 0 else 0.0, base - 0.10 * review_hits)

    return round(max(0.0, min(1.0, score)), 3)


def check_confidence_gate(
    decision: Decision,
    confidence: float,
) -> tuple[Classification, Optional[RuleResult], Optional[str]]:
    """Enforce AUTO_APPROVE_MIN_CONFIDENCE on Authorised decisions."""
    if decision.classification == Classification.AUTHORISED and confidence < AUTO_APPROVE_MIN_CONFIDENCE:
        reason = (
            f"Rule-based confidence {confidence:.3f} is below "
            f"auto-approve threshold {AUTO_APPROVE_MIN_CONFIDENCE:.2f}"
        )
        rule = _rule("R8_CONFIDENCE_GATE", "Rule-based confidence gate", RuleVerdict.REVIEW, reason)
        return Classification.NEED_REVIEW, rule, f"{reason}; routed to review"
    return decision.classification, None, None


def build_rules_rationale(
    decision: Decision,
    offline_fallback: bool = False,
    new_confidence: Optional[float] = None,
) -> str:
    """Produce a deterministic rationale from the rules when Ollama/internet is unavailable."""
    if decision.classification == Classification.AUTHORISED:
        passed_ids = [r.rule_id for r in decision.rules if r.verdict == RuleVerdict.PASS and r.rule_id != "AI_SECOND_KEY"]
        base = decision.rationale or "Invoice matches the work order scope, quantities and agreed rates"
        if passed_ids:
            base = f"{base} (Verified rules: {', '.join(passed_ids)})"
        if offline_fallback:
            conf_note = f"; confidence={new_confidence:.3f}" if new_confidence is not None else ""
            return f"{base} | Rules-only fallback: Ollama/internet unavailable{conf_note}"
        return base

    flagged = [r.reason for r in decision.rules if r.verdict in (RuleVerdict.FAIL, RuleVerdict.REVIEW) and r.reason]
    return "; ".join(flagged) if flagged else decision.rationale
