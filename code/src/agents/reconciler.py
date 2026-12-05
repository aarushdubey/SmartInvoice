"""Scope and completion-note semantic reconciliation for Work Orders and Invoices."""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Optional

from ..ingestion.normalizer import normalize_service_name, replace_number_words
from ..models import InvoiceDoc, WorkOrderDoc

NO_WORK_RE = re.compile(
    r"\b(?:no\s+(?:work|maintenance|service|repairs?)\s+(?:was\s+|were\s+)?(?:done|performed|completed|carried\s+out)"
    r"|(?:work|service|maintenance)\s+(?:was\s+|were\s+)?not\s+(?:done|performed|completed)"
    r"|visit\s+(?:was\s+)?cancelled|visit\s+canceled"
    r"|zero\s+(?:sd\s+)?boxes?\s+serviced"
    r"|no\s+boxes?\s+maintained(?:\s+and\s+no\s+locks?\s+replaced)?)\b",
    re.I,
)

MISSING_QTY_RE = re.compile(
    r"\b(?:quantity\s+(?:was\s+)?not\s+recorded"
    r"|no\s+quantity\s+recorded"
    r"|no\s+unit\s+count\s+available"
    r"|count\s+(?:was\s+)?not\s+(?:recorded|available))\b",
    re.I,
)

AMBIGUITY_PATTERNS: list[tuple[str, re.Pattern[str]]] = [
    (
        "contradictory_addendum",
        re.compile(r"\b(?:addendum\s+states|may\s+instead\s+have\s+been\s+inspected\s+only)\b", re.I),
    ),
    (
        "mixed_non_contract_assets",
        re.compile(r"\b(?:unknown\s+number\s+of\s+staff\s+lockers|includes\s+an?\s+unknown\s+number)\b", re.I),
    ),
    (
        "branch_mismatch_uncertainty",
        re.compile(r"\b(?:may\s+belong\s+to\s+another\s+branch|wrong\s+branch|another\s+branch)\b", re.I),
    ),
    (
        "vague_quantity",
        re.compile(r"\b(?:approximately|several|various|unclear|uncertain|pending\s+verification)\b", re.I),
    ),
]

RATE_DISCREPANCY_NOTE_RE = re.compile(
    r"\bunit\s+rate\s+differs\s+from\s+(?:the\s+)?approved\s+rate\b",
    re.I,
)

DUPLICATE_NOTE_RE = re.compile(
    r"\b(?:invoice\s+number\s+was\s+also\s+used\s+on\s+a\s+prior\s+submission|already\s+used\s+on\s+a\s+prior)\b",
    re.I,
)

EXTRA_WORK_NOTE_RE = re.compile(
    r"\b(?:including\s+\d+\s+additional\s+units?|additional\s+units?\s+without)\b",
    re.I,
)


@dataclass
class ReconciliationResult:
    wo_counts: dict[str, float] = field(default_factory=dict)
    inv_note_counts: dict[str, float] = field(default_factory=dict)
    inv_billed_counts: dict[str, float] = field(default_factory=dict)
    inv_effective_counts: dict[str, float] = field(default_factory=dict)
    no_work_performed: bool = False
    missing_quantity_reported: bool = False
    rate_discrepancy_noted: bool = False
    duplicate_noted: bool = False
    extra_work_noted: bool = False
    ambiguities: list[str] = field(default_factory=list)
    evidence_quotes: list[str] = field(default_factory=list)


