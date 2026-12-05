"""Unit tests for Pydantic schemas, SQLite WAL DB, synthetic seed data, and audit hash chain."""

from pathlib import Path

import pytest

from src.db import (
    append_audit_log,
    check_duplicate_invoice,
    create_batch_job,
    get_batch_job,
    get_case,
    init_db,
    list_cases,
    next_payment_request_id,
    record_prior_invoice,
    save_case,
    update_batch_job,
    verify_audit_chain,
)
from src.models import (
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


def test_classification_enum_has_exactly_four_official_values():
    assert {c.value for c in Classification} == {
        "Authorised",
        "Work not done",
        "Dispute",
        "Need Review",
    }


def test_payment_request_strict_schema():
    pr = PaymentRequest(
        paymentRequestId="PR-100001",
        currency="USD",
        invoice=PaymentInvoiceRef(invoiceNumber="INV-88901", invoiceDate="2026-11-11", amount=490.0),
        workOrder=PaymentWorkOrderRef(workOrderNumber="WO-101-A", description="Maintain 5 sd boxes"),
        vendor=PaymentVendorRef(vendorId="100045", vendorName="XYZ Corp"),
        payment=PaymentMethodDetails(paymentMethod="BANK_TRANSFER", paymentAmount=490.0),
    )
    dumped = pr.model_dump()
    assert set(dumped.keys()) == {
        "paymentRequestId",
        "currency",
        "invoice",
        "workOrder",
        "vendor",
        "payment",
    }


def test_init_db_wal_mode_and_seed_data(tmp_path: Path):
    db_file = tmp_path / "test_smartinvoice.db"
    conn = init_db(db_file)
    try:
        mode = conn.execute("PRAGMA journal_mode;").fetchone()[0]
        assert str(mode).lower() == "wal"

        supplier = conn.execute("SELECT * FROM suppliers WHERE vendor_id = 'V-204'").fetchone()
        assert supplier is not None
        assert supplier["vendor_name"] == "XYZ Corp"

        rates = conn.execute("SELECT normalized_item, unit_rate FROM rate_card_items").fetchall()
        rate_map = {r["normalized_item"]: r["unit_rate"] for r in rates}
        assert rate_map == {"SD_BOX": 50.0, "LOCK_REPLACEMENT": 120.0}
    finally:
        conn.close()


def test_save_case_and_duplicate_invoice_detection(tmp_path: Path):
    conn = init_db(tmp_path / "dup.db")
    try:
        record_prior_invoice(conn, "V-204", "INV-88901", "WO-101-A", 490.0, "sha_101")
        # Same WO is not a duplicate
        assert check_duplicate_invoice(conn, "V-204", "INV-88901", "sha_101", "WO-101-A") is None
        # Different WO reusing INV-88901 IS a duplicate
        dup = check_duplicate_invoice(conn, "V-204", "INV-88901", "sha_118", "WO-118-A")
        assert dup is not None
        assert dup["wo_number"] == "WO-101-A"

        case = CaseResult(
            case_id="CASE-WO-101-A",
            wo_number="WO-101-A",
            invoice_number="INV-88901",
            status=CaseStatus.AUTHORISED,
            classification=Classification.AUTHORISED,
            rationale="All 5 SD boxes and 2 locks matched WO-101-A.",
            overall_confidence=0.98,
            work_order=WorkOrderDoc(wo_number="WO-101-A", sha256="wo_sha"),
            invoice=InvoiceDoc(invoice_number="INV-88901", total_amount=490.0, sha256="inv_sha"),
        )
        save_case(conn, case)
        loaded = get_case(conn, "CASE-WO-101-A")
        assert loaded is not None
        assert loaded.classification == Classification.AUTHORISED
        assert len(list_cases(conn, "Authorised")) == 1
    finally:
        conn.close()


def test_idempotent_payment_request_ids(tmp_path: Path):
    conn = init_db(tmp_path / "pr.db")
    try:
        id1 = next_payment_request_id(conn, "WO-101-A", "INV-88901")
        id1_again = next_payment_request_id(conn, "WO-101-A", "INV-88901")
        id2 = next_payment_request_id(conn, "WO-105-A", "INV-88905")
        assert id1 == id1_again
        assert id1 != id2
    finally:
        conn.close()


def test_audit_log_hash_chain_and_tamper_detection(tmp_path: Path):
    conn = init_db(tmp_path / "audit.db")
    try:
        append_audit_log(conn, "CASE-1", "RULE_ENGINE", "CLASSIFIED", {"label": "Authorised"}, {"rule": "R4"})
        append_audit_log(conn, "CASE-1", "SAP_AGENT", "PAYMENT_CREATED", {"pr_id": "PR-100001"}, {"ok": True})
        assert verify_audit_chain(conn) is True

        # Simulate tampering
        conn.execute("UPDATE audit_logs SET actor = 'HACKER' WHERE log_id = 1")
        conn.commit()
        assert verify_audit_chain(conn) is False
    finally:
        conn.close()


def test_batch_job_lifecycle(tmp_path: Path):
    conn = init_db(tmp_path / "batch.db")
    try:
        create_batch_job(conn, "JOB-1", 1000)
        update_batch_job(conn, "JOB-1", "RUNNING", 250, 1, [{"wo": "WO-999", "error": "Corrupt PDF"}])
        job = get_batch_job(conn, "JOB-1")
        assert job is not None
        assert job["total_pairs"] == 1000
        assert job["processed_pairs"] == 250
        assert job["failed_pairs"] == 1
        assert job["errors"][0]["wo"] == "WO-999"
    finally:
        conn.close()
