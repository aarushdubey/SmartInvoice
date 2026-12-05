"""Case pipeline: one work order + one invoice -> classified, explained, audited case.

    read (text layer / OCR) -> extract fields -> security guard -> duplicate + rate-card lookups
    -> deterministic rules decide -> AI second key may only confirm or block an Authorised
    -> payment request (Authorised) or exception email -> save case + hash-chained audit entry

Plug-in slots: the team's own modules are used automatically when present, the built-in fallback otherwise.
    src.ingestion.extract(pdf_path, kind)          kind = "work_order" | "invoice"
        -> WorkOrderDoc | InvoiceDoc
    src.classification.classify(wo, inv, security, duplicate, contract_rates)
        -> pipeline.rules.Decision (or a (Classification, rationale) tuple)
Override with SMARTINVOICE_INGESTION / SMARTINVOICE_CLASSIFIER = "module:function".
If a plug-in raises, the fallback is used and the case records a warning (never a silent failure).
"""
from __future__ import annotations

import importlib
import inspect
import os
import re
import sqlite3
import tempfile
import time
import uuid
import zipfile
from concurrent.futures import ThreadPoolExecutor
from functools import lru_cache
from pathlib import Path
from typing import Callable, Optional

from .. import llm
from ..db import append_audit_log, create_batch_job, init_db, record_prior_invoice, save_case, update_batch_job
from ..models import CaseResult, CaseStatus, Classification, InvoiceDoc, RuleResult, RuleVerdict, WorkOrderDoc
from ..security import scan
from . import extract, outputs, reader, rules

REPO_ROOT = Path(__file__).resolve().parents[3]
DATA_ZIP = Path(os.getenv("SMARTINVOICE_DATA_ZIP", str(REPO_ROOT / "docs" / "Data and FAQs" / "data.zip")))
WORKERS = int(os.getenv("SMARTINVOICE_WORKERS", "4"))


def db_path() -> str:
    return os.getenv("SMARTINVOICE_DB_PATH", "smartinvoice.db")


def connect() -> sqlite3.Connection:
    conn = init_db(db_path())
    llm.ledger.ensure_schema(conn)
    return conn


# ---------------------------------------------------------------- plug-in slots
def _load(env: str, default: str) -> Optional[Callable]:
    spec = os.getenv(env, default)
    mod_name, _, fn = spec.partition(":")
    try:
        return getattr(importlib.import_module(mod_name), fn)
    except (ImportError, AttributeError):
        return None


@lru_cache(maxsize=None)
def ingestion_plugin() -> Optional[Callable]:
    return _load("SMARTINVOICE_INGESTION", "src.ingestion:extract")


@lru_cache(maxsize=None)
def classifier_plugin() -> Optional[Callable]:
    return _load("SMARTINVOICE_CLASSIFIER", "src.classification:classify")


def components() -> dict:
    return {"ingestion": "team module" if ingestion_plugin() else "built-in fallback",
            "classification": "team module" if classifier_plugin() else "built-in fallback"}


def _read(pdf: Path, kind: str, warnings: list[str]) -> WorkOrderDoc | InvoiceDoc:
    plug = ingestion_plugin()
    if plug:
        try:
            doc = plug(pdf, kind)
            if isinstance(doc, (WorkOrderDoc, InvoiceDoc)):
                return doc
            warnings.append(f"Ingestion module returned {type(doc).__name__}; used built-in reader")
        except Exception as e:  # noqa: BLE001 - a teammate module must never take the pipeline down
            warnings.append(f"Ingestion module failed on {pdf.name} ({e}); used built-in reader")
    text = reader.read_pdf(pdf)
    return extract.parse_work_order(text) if kind == "work_order" else extract.parse_invoice(text)


def _call_plugin(plug, wo, inv, security, duplicate, rates):
    try:
        n = len(inspect.signature(plug).parameters)
    except (TypeError, ValueError):
        n = 5
    return plug(wo, inv, security, duplicate, rates) if n >= 5 else plug(wo, inv, security)


