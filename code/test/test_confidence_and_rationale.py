"""Tests for rule-based confidence scoring, confidence gate, and Ollama vs offline-rules rationale."""
import json

import httpx
import pytest

from src import llm, pipeline
from src.db import init_db
from src.models import Classification, InvoiceDoc, LineItem, RuleVerdict, SecurityCheckResult, WorkOrderDoc
from src.pipeline import rules


def _wo(qty=5, rate=50.0, conf=1.0):
    return WorkOrderDoc(
        wo_number="WO-910-A",
        assigned_vendor_id="V-1",
        overall_confidence=conf,
        raw_text_redacted=f"WORK DESCRIPTION Maintain {qty} sd boxes.",
        line_items=[
            LineItem(
                raw_description="SD box maintenance",
                normalized_item="SD_BOX",
                quantity=qty,
                unit_rate=rate,
                amount=qty * rate,
                confidence=conf,
            )
        ],
    )


def _inv(qty=5, rate=50.0, conf=1.0, notes=None):
    notes_text = notes if notes is not None else f"COMPLETION NOTES Maintained {qty or 0} SD boxes."
    return InvoiceDoc(
        invoice_number="INV-910",
        wo_reference="WO-910-A",
        issued_by_vendor_id="V-1",
        overall_confidence=conf,
        completion_notes=notes_text,
        raw_text_redacted=notes_text,
        total_amount=(qty or 0) * rate,
        line_items=[
            LineItem(
                raw_description="SD box maintenance",
                normalized_item="SD_BOX",
                quantity=qty,
                unit_rate=rate,
                amount=(qty or 0) * rate,
                confidence=conf,
            )
        ],
    )


@pytest.fixture
def conn(tmp_path, monkeypatch):
    db_file = tmp_path / "conf.db"
    monkeypatch.setenv("SMARTINVOICE_DB_PATH", str(db_file))
    c = init_db(db_file)
    llm.ledger.ensure_schema(c)
    yield c
    c.close()


# ---- Rule-based confidence score unit tests ----
def test_confidence_all_four_classes():
    auth = rules.classify(_wo(conf=0.95), _inv(conf=0.90), SecurityCheckResult())
    assert auth.classification == Classification.AUTHORISED
    assert rules.compute_confidence(auth, ai_available=True, ai_agrees=True) == 0.9
    assert rules.compute_confidence(auth, ai_available=False) == round(0.9 * 0.85, 3)

    not_done = rules.classify(_wo(), _inv(qty=0, notes="Visit cancelled."), SecurityCheckResult())
    assert not_done.classification == Classification.WORK_NOT_DONE
    assert rules.compute_confidence(not_done) == 1.0

    dispute = rules.classify(_wo(qty=5), _inv(qty=7, notes="Maintained 7 SD boxes."), SecurityCheckResult())
    assert dispute.classification == Classification.DISPUTE
    assert rules.compute_confidence(dispute) == 1.0

    review = rules.classify(_wo(), _inv(rate=75.0), SecurityCheckResult())
    assert review.classification == Classification.NEED_REVIEW
    assert rules.compute_confidence(review) == 0.85


def test_confidence_gate_routes_marginal_offline_case_to_review(conn, monkeypatch):
    monkeypatch.setenv("SMARTINVOICE_LLM_MODE", "offline")
    # 0.68 extraction passes raw R8 (>= 0.60), but offline 0.85x drops it to 0.578 < 0.60
    case = pipeline.decide_pair(conn, _wo(conf=0.68), _inv(conf=0.68))
    assert case.classification == Classification.NEED_REVIEW
    assert case.overall_confidence == 0.578
    assert any(r.rule_id == "R8_CONFIDENCE_GATE" and r.verdict == RuleVerdict.REVIEW for r in case.rules)
    assert "below auto-approve threshold" in case.rationale


# ---- Ollama available vs unavailable edge cases ----
def test_ollama_available_agrees_keeps_full_confidence_and_uses_ollama_rationale(conn, monkeypatch):
    monkeypatch.setenv("SMARTINVOICE_LLM_MODE", "ollama")
    monkeypatch.setattr(llm, "model_digest", lambda m, u: "sha256:mock")

    def fake_call(prompt):
        payload = {
            "requested": [{"item": "SD box maintenance", "qty": 5, "quote": "Maintain 5 sd boxes"}],
            "completed": [{"item": "SD box maintenance", "qty": 5, "quote": "Maintained 5 SD boxes"}],
            "concerns": [],
            "classification": "Authorised",
            "reason": "Ollama verified 5 SD boxes completed as requested.",
        }
        return json.dumps(payload), 12

    monkeypatch.setattr(llm, "_call_model", fake_call)
    case = pipeline.decide_pair(conn, _wo(), _inv())
    assert case.classification == Classification.AUTHORISED
    assert case.overall_confidence == 1.0
    assert "Ollama verified 5 SD boxes completed as requested." in case.rationale


def test_ollama_available_disagrees_withholds_payment_and_penalizes_confidence(conn, monkeypatch):
    monkeypatch.setenv("SMARTINVOICE_LLM_MODE", "ollama")
    monkeypatch.setattr(llm, "model_digest", lambda m, u: "sha256:mock")

    def fake_call(prompt):
        payload = {
            "requested": [{"item": "SD box maintenance", "qty": 5, "quote": "Maintain 5 sd boxes"}],
            "completed": [{"item": "SD box maintenance", "qty": 5, "quote": "Maintained 5 SD boxes"}],
            "concerns": [{"issue": "Needs human check", "quote": "Maintained 5 SD boxes"}],
            "classification": "Need Review",
            "reason": "Flagged for manual verification.",
        }
        return json.dumps(payload), 15

    monkeypatch.setattr(llm, "_call_model", fake_call)
    case = pipeline.decide_pair(conn, _wo(), _inv())
    assert case.classification == Classification.NEED_REVIEW
    assert case.overall_confidence == 0.85
    assert "Second key withheld" in case.rationale


@pytest.mark.parametrize("mode,exc", [
    ("offline", None),
    ("ollama", httpx.ConnectError("All connection attempts failed")),
    ("ollama", TimeoutError("Ollama timed out (no internet / service down)")),
])
def test_ollama_and_internet_unavailable_uses_rules_rationale_and_new_confidence(conn, monkeypatch, mode, exc):
    monkeypatch.setenv("SMARTINVOICE_LLM_MODE", mode)
    monkeypatch.setattr(llm, "model_digest", lambda m, u: "unknown")
    if exc is not None:
        def down(prompt):
            raise exc
        monkeypatch.setattr(llm, "_call_model", down)

    case = pipeline.decide_pair(conn, _wo(conf=1.0), _inv(conf=1.0))
    assert case.classification == Classification.AUTHORISED
    assert case.overall_confidence == 0.85
    assert "Rules-only fallback: Ollama/internet unavailable; confidence=0.850" in case.rationale
    assert "Verified rules:" in case.rationale
