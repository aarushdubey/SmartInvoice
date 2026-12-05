"""Tests for Step 4: outcome.xlsx template preservation, Mock SAP idempotency, and Mock Mailbox."""

import io
import json
from pathlib import Path

import openpyxl
import pytest

from src.agents import process_pair
from src.db import init_db, verify_audit_chain
from src.integrations import (
    EXPECTED_HEADERS,
    export_outcome_workbook,
    list_mock_mailbox,
    list_mock_sap_requests,
    send_mock_exception_email,
    submit_mock_sap_payment,
)
from src.models import Classification, InvoiceDoc, LineItem, WorkOrderDoc


def test_outcome_xlsx_preserves_template_and_payment_json_rules(tmp_path: Path):
    conn = init_db(tmp_path / "int.db")
    try:
        wo_ok = WorkOrderDoc(
            wo_number="WO-101-A",
            description="Maintain 5 sd boxes",
            assigned_vendor_id="V-204",
            assigned_vendor_name="XYZ Corp",
            authorized_estimate=250.0,
            line_items=[LineItem(raw_description="SD box", normalized_item="SD_BOX", quantity=5, unit_rate=50.0, amount=250.0)],
            sha256="w1",
        )
        inv_ok = InvoiceDoc(
            invoice_number="INV-88901",
            invoice_date="2026-11-11",
            wo_reference="WO-101-A",
            issued_by_vendor_id="V-204",
            issued_by_name="XYZ Corp",
            completion_notes="Maintained 5 SD boxes.",
            line_items=[LineItem(raw_description="SD box", normalized_item="SD_BOX", quantity=5, unit_rate=50.0, amount=250.0)],
            total_amount=250.0,
            sha256="i1",
        )
        wo_bad = WorkOrderDoc(
            wo_number="WO-103-A",
            description="Maintain 6 sd boxes",
            assigned_vendor_id="V-204",
            assigned_vendor_name="XYZ Corp",
            authorized_estimate=300.0,
            line_items=[LineItem(raw_description="SD box", normalized_item="SD_BOX", quantity=6, unit_rate=50.0, amount=300.0)],
            sha256="w2",
        )
        inv_bad = InvoiceDoc(
            invoice_number="INV-88903",
            invoice_date="2026-11-13",
            wo_reference="WO-103-A",
            issued_by_vendor_id="V-204",
            issued_by_name="XYZ Corp",
            completion_notes="Serviced 4 boxes only.",
            line_items=[LineItem(raw_description="SD box", normalized_item="SD_BOX", quantity=4, unit_rate=50.0, amount=200.0)],
            total_amount=200.0,
            sha256="i2",
        )

        c_ok = process_pair(wo_ok, inv_ok, conn=conn)
        c_bad = process_pair(wo_bad, inv_bad, conn=conn)
        assert c_ok.classification == Classification.AUTHORISED
        assert c_bad.classification == Classification.DISPUTE

        xlsx_bytes = export_outcome_workbook([c_bad, c_ok])
        wb = openpyxl.load_workbook(io.BytesIO(xlsx_bytes))
        ws = wb.active
        headers = [ws.cell(row=1, column=i).value for i in range(1, 7)]
        assert headers == EXPECTED_HEADERS
        assert ws.max_row == 3

        # Row 2 = WO-101-A (Authorised -> valid JSON)
        assert ws.cell(row=2, column=1).value == "WO-101-A"
        assert ws.cell(row=2, column=4).value == "Authorised"
        pr_parsed = json.loads(ws.cell(row=2, column=6).value)
        assert pr_parsed["invoice"]["invoiceNumber"] == "INV-88901"

        # Row 3 = WO-103-A (Dispute -> blank payment JSON)
        assert ws.cell(row=3, column=1).value == "WO-103-A"
        assert ws.cell(row=3, column=4).value == "Dispute"
        assert (ws.cell(row=3, column=6).value or "") == ""

        # Mock SAP idempotency & non-Authorised refusal
        sap1 = submit_mock_sap_payment(conn, c_ok)
        sap2 = submit_mock_sap_payment(conn, c_ok)
        assert sap1["idempotent_replay"] is False
        assert sap2["idempotent_replay"] is True
        assert len(list_mock_sap_requests(conn)) == 1

        with pytest.raises(ValueError, match="Refused SAP payment request"):
            submit_mock_sap_payment(conn, c_bad)

        # Mock Mailbox for Dispute
        assert send_mock_exception_email(conn, c_ok) is None
        mail = send_mock_exception_email(conn, c_bad)
        assert mail is not None
        assert c_bad.case_id in mail["body"]
        assert len(list_mock_mailbox(conn)) == 1
        assert verify_audit_chain(conn) is True
    finally:
        conn.close()