def _db_gate(decision: rules.Decision, wo, inv, security, duplicate, rates) -> rules.Decision:
    """Two rule engines, one payment. Database facts a document-only classifier cannot see (duplicates, contract rate card) always gate payment."""
    ours = rules.classify(wo, inv, security, duplicate, rates)
    hits = [r for r in ours.rules if r.rule_id in ("R3_DUPLICATE", "R5_RATE") and r.verdict != RuleVerdict.PASS]
    if hits and decision.classification != Classification.NEED_REVIEW:
        decision.classification = Classification.NEED_REVIEW
        decision.rationale += " | " + "; ".join(r.reason for r in hits)
    decision.rules.extend(hits)
    if decision.classification == Classification.AUTHORISED and ours.classification != Classification.AUTHORISED:
        # payment needs BOTH rule engines to agree; otherwise the built-in engine's stricter verdict stands
        decision.classification = ours.classification
        decision.rationale = f"{ours.rationale} | Team classifier said Authorised; both engines must agree to pay"
        decision.rules.extend(r for r in ours.rules if r.verdict != RuleVerdict.PASS)
    return decision


def _classify(wo, inv, security, duplicate, rates, warnings: list[str]) -> rules.Decision:
    plug = classifier_plugin()
    if plug:
        try:
            out = _call_plugin(plug, wo, inv, security, duplicate, rates)
            if isinstance(out, rules.Decision):
                return _db_gate(out, wo, inv, security, duplicate, rates)
            if hasattr(out, "classification") and hasattr(out, "rationale"):
                d = rules.Decision(Classification(out.classification), str(out.rationale),
                                   float(getattr(out, "confidence", min(wo.overall_confidence, inv.overall_confidence))),
                                   list(getattr(out, "rules", []) or []), list(getattr(out, "comparisons", []) or []))
                return _db_gate(d, wo, inv, security, duplicate, rates)
            if isinstance(out, tuple) and len(out) >= 2:
                d = rules.Decision(Classification(out[0]), str(out[1]),
                                   min(wo.overall_confidence, inv.overall_confidence))
                return _db_gate(d, wo, inv, security, duplicate, rates)
            warnings.append("Classifier module returned an unknown shape; used built-in rules")
        except Exception as e:  # noqa: BLE001
            warnings.append(f"Classifier module failed ({e}); used built-in rules")
    return rules.classify(wo, inv, security, duplicate, rates)


# ---------------------------------------------------------------- duplicate check
def find_duplicate(conn: sqlite3.Connection, inv: InvoiceDoc, wo_number: str) -> Optional[dict]:
    """Same invoice number (same vendor) or same file already billed on ANOTHER work order *before* this one.
    Order-aware, so re-running a batch never flags the original as a duplicate of its own copy."""
    own = conn.execute("SELECT MIN(id) AS id FROM prior_invoices WHERE wo_number = ? AND invoice_number = ?",
                       (wo_number, inv.invoice_number or "")).fetchone()["id"]
    row = conn.execute(
        """SELECT * FROM prior_invoices
           WHERE wo_number != ? AND (? IS NULL OR id < ?)
             AND ((invoice_number = ? AND (? IS NULL OR vendor_id = ?)) OR document_sha256 = ?)
           ORDER BY id LIMIT 1""",
        (wo_number, own, own, inv.invoice_number, inv.issued_by_vendor_id, inv.issued_by_vendor_id,
         inv.sha256)).fetchone()
    return dict(row) if row else None


# ---------------------------------------------------------------- one pair
def extract_pair(wo_pdf: str | Path, inv_pdf: str | Path) -> tuple[WorkOrderDoc, InvoiceDoc, list[str], int]:
    """The slow part (PDF/OCR); safe to run in parallel."""
    t = time.perf_counter()
    warnings: list[str] = []
    wo = _read(Path(wo_pdf), "work_order", warnings)
    inv = _read(Path(inv_pdf), "invoice", warnings)
    if not wo.wo_number:
        m = re.search(r"WO-\d{3}-[A-Z]", Path(wo_pdf).stem.upper())
        wo.wo_number = m.group(0) if m else Path(wo_pdf).stem
        warnings.append("Work order number not found on the document; taken from the file name")
    return wo, inv, warnings, int((time.perf_counter() - t) * 1000)


