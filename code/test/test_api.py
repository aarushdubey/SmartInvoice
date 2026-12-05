"""Exercise the HTTP surface over a loopback-only server."""
from contextlib import contextmanager
from hashlib import sha256
from threading import Thread
from urllib.error import HTTPError
from urllib.request import Request, urlopen
import json

from smartinvoice.__main__ import create_server
from smartinvoice import agent
from smartinvoice.service import Store, fixture_data


@contextmanager
def local_api(directory):
    store = Store(directory / "api.sqlite3")
    with create_server("127.0.0.1", 0, store) as server:
        worker = Thread(target=server.serve_forever, daemon=True)
        worker.start()
        try:
            yield f"http://127.0.0.1:{server.server_port}"
        finally:
            server.shutdown()
            worker.join()


def request(base, route, method="GET", body=None):
    headers = {"Content-Type": "application/json"} if body is not None else {}
    content = json.dumps(body).encode() if body is not None else None
    req = Request(base + route, data=content, headers=headers, method=method)
    try:
        with urlopen(req, timeout=15) as response:
            return response.status, json.load(response)
    except HTTPError as exc:
        with exc:
            return exc.code, json.load(exc)


def test_mock_routes_and_payment_gate(tmp_path):
    with local_api(tmp_path) as base:
        assert request(base, "/health") == (200, {"status":"ok", "mode":"offline", "integrations":"mock"})
        status, approved = request(base, "/api/demo/success", "POST")
        assert status == 201
        status, held = request(base, "/api/demo/missing", "POST")
        assert status == 201
        assert held["classification"] == "Need Review"
        assert next(c for c in held["checks"] if c["code"] == "mandatory_fields")["reason"] == "Missing invoice date."
        mock = "/mock/sap/payment-requests"
        assert request(base, mock, "POST", {"caseId": approved["id"]}) == (200, approved["receipt"])
        assert request(base, mock, "POST", {"caseId": approved["id"], "amount": 1})[0] == 422
        assert request(base, mock, "POST", {"caseId": held["id"]})[0] == 409
        assert len(request(base, mock)[1]) == 1
        assert request(base, "/mock/mailbox")[1][0]["caseId"] == held["id"]
        assert request(base, "/mock/work-orders/WO-101-A")[0] == 200


def test_agent_fallback_audit_and_payments(tmp_path, monkeypatch):
    monkeypatch.setenv("PORTKEY_API_KEY", "test-key")
    monkeypatch.setenv("SMARTINVOICE_PORTKEY_PROVIDER", "@synthetic-groq")
    monkeypatch.setenv("SMARTINVOICE_COLANG", "0")
    monkeypatch.setenv("SMARTINVOICE_OLLAMA_MODEL", "llama3.2:3b")
    requests = []

    def complete(url, body, headers, timeout):
        requests.append(url)
        inputs = json.loads(body["messages"][1]["content"])
        assert set(inputs) == {"requested", "reported", "billed", "notes_present", "conflicting_counts",
                               "no_work", "approximate_or_unverified", "review_candidates"}
        assert "tools" not in body
        if url.startswith("https://api.portkey.ai/"):
            assert headers["x-portkey-provider"] == "@synthetic-groq"
            return {"choices": [{"message": {"content": '{"scope":"match","focus":"approve_payment"}'}}]}
        assert headers == {}
        assert "completed_scope" in body["format"]["properties"]["focus"]["enum"]
        return {"message": {"content": '{"scope":"mismatch","focus":"completed_scope"}'},
                "prompt_eval_count": 36, "eval_count": 12}

    monkeypatch.setattr(agent, "fetch_json", complete)
    with local_api(tmp_path) as base:
        _, held = request(base, "/api/demo/mismatch", "POST")
        path = "/api/cases/" + held["id"]
        assert request(base, path + "/agent", "POST", {"mode": "invalid"})[0] == 422
        _, offline = request(base, path + "/agent", "POST", {"mode": "offline"})
        assert offline["provider"] == "Offline rules"
        assert not requests
        status, review = request(base, path + "/agent", "POST", {"mode": "auto"})
        assert status == 200
        assert review["provider"] == "Ollama"
        assert review["scopeAgreement"] is True
        assert review["references"]
        assert [row["status"] for row in review["attempts"]] == ["output_rejected", "accepted"]

        def unavailable(*args):
            raise TimeoutError

        monkeypatch.setattr(agent, "fetch_json", unavailable)
        status, review = request(base, path + "/agent", "POST", {"mode": "auto"})
        assert status == 200
        assert review["provider"] == "Offline rules"
        assert [row["status"] for row in review["attempts"]] == ["unavailable", "unavailable"]
        _, case = request(base, path)
        assert case["audit"][-1]["details"] == review
        assert case["classification"] == "Dispute"
        assert case["receipt"] is None
        assert request(base, "/mock/sap/payment-requests")[1] == []
        metrics = request(base, "/api/agent/metrics")[1]
        assert metrics["offlineFallbacks"] == 1 and metrics["reviews"] == 3
        assert metrics["providers"]["Ollama"]["reportedTokens"] == 48
        assert metrics["providers"]["Groq via Portkey"]["rejected"] == 1


def test_multipart_intake_records_supporting_document(tmp_path):
    invoice = fixture_data("WO-101-A", True)
    attachment = fixture_data("WO-101-A")
    parts = [
        b'--invoice-test\r\nContent-Disposition: form-data; name="invoice"; filename="invoice.pdf"\r\n'
        b'Content-Type: application/pdf\r\n\r\n' + invoice,
        b'--invoice-test\r\nContent-Disposition: form-data; name="attachment"; filename="ticket.pdf"\r\n'
        b'Content-Type: application/pdf\r\n\r\n' + attachment,
        b"--invoice-test--\r\n",
    ]
    with local_api(tmp_path) as base:
        upload = Request(base + "/api/invoices", data=b"\r\n".join(parts),
                         headers={"Content-Type": "multipart/form-data; boundary=invoice-test"})
        with urlopen(upload, timeout=15) as response:
            case = json.load(response)
        assert case["classification"] == "Authorised"
        assert case["invoice"]["digest"] == sha256(invoice).hexdigest()
        expected = {"type": "supportingDocument", "sha256": sha256(attachment).hexdigest()}
        assert case["supportingAttachments"] == [expected]
        assert case["receipt"]["payload"]["attachments"][-1] == expected