def _extract_counts_from_narrative(text: str) -> dict[str, float]:
    """
    Extract (normalized_item -> count) from narrative text after converting
    number words ('three', 'a dozen') to digits.
    """
    if not text:
        return {}
    norm = replace_number_words(text)
    counts: dict[str, float] = {}

    # Special handling for "Replaced 2 of the 5 specified locks" -> 2 locks replaced
    partial_m = re.search(
        r"\breplaced\s+(\d+(?:\.\d+)?)\s+of\s+(?:the\s+)?\d+\s+(?:specified\s+)?(?:dual[\s-]+custody\s+)?locks?\b",
        norm,
        re.I,
    )
    if partial_m:
        counts["LOCK_REPLACEMENT"] = float(partial_m.group(1))

    # Special handling for "only inspected 2 locks; no locks replaced"
    insp_m = re.search(r"\b(?:only\s+)?inspected\s+(\d+(?:\.\d+)?)\s+(?:dual[\s-]+custody\s+)?locks?\b", norm, re.I)
    if insp_m:
        counts["LOCK_INSPECTION"] = float(insp_m.group(1))

    # Box counts: "5 sd boxes", "3 safe deposit boxes", "4 boxes", "12 SD boxes"
    for m in re.finditer(
        r"\b(\d+(?:\.\d+)?)\s+(?:safe\s+deposit\s+|s\.?\s*d\.?\s+|deposit\s+)?box(?:es)?\b",
        norm,
        re.I,
    ):
        counts["SD_BOX"] = counts.get("SD_BOX", 0.0) + float(m.group(1))

    # Lock replacement counts (if not already captured by partial or inspection-only)
    if "LOCK_REPLACEMENT" not in counts and not re.search(r"\bno\s+locks?\s+replaced\b", norm, re.I):
        for m in re.finditer(
            r"\b(?:replaced|replace)\s+(\d+(?:\.\d+)?)\s+(?:dual[\s-]+custody\s+)?locks?\b",
            norm,
            re.I,
        ):
            counts["LOCK_REPLACEMENT"] = counts.get("LOCK_REPLACEMENT", 0.0) + float(m.group(1))

    return counts


def reconcile_scope(wo: WorkOrderDoc, inv: InvoiceDoc) -> ReconciliationResult:
    """Consolidate WO scope, invoice completion notes, and invoice billing line items."""
    res = ReconciliationResult()

    # 1. Work order requested counts (prefer structured line items; fallback to narrative)
    if wo.line_items:
        for li in wo.line_items:
            if li.quantity is not None:
                res.wo_counts[li.normalized_item] = res.wo_counts.get(li.normalized_item, 0.0) + li.quantity
    if not res.wo_counts and wo.description:
        res.wo_counts = _extract_counts_from_narrative(wo.description)

    # 2. Invoice billed line items
    for li in inv.line_items:
        if li.quantity is not None:
            res.inv_billed_counts[li.normalized_item] = (
                res.inv_billed_counts.get(li.normalized_item, 0.0) + li.quantity
            )

    # 3. Invoice completion notes
    notes = inv.completion_notes or ""
    if notes:
        res.evidence_quotes.append(f"Completion notes: '{notes[:220]}'")

    if NO_WORK_RE.search(notes):
        res.no_work_performed = True
    if MISSING_QTY_RE.search(notes):
        res.missing_quantity_reported = True
    if RATE_DISCREPANCY_NOTE_RE.search(notes):
        res.rate_discrepancy_noted = True
    if DUPLICATE_NOTE_RE.search(notes):
        res.duplicate_noted = True
    if EXTRA_WORK_NOTE_RE.search(notes):
        res.extra_work_noted = True

    for label, pat in AMBIGUITY_PATTERNS:
        m = pat.search(notes)
        if m:
            res.ambiguities.append(f"{label}: '{m.group(0)}'")

    res.inv_note_counts = _extract_counts_from_narrative(notes)

    # Effective invoice counts: combine billing line items + narrative notes
    # If completion notes explicitly report an inspection-only substitution, preserve it
    effective = dict(res.inv_billed_counts)
    for k, v in res.inv_note_counts.items():
        if k not in effective:
            effective[k] = v
    if "LOCK_INSPECTION" in res.inv_note_counts and "LOCK_REPLACEMENT" not in effective:
        effective["LOCK_INSPECTION"] = res.inv_note_counts["LOCK_INSPECTION"]

    res.inv_effective_counts = effective
    return res
