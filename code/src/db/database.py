"""SQLite WAL database layer, synthetic master data seeding, and hash-chained audit logging."""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

from ..models import CaseResult

DEFAULT_DB_PATH = os.environ.get("SMARTINVOICE_DB_PATH", "smartinvoice.db")

SCHEMA_SQL = """
-- Synthetic Master Data Tables
CREATE TABLE IF NOT EXISTS suppliers (
    vendor_id TEXT PRIMARY KEY,
    sap_vendor_id TEXT NOT NULL,
    vendor_name TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'ACTIVE',
    payment_terms TEXT NOT NULL DEFAULT 'Net 30',
    payment_method TEXT NOT NULL DEFAULT 'BANK_TRANSFER',
    bank_account_last4 TEXT NOT NULL DEFAULT '7890'
);

CREATE TABLE IF NOT EXISTS contracts (
    contract_id TEXT PRIMARY KEY,
    vendor_id TEXT NOT NULL,
    valid_from TEXT NOT NULL,
    valid_to TEXT NOT NULL,
    currency TEXT NOT NULL DEFAULT 'USD',
    permitted_variance_pct REAL NOT NULL DEFAULT 0.0,
    FOREIGN KEY (vendor_id) REFERENCES suppliers(vendor_id)
);

CREATE TABLE IF NOT EXISTS rate_card_items (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    contract_id TEXT NOT NULL,
    normalized_item TEXT NOT NULL,
    display_name TEXT NOT NULL,
    unit_rate REAL NOT NULL,
    currency TEXT NOT NULL DEFAULT 'USD',
    UNIQUE (contract_id, normalized_item),
    FOREIGN KEY (contract_id) REFERENCES contracts(contract_id)
);

CREATE TABLE IF NOT EXISTS accounting_gl_mapping (
    service_category TEXT PRIMARY KEY,
    accounting_unit TEXT NOT NULL,
    gl_account TEXT NOT NULL,
    cost_center TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS contact_directory (
    role_key TEXT PRIMARY KEY,
    contact_name TEXT NOT NULL,
    email TEXT NOT NULL,
    description TEXT NOT NULL
);

-- Core Transactional & Audit Tables
CREATE TABLE IF NOT EXISTS cases (
    case_id TEXT PRIMARY KEY,
    wo_number TEXT NOT NULL,
    invoice_number TEXT,
    status TEXT NOT NULL,
    classification TEXT NOT NULL,
    rationale TEXT NOT NULL,
    overall_confidence REAL NOT NULL,
    wo_pdf_hash TEXT NOT NULL,
    inv_pdf_hash TEXT NOT NULL,
    payload_json TEXT NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_cases_wo_number ON cases(wo_number);
CREATE INDEX IF NOT EXISTS idx_cases_invoice_number ON cases(invoice_number);
CREATE INDEX IF NOT EXISTS idx_cases_classification ON cases(classification);

CREATE TABLE IF NOT EXISTS prior_invoices (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    vendor_id TEXT NOT NULL,
    invoice_number TEXT NOT NULL,
    wo_number TEXT NOT NULL,
    total_amount REAL,
    document_sha256 TEXT NOT NULL,
    recorded_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_prior_inv_lookup ON prior_invoices(vendor_id, invoice_number);
CREATE INDEX IF NOT EXISTS idx_prior_inv_num ON prior_invoices(invoice_number);
CREATE INDEX IF NOT EXISTS idx_prior_inv_hash ON prior_invoices(document_sha256);

CREATE TABLE IF NOT EXISTS payment_id_registry (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    wo_number TEXT NOT NULL,
    invoice_number TEXT NOT NULL,
    payment_request_id TEXT NOT NULL UNIQUE,
    created_at TEXT NOT NULL,
    UNIQUE (wo_number, invoice_number)
);

CREATE TABLE IF NOT EXISTS audit_logs (
    log_id INTEGER PRIMARY KEY AUTOINCREMENT,
    case_id TEXT NOT NULL,
    timestamp TEXT NOT NULL,
    actor TEXT NOT NULL,
    event_type TEXT NOT NULL,
    pii_redacted_payload_json TEXT NOT NULL,
    evidence_json TEXT NOT NULL,
    prev_hash TEXT NOT NULL,
    entry_hash TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_audit_case_id ON audit_logs(case_id);

CREATE TABLE IF NOT EXISTS batch_jobs (
    job_id TEXT PRIMARY KEY,
    status TEXT NOT NULL,
    total_pairs INTEGER NOT NULL DEFAULT 0,
    processed_pairs INTEGER NOT NULL DEFAULT 0,
    failed_pairs INTEGER NOT NULL DEFAULT 0,
    errors_json TEXT NOT NULL DEFAULT '[]',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS ingested_documents (
    sha256 TEXT PRIMARY KEY,
    doc_type TEXT NOT NULL,
    filename TEXT,
    ok INTEGER NOT NULL,
    error_code TEXT,
    payload_json TEXT NOT NULL,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_ingested_type ON ingested_documents(doc_type);

CREATE TABLE IF NOT EXISTS ingestion_pairs (
    pair_id TEXT PRIMARY KEY,
    job_id TEXT,
    label TEXT NOT NULL,
    status TEXT NOT NULL,
    wo_sha256 TEXT,
    inv_sha256 TEXT,
    payload_json TEXT NOT NULL,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_ingestion_pairs_job ON ingestion_pairs(job_id);
CREATE INDEX IF NOT EXISTS idx_ingestion_pairs_wo ON ingestion_pairs(wo_sha256);

CREATE TABLE IF NOT EXISTS mock_mailbox (
    email_id TEXT PRIMARY KEY,
    case_id TEXT NOT NULL,
    recipient_role TEXT NOT NULL,
    recipient_email TEXT NOT NULL,
    subject TEXT NOT NULL,
    body TEXT NOT NULL,
    sent_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS mock_sap_requests (
    payment_request_id TEXT PRIMARY KEY,
    case_id TEXT NOT NULL,
    payload_json TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'SUBMITTED',
    submitted_at TEXT NOT NULL
);
"""