def decide_pair(conn: sqlite3.Connection, wo: WorkOrderDoc, inv: InvoiceDoc,
                warnings: list[str] | None = None, read_ms: int = 0) -> CaseResult:
    """Fast, order-dependent part (duplicates, ids, DB writes)."""
    warnings = list(warnings or [])
    t = time.perf_counter()
    case_id = f"CASE-{wo.wo_number}-{inv.invoice_number or 'NOINV'}"
    security = scan(wo.raw_text_redacted, inv.raw_text_redacted)
    dup = find_duplicate(conn, inv, wo.wo_number)
    rates = outputs.contract_rates(conn, wo.assigned_vendor_id, wo.wo_date)
    decision = _classify(wo, inv, security, dup, rates, warnings)

    # Two-key: the AI is consulted only when money would move, and can only confirm or block.
    final, note = decision.classification, None
    ai_available: Optional[bool] = None
    ai_agrees: Optional[bool] = None
    if decision.classification == Classification.AUTHORISED:
        ai = llm.review(conn, wo.raw_text_redacted, inv.raw_text_redacted, case_id=case_id)
        decision.rules.append(ai.rule)
        final, note = llm.apply_second_key(decision.classification, ai)
        ai_available = ai.suggested is not None
        ai_agrees = ai.agrees_authorised
        if ai_available and ai_agrees:
            note = ai.rule.reason
    else:
        decision.rules.append(RuleResult(rule_id=llm.RULE_ID, rule_name="AI second key", verdict=RuleVerdict.PASS,
                                         reason="Not consulted: no payment proposed, the rules decision stands"))

    decision.classification = final
    new_confidence = rules.compute_confidence(decision, ai_available=ai_available, ai_agrees=ai_agrees)
    gated_cls, gate_rule, gate_note = rules.check_confidence_gate(decision, new_confidence)
    if gate_rule is not None:
        decision.rules.append(gate_rule)
        final = gated_cls
        decision.classification = final

    if ai_available is False:
        rationale = rules.build_rules_rationale(decision, offline_fallback=True, new_confidence=new_confidence)
    else:
        rationale = decision.rationale + (f" | {note}" if note else "")
    if gate_note:
        rationale += f" | {gate_note}"
    if warnings:
        rationale += " | Warnings: " + "; ".join(warnings)

    if inv.invoice_number:
        record_prior_invoice(conn, inv.issued_by_vendor_id or "UNKNOWN", inv.invoice_number, wo.wo_number,
                             inv.total_amount, inv.sha256)
    case = CaseResult(case_id=case_id, wo_number=wo.wo_number, invoice_number=inv.invoice_number,
                      status=CaseStatus.AUTHORISED if final == Classification.AUTHORISED else CaseStatus.EXCEPTION,
                      classification=final, rationale=rationale, overall_confidence=new_confidence,
                      work_order=wo, invoice=inv, comparisons=decision.comparisons, rules=decision.rules,
                      security=security)
    if final == Classification.AUTHORISED:
        try:
            case.payment_request = outputs.build_payment_request(conn, wo, inv)
            outputs.submit_to_sap(conn, case)
        except ValueError as e:  # e.g. amount missing -> cannot pay automatically
            case.classification, case.status = Classification.NEED_REVIEW, CaseStatus.EXCEPTION
            case.rationale += f" | Payment request could not be built ({e}); sent to review"
    outputs.send_exception_email(conn, case)
    save_case(conn, case)
    append_audit_log(conn, case_id, "PIPELINE", "CASE_DECIDED",
                     {"classification": case.classification.value, "rationale": case.rationale,
                      "rules": [r.model_dump(mode="json") for r in case.rules], "components": components()},
                     {"wo_sha256": wo.sha256, "inv_sha256": inv.sha256, "read_ms": read_ms,
                      "decide_ms": int((time.perf_counter() - t) * 1000),
                      "payment_request_id": case.payment_request.paymentRequestId if case.payment_request else None})
    return case


def process_pair(wo_pdf: str | Path, inv_pdf: str | Path, conn: sqlite3.Connection | None = None) -> CaseResult:
    own = conn is None
    conn = conn or connect()
    try:
        wo, inv, warnings, ms = extract_pair(wo_pdf, inv_pdf)
        return decide_pair(conn, wo, inv, warnings, ms)
    finally:
        if own:
            conn.close()


