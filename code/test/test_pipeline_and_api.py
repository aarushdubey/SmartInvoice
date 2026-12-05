"""End-to-end: pipeline classifies real fixture PDFs, the API serves cases, overrides, exports and audit.
Runs offline (rules-only AI mode) and uses only text-layer PDFs, so no OCR engine is needed."""
import io
import json
import zipfile
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from openpyxl import load_workbook

from src.models import Classification, InvoiceDoc, LineItem, SecurityCheckResult, WorkOrderDoc
from src.pipeline import rules

UNSEEN = Path(__file__).resolve().parent / "fixtures" / "unseen"


def pair(case: str) -> tuple[Path, Path]:
    return UNSEEN / case / f"{case}.pdf", UNSEEN / case / f"{case}_invoice.pdf"


@pytest.fixture()
def env(tmp_path, monkeypatch):
    monkeypatch.setenv("SMARTINVOICE_DB_PATH", str(tmp_path / "t.db"))
    monkeypatch.setenv("SMARTINVOICE_LLM_MODE", "offline")
    return tmp_path


@pytest.fixture()
def client(env):
    from src.api import app
    with TestClient(app) as c:
        yield c


# ---------------------------------------------------------------- rules (unit)
def _wo(qty=5, rate=50.0):
    return WorkOrderDoc(wo_number="WO-900-A", assigned_vendor_id="V-1", raw_text_redacted="Maintain sd boxes",
                        line_items=[LineItem(raw_description="SD box maintenance", normalized_item="SD_BOX",
                                             quantity=qty, unit_rate=rate, amount=qty * rate)])


def _inv(qty=5, rate=50.0, notes="Maintained 5 SD boxes."):
    return InvoiceDoc(invoice_number="INV-1", wo_reference="WO-900-A", issued_by_vendor_id="V-1",
                      completion_notes=notes, raw_text_redacted=notes, total_amount=(qty or 0) * rate,
                      line_items=[LineItem(raw_description="SD box maintenance", normalized_item="SD_BOX",
                                           quantity=qty, unit_rate=rate, amount=(qty or 0) * rate)])


def decide(wo, inv, **kw):
    return rules.classify(wo, inv, SecurityCheckResult(), **kw).classification


def test_rules_matching_invoice_is_authorised():
    assert decide(_wo(), _inv()) == Classification.AUTHORISED


def test_rules_number_words_count():
    assert decide(_wo(12), _inv(12, notes="Completed maintenance on a dozen SD boxes.")) == Classification.AUTHORISED
    assert decide(_wo(8), _inv(8, notes="Serviced half a dozen deposit boxes.")) == Classification.DISPUTE


def test_rules_over_billing_is_dispute():
    assert decide(_wo(5), _inv(7, notes="Completed 7 SD boxes.")) == Classification.DISPUTE


def test_rules_nothing_done_is_work_not_done():
    assert decide(_wo(), _inv(0, notes="Visit cancelled.")) == Classification.WORK_NOT_DONE
    assert decide(_wo(), _inv(None, notes="Quantity was not recorded.")) == Classification.WORK_NOT_DONE


def test_rules_rate_change_and_duplicate_and_wrong_reference_need_review():
    assert decide(_wo(), _inv(rate=65.0)) == Classification.NEED_REVIEW
    assert decide(_wo(), _inv(), contract_rates={"SD_BOX": 45.0}) == Classification.NEED_REVIEW
    assert decide(_wo(), _inv(), duplicate={"wo_number": "WO-101-A"}) == Classification.NEED_REVIEW
    inv = _inv()
    inv.wo_reference = "WO-999-A"
    assert decide(_wo(), inv) == Classification.NEED_REVIEW


def test_rules_security_flag_never_pays():
    sec = SecurityCheckResult(injection_detected=True, findings=["instruction_override"])
    assert rules.classify(_wo(), _inv(), sec).classification == Classification.NEED_REVIEW


# ---------------------------------------------------------------- pipeline
@pytest.mark.parametrize("case", ["WO-201-A", "WO-203-A", "WO-204-A", "WO-206-A", "WO-207-A",
                                  "WO-209-A", "WO-210-A", "WO-211-A", "WO-214-A"])
def test_pipeline_on_unseen_text_pdfs(env, case):
    from src.pipeline import process_pair
    expected = json.loads((UNSEEN / "expected.json").read_text())[case]["expected"]
    result = process_pair(*pair(case))
    assert result.classification.value == expected, result.rationale
    assert (result.payment_request is not None) == (expected == "Authorised")


