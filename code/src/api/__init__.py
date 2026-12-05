"""SmartInvoice AI HTTP API.  Run:  uvicorn src.api:app --host 0.0.0.0 --port 8080  (from code/)

Interactive docs at /docs. Every list endpoint is paginated; batches run in the background and are polled.
"""
from __future__ import annotations

import json
import os
import tempfile
import threading
import uuid
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

from fastapi import BackgroundTasks, Depends, FastAPI, HTTPException, Query, UploadFile
from fastapi.responses import FileResponse

from .. import llm, pipeline
from ..db import append_audit_log, create_batch_job, get_batch_job, get_case, get_connection, save_case, verify_audit_chain
from ..llm import ledger
from ..models import CaseStatus, Classification, HumanOverrideRequest
from ..pipeline import outputs

VERSION = "1.0.0"
MAX_UPLOAD_BYTES = int(os.getenv("SMARTINVOICE_MAX_UPLOAD_MB", "25")) * 1024 * 1024
MAX_PAGE = 500



@asynccontextmanager
async def lifespan(_app):
    pipeline.connect().close()          # create schema + seed synthetic master data once
    yield


app = FastAPI(title="SmartInvoice AI", version=VERSION, lifespan=lifespan,
              description="Work-order vs invoice validation: deterministic rules decide, AI only reads and explains.")


def db():
    conn = get_connection(pipeline.db_path())
    try:
        yield conn
    finally:
        conn.close()


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


# ---------------------------------------------------------------- health
@app.get("/health")
def health() -> dict:
    return {"status": "ok", "version": VERSION, "llm_mode": os.getenv("SMARTINVOICE_LLM_MODE", "offline"),
            "prompt_version": llm.PROMPT_VERSION, "components": pipeline.components()}


@app.get("/")
def root() -> dict:
    return {"service": "SmartInvoice AI", "docs": "/docs", "health": "/health"}


# ---------------------------------------------------------------- process
async def _save_pdf(upload: UploadFile, dest: Path) -> Path:
    data = await upload.read(MAX_UPLOAD_BYTES + 1)
    if len(data) > MAX_UPLOAD_BYTES:
        raise HTTPException(413, f"{upload.filename}: larger than {MAX_UPLOAD_BYTES // 1024 // 1024} MB")
    if not data.startswith(b"%PDF"):
        raise HTTPException(400, f"{upload.filename}: not a PDF")
    dest.write_bytes(data)
    return dest


@app.post("/api/cases")
async def process_case(work_order: UploadFile, invoice: UploadFile, conn=Depends(db)):
    """Upload one work-order PDF and its invoice PDF; returns the classified case."""
    with tempfile.TemporaryDirectory() as tmp:
        wo = await _save_pdf(work_order, Path(tmp) / "work_order.pdf")
        inv = await _save_pdf(invoice, Path(tmp) / "invoice.pdf")
        return pipeline.process_pair(wo, inv, conn)


def _run_job(job_id: str, zip_path: Optional[Path], cleanup: Optional[Path]) -> None:
    try:
        pipeline.run_zip(zip_path, job_id)
    except Exception:  # noqa: BLE001 - status already recorded as FAILED in batch_jobs
        pass
    finally:
        if cleanup:
            cleanup.unlink(missing_ok=True)


@app.post("/api/batches", status_code=202)
async def start_batch(background: BackgroundTasks, file: Optional[UploadFile] = None, conn=Depends(db)):
    """Start a batch from an uploaded zip of WO-xxx folders (or the provided sample data when no file).
    Returns at once with a job id; poll GET /api/batches/{job_id}."""
    job_id = f"JOB-{uuid.uuid4().hex[:10]}"
    zip_path = cleanup = None
    if file is not None:
        data = await file.read(200 * 1024 * 1024 + 1)
        if len(data) > 200 * 1024 * 1024 or not data.startswith(b"PK"):
            raise HTTPException(400, "Upload a .zip (max 200 MB)")
        fd, name = tempfile.mkstemp(suffix=".zip")
        os.close(fd)
        zip_path = cleanup = Path(name)
        zip_path.write_bytes(data)
    elif not pipeline.DATA_ZIP.exists():
        raise HTTPException(404, "Sample data.zip not found; upload a zip instead")
    create_batch_job(conn, job_id, 0)
    background.add_task(_run_job, job_id, zip_path, cleanup)
    return {"job_id": job_id, "status_url": f"/api/batches/{job_id}"}