def get_connection(db_path: str | Path = DEFAULT_DB_PATH) -> sqlite3.Connection:
    """Open a SQLite connection configured with WAL mode and foreign keys."""
    conn = sqlite3.connect(str(db_path), check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL;")
    conn.execute("PRAGMA foreign_keys=ON;")
    conn.execute("PRAGMA busy_timeout=5000;")
    return conn


def init_db(db_path: str | Path = DEFAULT_DB_PATH) -> sqlite3.Connection:
    """Initialize database schema and seed synthetic enterprise master data."""
    conn = get_connection(db_path)
    conn.executescript(SCHEMA_SQL)
    seed_synthetic_master_data(conn)
    conn.commit()
    return conn


def seed_synthetic_master_data(conn: sqlite3.Connection) -> None:
    """Idempotently seed synthetic Corrigo/SAP master data (zero real PII/credentials)."""
    conn.execute(
        """
        INSERT OR IGNORE INTO suppliers
            (vendor_id, sap_vendor_id, vendor_name, status, payment_terms, payment_method, bank_account_last4)
        VALUES (?, ?, ?, ?, ?, ?, ?)
        """,
        ("V-204", "100045", "XYZ Corp", "ACTIVE", "Net 30", "BANK_TRANSFER", "7890"),
    )

    conn.execute(
        """
        INSERT OR IGNORE INTO contracts
            (contract_id, vendor_id, valid_from, valid_to, currency, permitted_variance_pct)
        VALUES (?, ?, ?, ?, ?, ?)
        """,
        ("CTR-FAC-2026-01", "V-204", "2026-01-01", "2026-12-31", "USD", 0.0),
    )

    rate_items = [
        ("CTR-FAC-2026-01", "SD_BOX", "SD box maintenance", 50.00, "USD"),
        ("CTR-FAC-2026-01", "LOCK_REPLACEMENT", "Dual-custody lock replacement", 120.00, "USD"),
    ]
    conn.executemany(
        """
        INSERT OR IGNORE INTO rate_card_items
            (contract_id, normalized_item, display_name, unit_rate, currency)
        VALUES (?, ?, ?, ?, ?)
        """,
        rate_items,
    )

    conn.execute(
        """
        INSERT OR IGNORE INTO accounting_gl_mapping
            (service_category, accounting_unit, gl_account, cost_center)
        VALUES (?, ?, ?, ?)
        """,
        ("Preventive maintenance / Security assets", "AU-CORRIGO-01", "642100-FAC-SEC", "CC-BRANCH-VAULT"),
    )

    contacts = [
        ("VENDOR_BILLING", "XYZ Corp Service Desk", "billing-desk@xyz-synthetic.example", "Vendor billing inquiries"),
        ("FACILITIES_COORDINATOR", "Morgan Reed", "morgan.reed@abc-synthetic.example", "Work order scope & site access"),
        ("AP_SUPERVISOR", "AP Exceptions Team", "ap-exceptions@abc-synthetic.example", "Disputes & duplicate escalations"),
    ]
    conn.executemany(
        """
        INSERT OR IGNORE INTO contact_directory
            (role_key, contact_name, email, description)
        VALUES (?, ?, ?, ?)
        """,
        contacts,
    )


def save_case(conn: sqlite3.Connection, case_result: CaseResult) -> None:
    """Persist or update a processed CaseResult."""
    payload = case_result.model_dump_json()
    conn.execute(
        """
        INSERT INTO cases
            (case_id, wo_number, invoice_number, status, classification, rationale,
             overall_confidence, wo_pdf_hash, inv_pdf_hash, payload_json, created_at, updated_at)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(case_id) DO UPDATE SET
            status = excluded.status,
            classification = excluded.classification,
            rationale = excluded.rationale,
            overall_confidence = excluded.overall_confidence,
            payload_json = excluded.payload_json,
            updated_at = excluded.updated_at
        """,
        (
            case_result.case_id,
            case_result.wo_number,
            case_result.invoice_number,
            case_result.status.value,
            case_result.classification.value,
            case_result.rationale,
            case_result.overall_confidence,
            case_result.work_order.sha256,
            case_result.invoice.sha256,
            payload,
            case_result.created_at,
            case_result.updated_at,
        ),
    )
    conn.commit()


def get_case(conn: sqlite3.Connection, case_id: str) -> Optional[CaseResult]:
    row = conn.execute("SELECT payload_json FROM cases WHERE case_id = ?", (case_id,)).fetchone()
    if not row:
        return None
    return CaseResult.model_validate_json(row["payload_json"])


def list_cases(conn: sqlite3.Connection, classification: Optional[str] = None) -> list[CaseResult]:
    if classification:
        rows = conn.execute(
            "SELECT payload_json FROM cases WHERE classification = ? ORDER BY created_at DESC",
            (classification,),
        ).fetchall()
    else:
        rows = conn.execute("SELECT payload_json FROM cases ORDER BY created_at DESC").fetchall()
    return [CaseResult.model_validate_json(r["payload_json"]) for r in rows]


def check_duplicate_invoice(
    conn: sqlite3.Connection,
    vendor_id: Optional[str],
    invoice_number: Optional[str],
    doc_sha256: str,
    current_wo_number: str,
) -> Optional[dict[str, Any]]:
    """Return prior matching invoice record if invoice_number or document hash was used on another WO."""
    if invoice_number:
        if vendor_id:
            row = conn.execute(
                """
                SELECT * FROM prior_invoices
                WHERE invoice_number = ? AND vendor_id = ? AND wo_number != ?
                LIMIT 1
                """,
                (invoice_number, vendor_id, current_wo_number),
            ).fetchone()
        else:
            row = conn.execute(
                """
                SELECT * FROM prior_invoices
                WHERE invoice_number = ? AND wo_number != ?
                LIMIT 1
                """,
                (invoice_number, current_wo_number),
            ).fetchone()
        if row:
            return dict(row)

    if doc_sha256:
        row = conn.execute(
            """
            SELECT * FROM prior_invoices
            WHERE document_sha256 = ? AND wo_number != ?
            LIMIT 1
            """,
            (doc_sha256, current_wo_number),
        ).fetchone()
        if row:
            return dict(row)
    return None


def record_prior_invoice(
    conn: sqlite3.Connection,
    vendor_id: str,
    invoice_number: str,
    wo_number: str,
    total_amount: Optional[float],
    document_sha256: str,
) -> None:
    """Record a processed invoice in prior_invoices if not already logged for that WO."""
    existing = conn.execute(
        "SELECT id FROM prior_invoices WHERE wo_number = ? AND invoice_number = ?",
        (wo_number, invoice_number),
    ).fetchone()
    if existing:
        return
    conn.execute(
        """
        INSERT INTO prior_invoices
            (vendor_id, invoice_number, wo_number, total_amount, document_sha256, recorded_at)
        VALUES (?, ?, ?, ?, ?, ?)
        """,
        (
            vendor_id,
            invoice_number,
            wo_number,
            total_amount,
            document_sha256,
            datetime.now(timezone.utc).isoformat(),
        ),
    )
    conn.commit()


def next_payment_request_id(conn: sqlite3.Connection, wo_number: str, invoice_number: str) -> str:
    """Return an idempotent, globally unique paymentRequestId for (wo_number, invoice_number)."""
    row = conn.execute(
        "SELECT payment_request_id FROM payment_id_registry WHERE wo_number = ? AND invoice_number = ?",
        (wo_number, invoice_number),
    ).fetchone()
    if row:
        return str(row["payment_request_id"])

    count_row = conn.execute("SELECT COUNT(*) AS cnt FROM payment_id_registry").fetchone()
    seq = 100001 + int(count_row["cnt"])
    digest = hashlib.sha256(f"{wo_number}:{invoice_number}".encode("utf-8")).hexdigest()[:6].upper()
    pr_id = f"PR-{seq}-{digest}"
    conn.execute(
        """
        INSERT INTO payment_id_registry (wo_number, invoice_number, payment_request_id, created_at)
        VALUES (?, ?, ?, ?)
        """,
        (wo_number, invoice_number, pr_id, datetime.now(timezone.utc).isoformat()),
    )
    conn.commit()
    return pr_id


def append_audit_log(
    conn: sqlite3.Connection,
    case_id: str,
    actor: str,
    event_type: str,
    pii_redacted_payload: dict[str, Any],
    evidence: dict[str, Any],
) -> str:
    """Append a tamper-evident, SHA-256 hash-chained audit record."""
    last = conn.execute("SELECT entry_hash FROM audit_logs ORDER BY log_id DESC LIMIT 1").fetchone()
    prev_hash = str(last["entry_hash"]) if last else "GENESIS"
    ts = datetime.now(timezone.utc).isoformat()
    payload_str = json.dumps(pii_redacted_payload, sort_keys=True)
    evidence_str = json.dumps(evidence, sort_keys=True)
    chain_input = f"{prev_hash}|{case_id}|{ts}|{actor}|{event_type}|{payload_str}|{evidence_str}"
    entry_hash = hashlib.sha256(chain_input.encode("utf-8")).hexdigest()

    conn.execute(
        """
        INSERT INTO audit_logs
            (case_id, timestamp, actor, event_type, pii_redacted_payload_json, evidence_json, prev_hash, entry_hash)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (case_id, ts, actor, event_type, payload_str, evidence_str, prev_hash, entry_hash),
    )
    conn.commit()
    return entry_hash


def verify_audit_chain(conn: sqlite3.Connection) -> bool:
    """Verify integrity of the entire SHA-256 audit log chain."""
    rows = conn.execute("SELECT * FROM audit_logs ORDER BY log_id ASC").fetchall()
    expected_prev = "GENESIS"
    for r in rows:
        if r["prev_hash"] != expected_prev:
            return False
        chain_input = (
            f"{r['prev_hash']}|{r['case_id']}|{r['timestamp']}|{r['actor']}|"
            f"{r['event_type']}|{r['pii_redacted_payload_json']}|{r['evidence_json']}"
        )
        expected_hash = hashlib.sha256(chain_input.encode("utf-8")).hexdigest()
        if r["entry_hash"] != expected_hash:
            return False
        expected_prev = r["entry_hash"]
    return True


def create_batch_job(conn: sqlite3.Connection, job_id: str, total_pairs: int) -> None:
    now = datetime.now(timezone.utc).isoformat()
    conn.execute(
        """
        INSERT INTO batch_jobs (job_id, status, total_pairs, processed_pairs, failed_pairs, errors_json, created_at, updated_at)
        VALUES (?, 'QUEUED', ?, 0, 0, '[]', ?, ?)
        """,
        (job_id, total_pairs, now, now),
    )
    conn.commit()


def update_batch_job(
    conn: sqlite3.Connection,
    job_id: str,
    status: str,
    processed_pairs: int,
    failed_pairs: int,
    errors: list[dict[str, str]],
) -> None:
    conn.execute(
        """
        UPDATE batch_jobs
        SET status = ?, processed_pairs = ?, failed_pairs = ?, errors_json = ?, updated_at = ?
        WHERE job_id = ?
        """,
        (
            status,
            processed_pairs,
            failed_pairs,
            json.dumps(errors),
            datetime.now(timezone.utc).isoformat(),
            job_id,
        ),
    )
    conn.commit()


def get_batch_job(conn: sqlite3.Connection, job_id: str) -> Optional[dict[str, Any]]:
    row = conn.execute("SELECT * FROM batch_jobs WHERE job_id = ?", (job_id,)).fetchone()
    if not row:
        return None
    d = dict(row)
    d["errors"] = json.loads(d.pop("errors_json"))
    return d
