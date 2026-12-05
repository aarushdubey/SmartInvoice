"""Persistence and audit for ingestion. Idempotent by content hash, every step is hash-chain audited."""
from __future__ import annotations

from datetime import datetime, timezone
import json
import sqlite3
import uuid
from typing import Optional

from src.db import append_audit_log, create_batch_job, update_batch_job

from .results import BatchIngestion, IngestedDocument, IngestedPair


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _evidence_summary(doc) -> dict:
    return {name: {"value": field.value if name != "line_items" else f"{len(field.value)} lines",
                   "confidence": field.confidence, "snippet": field.source_snippet,
                   "page": field.bbox.page if field.bbox else None}
            for name, field in doc.field_evidence.items()}


class IngestionStore:
    def __init__(self, conn: sqlite3.Connection):
        self.conn = conn

    # -- documents -----------------------------------------------------------------
    def record_document(self, result: IngestedDocument, actor: str = "INGESTION_AGENT") -> str:
        """Store one ingested document (replacing an earlier read of identical bytes) and audit it."""
        key = result.sha256 or f"unreadable-{uuid.uuid4().hex[:12]}"
        self.conn.execute(
            "INSERT OR REPLACE INTO ingested_documents(sha256,doc_type,filename,ok,error_code,payload_json,created_at)"
            " VALUES(?,?,?,?,?,?,?)",
            (key, result.doc_type, result.filename, int(result.ok), result.error.code if result.error else None,
             result.model_dump_json(), _now()))
        self.conn.commit()
        audit_id = "ING-" + key[:12].upper()
        if result.ok:
            doc = result.doc
            append_audit_log(
                self.conn, audit_id, actor, "DOCUMENT_INGESTED",
                {"filename": result.filename, "sha256": key, "docType": result.doc_type, "ingestion": doc.ingestion.model_dump(),
                 "overallConfidence": doc.overall_confidence, "warnings": result.warnings,
                 "security": result.security.model_dump()},
                {"fields": _evidence_summary(doc)})
        else:
            append_audit_log(self.conn, audit_id, actor, "DOCUMENT_REJECTED",
                             {"filename": result.filename, "sha256": result.sha256, "docType": result.doc_type,
                              "code": result.error.code, "message": result.error.message}, {})
        return audit_id

    def get_document(self, sha256: str) -> Optional[IngestedDocument]:
        row = self.conn.execute("SELECT payload_json FROM ingested_documents WHERE sha256=?", (sha256,)).fetchone()
        return IngestedDocument.model_validate_json(row["payload_json"]) if row else None

    # -- pairs ---------------------------------------------------------------------
    def record_pair(self, pair: IngestedPair, job_id: Optional[str] = None, actor: str = "INGESTION_AGENT") -> str:
        pair_id = "PAIR-" + uuid.uuid4().hex[:12].upper()
        self.conn.execute(
            "INSERT INTO ingestion_pairs(pair_id,job_id,label,status,wo_sha256,inv_sha256,payload_json,created_at)"
            " VALUES(?,?,?,?,?,?,?,?)",
            (pair_id, job_id, pair.label, pair.status, pair.work_order.sha256 if pair.work_order else None,
             pair.invoice.sha256 if pair.invoice else None, pair.model_dump_json(), _now()))
        self.conn.commit()
        append_audit_log(
            self.conn, pair_id, actor, "PAIR_INGESTED",
            {"label": pair.label, "status": pair.status, "link": pair.link, "jobId": job_id,
             "workOrderSha256": pair.work_order.sha256 if pair.work_order else None,
             "invoiceSha256": pair.invoice.sha256 if pair.invoice else None,
             "workOrderNumber": pair.work_order.wo_number if pair.work_order else None,
             "invoiceNumber": pair.invoice.invoice_number if pair.invoice else None,
             "security": pair.security.model_dump()},
            {"issues": [i.model_dump() for i in pair.issues], "warnings": pair.warnings})
        return pair_id

    def get_pair(self, pair_id: str) -> Optional[IngestedPair]:
        row = self.conn.execute("SELECT payload_json FROM ingestion_pairs WHERE pair_id=?", (pair_id,)).fetchone()
        return IngestedPair.model_validate_json(row["payload_json"]) if row else None

    def job_pairs(self, job_id: str) -> list[dict]:
        rows = self.conn.execute(
            "SELECT pair_id,label,status,wo_sha256,inv_sha256 FROM ingestion_pairs WHERE job_id=? ORDER BY rowid", (job_id,))
        return [dict(r) for r in rows]

    # -- batches -------------------------------------------------------------------
    def record_pair_with_documents(self, pair: IngestedPair, job_id: Optional[str] = None) -> str:
        for doc in (pair.work_order, pair.invoice):
            if doc is None:
                continue
            is_wo = hasattr(doc, "wo_number")
            self.record_document(IngestedDocument(
                ok=True, sha256=doc.sha256, doc_type="WORK_ORDER" if is_wo else "INVOICE",
                work_order=doc if is_wo else None, invoice=None if is_wo else doc,
                warnings=doc.warnings, security=pair.security))
        return self.record_pair(pair, job_id)

    def persist_batch(self, batch: BatchIngestion, job_id: Optional[str] = None) -> list[str]:
        ids = [self.record_pair_with_documents(pair, job_id) for pair in batch.pairs]
        for issue in batch.rejected:
            self.record_document(IngestedDocument(ok=False, filename=issue.document, error=issue))
        append_audit_log(self.conn, job_id or "BATCH", "INGESTION_AGENT", "BATCH_INGESTED",
                         {"jobId": job_id, "summary": batch.summary, "pairs": len(batch.pairs)}, {})
        return ids

    def start_job(self, total_files: int) -> str:
        job_id = "JOB-" + uuid.uuid4().hex[:10].upper()
        create_batch_job(self.conn, job_id, total_files)
        return job_id

    def progress(self, job_id: str, status: str, done: int, failed: int, errors: list[dict]):
        update_batch_job(self.conn, job_id, status, done, failed, errors[:200])