@app.get("/api/batches/{job_id}")
def batch_status(job_id: str, conn=Depends(db)):
    job = get_batch_job(conn, job_id)
    if not job:
        raise HTTPException(404, "Batch job not found")
    return job


# ---------------------------------------------------------------- cases
def _case_rows(conn, classification: Optional[str], limit: int, offset: int):
    where, args = ("WHERE classification = ?", [classification]) if classification else ("", [])
    total = conn.execute(f"SELECT COUNT(*) FROM cases {where}", args).fetchone()[0]
    rows = conn.execute(
        f"""SELECT case_id, wo_number, invoice_number, status, classification, rationale, overall_confidence,
                   updated_at FROM cases {where} ORDER BY wo_number LIMIT ? OFFSET ?""",
        [*args, limit, offset]).fetchall()
    return total, [dict(r) for r in rows]


@app.get("/api/cases")
def list_cases(classification: Optional[Classification] = None, limit: int = Query(50, ge=1, le=MAX_PAGE),
               offset: int = Query(0, ge=0), conn=Depends(db)):
    total, items = _case_rows(conn, classification.value if classification else None, limit, offset)
    return {"total": total, "limit": limit, "offset": offset, "items": items}


@app.get("/api/stats")
def stats(conn=Depends(db)):
    counts = dict(conn.execute("SELECT classification, COUNT(*) FROM cases GROUP BY classification").fetchall())
    paid = conn.execute("SELECT COUNT(*) FROM mock_sap_requests").fetchone()[0]
    ai = conn.execute("SELECT COUNT(*), SUM(cache_hit), AVG(latency_ms) FROM llm_calls").fetchone()
    return {"cases": sum(counts.values()), "by_classification": counts, "payment_requests": paid,
            "ai_calls": ai[0], "ai_cache_hits": ai[1] or 0, "ai_avg_latency_ms": round(ai[2] or 0)}


@app.get("/api/cases/{case_id}")
def case_detail(case_id: str, conn=Depends(db)):
    case = get_case(conn, case_id)
    if not case:
        raise HTTPException(404, "Case not found")
    audit = [dict(r) for r in conn.execute(
        "SELECT log_id, timestamp, actor, event_type, pii_redacted_payload_json, entry_hash FROM audit_logs "
        "WHERE case_id = ? ORDER BY log_id", (case_id,)).fetchall()]
    for a in audit:
        a["payload"] = json.loads(a.pop("pii_redacted_payload_json"))
    return {"case": case, "audit": audit, "ai_calls": ledger.list_calls(conn, case_id=case_id)}


@app.post("/api/cases/{case_id}/override")
def override(case_id: str, req: HumanOverrideRequest, conn=Depends(db)):
    """Human-in-the-loop decision. Recorded in the hash-chained audit log with reviewer and reason."""
    case = get_case(conn, case_id)
    if not case:
        raise HTTPException(404, "Case not found")
    before = case.classification
    case.classification = req.new_classification
    case.status = CaseStatus.OVERRIDDEN
    case.rationale = f"{case.rationale} | OVERRIDDEN by {req.reviewer_name}: {req.override_reason}"
    case.updated_at = _now()
    if req.new_classification == Classification.AUTHORISED and not case.payment_request:
        try:
            case.payment_request = outputs.build_payment_request(conn, case.work_order, case.invoice)
        except ValueError as e:
            raise HTTPException(422, f"Cannot authorise: payment request invalid ({e})")
        outputs.submit_to_sap(conn, case)
    elif req.new_classification != Classification.AUTHORISED and case.payment_request:
        conn.execute("UPDATE mock_sap_requests SET status = 'CANCELLED' WHERE payment_request_id = ?",
                     (case.payment_request.paymentRequestId,))
        case.payment_request = None
    outputs.send_exception_email(conn, case)
    save_case(conn, case)
    append_audit_log(conn, case_id, f"HUMAN:{req.reviewer_name}", "HUMAN_OVERRIDE",
                     {"from": before.value, "to": req.new_classification.value, "reason": req.override_reason},
                     {"payment_request_id": case.payment_request.paymentRequestId if case.payment_request else None})
    return case