# ---------------------------------------------------------------- batches
def find_pairs(root: Path) -> list[tuple[Path, Path]]:
    pairs = []
    for inv in sorted(root.rglob("*_invoice.pdf")):
        wo = inv.with_name(inv.name.replace("_invoice.pdf", ".pdf"))
        if wo.exists():
            pairs.append((wo, inv))
    return pairs


def safe_extract(zip_path: Path, dest: Path) -> None:
    """Unzip without allowing paths that escape dest (zip-slip) or absurd sizes (zip bomb)."""
    with zipfile.ZipFile(zip_path) as z:
        total = 0
        for m in z.infolist():
            target = (dest / m.filename).resolve()
            if not str(target).startswith(str(dest.resolve())):
                raise ValueError(f"Unsafe path in zip: {m.filename}")
            total += m.file_size
            if total > 500 * 1024 * 1024:
                raise ValueError("Zip expands beyond 500 MB")
        z.extractall(dest)


def run_batch(pairs: list[tuple[Path, Path]], job_id: str | None = None, workers: int = WORKERS) -> list[CaseResult]:
    """Read/OCR in parallel (the slow part), then decide in work-order order so duplicate
    detection is deterministic. Progress and per-pair errors go to batch_jobs."""
    job_id = job_id or f"JOB-{uuid.uuid4().hex[:10]}"
    conn = connect()
    if not conn.execute("SELECT 1 FROM batch_jobs WHERE job_id = ?", (job_id,)).fetchone():
        create_batch_job(conn, job_id, len(pairs))
    update_batch_job(conn, job_id, "RUNNING", 0, 0, [])
    cases, errors = [], []

    def _safe_extract_pair(p):
        try:
            return extract_pair(*p)
        except Exception as e:  # noqa: BLE001 - one bad file must not stop the batch
            return e

    try:
        with ThreadPoolExecutor(max_workers=max(1, workers)) as pool:
            extracted = list(pool.map(_safe_extract_pair, pairs))
        order = sorted(range(len(pairs)), key=lambda i: str(pairs[i][0].name))
        for n, i in enumerate(order, 1):
            res = extracted[i]
            if isinstance(res, Exception):
                errors.append({"pair": pairs[i][0].name, "error": str(res)[:300]})
            else:
                try:
                    cases.append(decide_pair(conn, *res))
                except Exception as e:  # noqa: BLE001
                    errors.append({"pair": pairs[i][0].name, "error": str(e)[:300]})
            update_batch_job(conn, job_id, "RUNNING", n, len(errors), errors)
        update_batch_job(conn, job_id, "COMPLETED_WITH_ERRORS" if errors else "COMPLETED",
                         len(pairs), len(errors), errors)
    except Exception as e:  # noqa: BLE001
        update_batch_job(conn, job_id, "FAILED", len(cases), len(errors) + 1, errors + [{"error": str(e)[:300]}])
        raise
    finally:
        conn.close()
    return cases


def run_zip(zip_path: str | Path | None = None, job_id: str | None = None) -> list[CaseResult]:
    with tempfile.TemporaryDirectory() as tmp:
        safe_extract(Path(zip_path or DATA_ZIP), Path(tmp))
        return run_batch(find_pairs(Path(tmp)), job_id)


def agents_process_pair(wo_pdf: str | Path, inv_pdf: str | Path) -> CaseResult:
    """Alternative engine (ingestion.extractor + agents.orchestrator), kept for side-by-side scoring:
    python code/src/scorecard.py --pipeline src.pipeline:agents_process_pair"""
    from ..agents.orchestrator import process_pair as orchestrate_pair
    from ..ingestion.extractor import parse_invoice, parse_work_order
    wo_path, inv_path = Path(wo_pdf), Path(inv_pdf)
    wo = parse_work_order(wo_path.read_bytes(), filename=wo_path.name)
    inv = parse_invoice(inv_path.read_bytes(), filename=inv_path.name)
    return orchestrate_pair(wo, inv, conn=None, persist=False)