def test_payment_request_matches_template_shape(env):
    from src.pipeline import process_pair
    pr = process_pair(*pair("WO-201-A")).payment_request.model_dump()
    template = json.loads((Path(__file__).resolve().parents[2] / "docs" / "Data and FAQs" /
                           "payment-request-template.json").read_text()) if (Path(__file__).resolve().parents[2] / "docs" / "Data and FAQs" / "payment-request-template.json").exists() else None
    keys = {"paymentRequestId", "currency", "invoice", "workOrder", "vendor", "payment"}
    assert set(pr) == keys
    if template:
        assert {k: set(v) if isinstance(v, dict) else None for k, v in pr.items()} == \
               {k: set(v) if isinstance(v, dict) else None for k, v in template.items()}
    assert pr["payment"]["paymentAmount"] == pr["invoice"]["amount"] > 0


def test_same_invoice_on_second_work_order_is_duplicate_but_rerun_is_not(env, tmp_path):
    from src.pipeline import connect, decide_pair, extract_pair
    conn = connect()
    wo, inv, w, ms = extract_pair(*pair("WO-201-A"))
    first = decide_pair(conn, wo, inv, w, ms)
    assert first.classification == Classification.AUTHORISED
    wo2 = wo.model_copy(update={"wo_number": "WO-299-A"})
    inv2 = inv.model_copy(update={"wo_reference": "WO-299-A"})
    assert decide_pair(conn, wo2, inv2).classification == Classification.NEED_REVIEW
    assert decide_pair(conn, wo, inv).classification == Classification.AUTHORISED   # original stays clean
    conn.close()


def test_teammate_plugin_is_used_and_failure_falls_back(env, monkeypatch):
    import src.pipeline as p
    calls = []

    def broken(path, kind):
        calls.append(kind)
        raise RuntimeError("boom")

    monkeypatch.setattr(p, "ingestion_plugin", lambda: broken)
    case = p.process_pair(*pair("WO-201-A"))
    assert calls and case.classification == Classification.AUTHORISED
    assert "Ingestion module failed" in case.rationale


# ---------------------------------------------------------------- API
def upload(client, case):
    wo, inv = pair(case)
    return client.post("/api/cases", files={"work_order": (wo.name, wo.read_bytes(), "application/pdf"),
                                             "invoice": (inv.name, inv.read_bytes(), "application/pdf")})


def test_api_health_and_root(client):
    assert client.get("/").status_code == 200
    h = client.get("/health").json()
    assert h["status"] == "ok" and h["llm_mode"] == "offline"


def test_api_rejects_non_pdf(client):
    r = client.post("/api/cases", files={"work_order": ("a.pdf", b"hello", "application/pdf"),
                                         "invoice": ("b.pdf", b"hello", "application/pdf")})
    assert r.status_code == 400


def test_api_process_list_detail_override_export_audit(client):
    r = upload(client, "WO-201-A")
    assert r.status_code == 200 and r.json()["classification"] == "Authorised"
    upload(client, "WO-204-A")
    listing = client.get("/api/cases", params={"limit": 1}).json()
    assert listing["total"] == 2 and len(listing["items"]) == 1
    wnd = client.get("/api/cases", params={"classification": "Work not done"}).json()["items"][0]

    detail = client.get(f"/api/cases/{wnd['case_id']}").json()
    assert detail["case"]["rules"] and detail["audit"][0]["event_type"] == "CASE_DECIDED"
    assert client.get("/api/mailbox").json()["items"]

    bad = client.post(f"/api/cases/{wnd['case_id']}/override", json={"new_classification": "Dispute",
                                                                      "reviewer_name": "A", "override_reason": "x"})
    assert bad.status_code == 422          # reason and reviewer are mandatory
    ok = client.post(f"/api/cases/{wnd['case_id']}/override",
                     json={"new_classification": "Dispute", "reviewer_name": "AP Reviewer",
                           "override_reason": "Vendor confirmed partial visit"})
    assert ok.status_code == 200 and ok.json()["status"] == "OVERRIDDEN"

    audit = client.get("/api/audit/verify").json()
    assert audit["chain_valid"] and audit["entries"] >= 3
    assert len(client.get("/api/payment-requests").json()["items"]) == 1

    x = client.get("/api/export/outcome.xlsx")
    ws = load_workbook(io.BytesIO(x.content)).active
    assert [c.value for c in ws[1]] == ["WO#", "Description", "Completion Notes", "Classification",
                                        "Classification rationale", "Payment Request(JSON)"]
    assert ws.max_row == 3


def test_api_batch_job_from_zip(client):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        for case in ("WO-201-A", "WO-207-A"):
            for f in pair(case):
                z.write(f, f"{case}/{f.name}")
    r = client.post("/api/batches", files={"file": ("b.zip", buf.getvalue(), "application/zip")})
    assert r.status_code == 202
    job = client.get(r.json()["status_url"]).json()      # TestClient runs background tasks before returning
    assert job["status"] == "COMPLETED" and job["processed_pairs"] == 2 and job["failed_pairs"] == 0


def test_api_replay_refused_offline(client):
    assert client.post("/api/ai-ledger/nope/replay").status_code == 409
