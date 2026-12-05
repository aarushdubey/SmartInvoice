"""HTTP surface for ingestion. Uploads are size-capped while streaming and never touch the disk."""
from __future__ import annotations

import os
import threading
from typing import Optional

from fastapi import FastAPI, File, HTTPException, Query, Request, UploadFile
from fastapi.responses import JSONResponse

from src.db import get_batch_job, get_connection, init_db, verify_audit_chain
from src.ingestion import LIMITS, IngestionEngine, IngestionError, IngestionStore, read_archive
from src.ingestion.results import IngestedDocument

DB_PATH = os.environ.get("SMARTINVOICE_DB_PATH", "smartinvoice.db")
CHUNK = 1024 * 1024


async def read_capped(upload: UploadFile, limit: int, what: str) -> bytes:
    """Read an upload in chunks and stop as soon as it exceeds the limit."""
    data = bytearray()
    while chunk := await upload.read(CHUNK):
        data.extend(chunk)
        if len(data) > limit:
            raise HTTPException(413, f"{what} exceeds the {limit // (1024 * 1024)} MiB limit.")
    if not data:
        raise HTTPException(400, f"{what} is empty.")
    return bytes(data)


def create_app(db_path: Optional[str] = None, engine: Optional[IngestionEngine] = None) -> FastAPI:
    path = db_path or DB_PATH
    init_db(path).close()
    engine = engine or IngestionEngine()
    app = FastAPI(title="SmartInvoice ingestion", version="1.0")

    def store() -> tuple:
        conn = get_connection(path)
        return conn, IngestionStore(conn)

    @app.exception_handler(IngestionError)
    async def ingestion_error(_: Request, exc: IngestionError):
        status = 413 if "TOO_LARGE" in exc.code or exc.code == "ARCHIVE_TOO_MANY_FILES" else 422
        return JSONResponse({"error": {"code": exc.code, "message": exc.message}}, status_code=status)

    @app.get("/health")
    def health():
        from src.ingestion.ocr import get_backend
        backend = get_backend()
        return {"status": "ok", "ocr": backend.name if backend else "unavailable",
                "limits": {"maxFileMiB": LIMITS.SI_MAX_FILE_BYTES // (1024 * 1024), "maxPages": LIMITS.SI_MAX_PAGES}}

    def persist(result: IngestedDocument):
        conn, st = store()
        try:
            st.record_document(result)
        finally:
            conn.close()

    @app.post("/api/ingest/document")
    async def ingest_one(file: UploadFile = File(...), expected: Optional[str] = Query(None, pattern="^(invoice|work_order)$")):
        """One PDF or image. `expected` rejects a file uploaded into the wrong slot."""
        data = await read_capped(file, LIMITS.SI_MAX_FILE_BYTES, "The file")
        result = engine.ingest_document(data, file.filename, expected)
        persist(result)
        return JSONResponse(result.model_dump(mode="json"), status_code=200 if result.ok else 422)

    @app.post("/api/ingest/pair")
    async def ingest_pair(work_order: UploadFile = File(...), invoice: UploadFile = File(...)):
        wo = await read_capped(work_order, LIMITS.SI_MAX_FILE_BYTES, "The work order")
        inv = await read_capped(invoice, LIMITS.SI_MAX_FILE_BYTES, "The invoice")
        pair = engine.ingest_pair(wo, inv)
        conn, st = store()
        try:
            pair_id = st.record_pair_with_documents(pair)
        finally:
            conn.close()
        return JSONResponse({"pairId": pair_id, **pair.model_dump(mode="json")}, status_code=200 if pair.status != "FAILED" else 422)

    @app.post("/api/ingest/files")
    async def ingest_files(files: list[UploadFile] = File(...)):
        """Any mix of PDFs and images. Content decides invoice vs work order, and invoices are matched to work
        orders by the work-order number they cite."""
        if len(files) > 200:
            raise HTTPException(413, "Upload at most 200 files per request. Use the ZIP endpoint for more.")
        loaded = [(f.filename or f"file-{i}", await read_capped(f, LIMITS.SI_MAX_FILE_BYTES, f.filename or "A file"))
                  for i, f in enumerate(files)]
        batch = engine.ingest_files(loaded)
        conn, st = store()
        try:
            ids = st.persist_batch(batch)
        finally:
            conn.close()
        return {"pairIds": ids, **batch.model_dump(mode="json")}

    def run_job(job_id: str, data: bytes):
        conn = get_connection(path)
        st = IngestionStore(conn)
        errors: list[dict] = []
        try:
            st.progress(job_id, "RUNNING", 0, 0, errors)
            last = [0]

            def tick(done: int, total: int):
                if done - last[0] >= max(1, total // 20) or done == total:
                    last[0] = done
                    st.progress(job_id, "RUNNING", done, 0, errors)

            batch = engine.ingest_archive(data, tick)
            st.persist_batch(batch, job_id)
            errors = [i.model_dump() for i in batch.rejected] + [
                {"code": i.code, "message": i.message, "document": i.document or p.label}
                for p in batch.pairs if p.status == "FAILED" for i in p.issues]
            failed = sum(p.status == "FAILED" for p in batch.pairs) + len(batch.rejected)
            st.progress(job_id, "COMPLETED_WITH_ERRORS" if failed else "COMPLETED", len(batch.pairs), failed, errors)
        except IngestionError as exc:
            st.progress(job_id, "FAILED", 0, 0, [{"code": exc.code, "message": exc.message}])
        except Exception:
            st.progress(job_id, "FAILED", 0, 0, [{"code": "INTERNAL", "message": "Batch ingestion failed."}])
        finally:
            conn.close()

    @app.post("/api/ingest/batch", status_code=202)
    async def ingest_batch(archive: UploadFile = File(...)):
        """A ZIP of folders (one work order and one invoice each) or loose files. Returns a job to poll."""
        data = await read_capped(archive, LIMITS.SI_MAX_ARCHIVE_BYTES, "The archive")
        read_archive(data)  # fail fast on a corrupt or abusive archive before queueing
        conn, st = store()
        try:
            job_id = st.start_job(0)
        finally:
            conn.close()
        threading.Thread(target=run_job, args=(job_id, data), daemon=True).start()
        return {"jobId": job_id, "status": "QUEUED", "poll": f"/api/ingest/jobs/{job_id}"}

    @app.get("/api/ingest/jobs/{job_id}")
    def job(job_id: str):
        conn, st = store()
        try:
            record = get_batch_job(conn, job_id)
            if record is None:
                raise HTTPException(404, "Unknown job.")
            return {**record, "pairs": st.job_pairs(job_id)}
        finally:
            conn.close()

    @app.get("/api/ingest/pairs/{pair_id}")
    def pair(pair_id: str):
        conn, st = store()
        try:
            found = st.get_pair(pair_id)
            if found is None:
                raise HTTPException(404, "Unknown pair.")
            return found.model_dump(mode="json")
        finally:
            conn.close()

    @app.get("/api/ingest/documents/{sha256}")
    def document(sha256: str):
        conn, st = store()
        try:
            found = st.get_document(sha256)
            if found is None:
                raise HTTPException(404, "Unknown document.")
            return found.model_dump(mode="json")
        finally:
            conn.close()

    @app.get("/api/audit/verify")
    def verify():
        conn = get_connection(path)
        try:
            return {"intact": verify_audit_chain(conn)}
        finally:
            conn.close()

    return app