# ---------------------------------------------------------------- outputs
@app.get("/api/export/outcome.xlsx")
def export_outcome(conn=Depends(db)):
    rows = conn.execute("SELECT payload_json FROM cases ORDER BY wo_number").fetchall()
    from ..models import CaseResult
    cases = [CaseResult.model_validate_json(r[0]) for r in rows]
    path = Path(tempfile.gettempdir()) / f"outcome-{uuid.uuid4().hex[:6]}.xlsx"
    outputs.export_outcome_xlsx(cases, path)
    return FileResponse(path, filename="outcome.xlsx",
                        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")


@app.get("/api/payment-requests")
def payment_requests(limit: int = Query(50, ge=1, le=MAX_PAGE), offset: int = Query(0, ge=0), conn=Depends(db)):
    rows = conn.execute("SELECT * FROM mock_sap_requests ORDER BY submitted_at DESC LIMIT ? OFFSET ?",
                        (limit, offset)).fetchall()
    return {"items": [{**dict(r), "payload": json.loads(r["payload_json"])} for r in rows]}


@app.get("/api/mailbox")
def mailbox(limit: int = Query(50, ge=1, le=MAX_PAGE), offset: int = Query(0, ge=0), conn=Depends(db)):
    rows = conn.execute("SELECT * FROM mock_mailbox ORDER BY sent_at DESC LIMIT ? OFFSET ?",
                        (limit, offset)).fetchall()
    return {"items": [dict(r) for r in rows]}


# ---------------------------------------------------------------- audit + AI ledger
@app.get("/api/audit/verify")
def audit_verify(conn=Depends(db)):
    n = conn.execute("SELECT COUNT(*) FROM audit_logs").fetchone()[0]
    return {"entries": n, "chain_valid": verify_audit_chain(conn)}


@app.get("/api/ai-ledger")
def ai_ledger(case_id: Optional[str] = None, limit: int = Query(50, ge=1, le=MAX_PAGE),
              offset: int = Query(0, ge=0), conn=Depends(db)):
    return {"prompt_version": llm.PROMPT_VERSION, "prompt_sha256": llm.PROMPT_SHA256,
            "items": ledger.list_calls(conn, case_id=case_id, limit=limit, offset=offset)}


@app.get("/api/ai-ledger/{call_id}")
def ai_ledger_call(call_id: str, conn=Depends(db)):
    call = ledger.get_call(conn, call_id)
    if not call:
        raise HTTPException(404, "AI call not found")
    return call


_replay_lock = threading.Lock()


@app.post("/api/ai-ledger/{call_id}/replay")
def ai_ledger_replay(call_id: str, conn=Depends(db)):
    """Re-run a recorded AI call with the stored prompt and settings and report whether the answer is identical."""
    if os.getenv("SMARTINVOICE_LLM_MODE", "offline") != "ollama":
        raise HTTPException(409, "AI reviewer is offline (SMARTINVOICE_LLM_MODE=offline); nothing to replay against")
    if not ledger.get_call(conn, call_id):
        raise HTTPException(404, "AI call not found")
    with _replay_lock:
        return llm.replay(conn, call_id)


@app.get("/api/master-data")
def master_data(conn=Depends(db)):
    tables = ("suppliers", "contracts", "rate_card_items", "accounting_gl_mapping", "contact_directory")
    return {t: [dict(r) for r in conn.execute(f"SELECT * FROM {t}").fetchall()] for t in tables}

