from io import BytesIO
from xml.etree import ElementTree as ET
from zipfile import ZipFile
from urllib.error import HTTPError
from urllib.request import Request, urlopen
import json

from PIL import Image

from smartinvoice import handwriting
from smartinvoice.export import S, SHEET
from test_api import local_api, request
from test_workflow import fake_invoice, pdf_with_lines


def work_order(reference, scope="Maintain five SD boxes and replace two dual-custody locks."):
    return pdf_with_lines([
        f"ABC CORP   {reference}", "Nov 01, 2026", "CORRIGO WORK ORDER", "XYZ Corp | Vendor V-204",
        "Downtown Branch - Main Vault", "WORK DESCRIPTION", scope, "AUTHORIZED SERVICE SCOPE (USD)",
        "SD box maintenance   5   $50.00   $250.00", "Dual-custody lock replacement   2   $120.00   $240.00",
        "Authorized estimate $490.00", "SITE INSTRUCTIONS", "Field ticket: FT-101-A",
    ])


def upload(base, route, data, headers=None):
    req = Request(base + route, data=data, headers={"Content-Type": "application/octet-stream", **(headers or {})})
    try:
        with urlopen(req, timeout=15) as response:
            return response.status, json.load(response)
    except HTTPError as error:
        with error:
            return error.code, json.load(error)


def test_manual_batches_link_export_and_preserve_cases(tmp_path):
    orders = "/api/intake/work-orders"
    invoices = "/api/intake/invoices"
    with local_api(tmp_path) as base:
        assert upload(base, orders, fake_invoice(invoice="INV-81"))[0] == 400
        assert upload(base, invoices, work_order("WO-301"))[0] == 400
        for number in range(301, 325):
            assert upload(base, orders, work_order(f"WO-{number}"))[0] == 201
        assert upload(base, orders, work_order("WO-301")) == (200, {"workOrder": "WO-301", "registered": False})
        assert upload(base, orders, work_order("WO-301", scope="Different work order content."))[0] == 409
        assert len(request(base, orders)[1]["workOrders"]) == 24

        expected = {301: "Dispute", 302: "Work not done", 303: "Need Review"}
        for number in range(301, 325):
            options = {"invoice": f"INV-{number}", "work_order": f"WO-{number}"}
            if number == 301:
                options["notes"] = "Maintained four SD boxes and replaced two dual-custody locks."
            elif number == 302:
                options["notes"] = "No work was performed."
            elif number == 303:
                options["work_order"] = "WO-999"
            status, case = upload(base, invoices, fake_invoice(**options))
            assert status == 201
            assert case["classification"] == expected.get(number, "Authorised")
            assert bool(case["receipt"]) == (case["classification"] == "Authorised")
            if number == 303:
                unmatched = case

        assert upload(base, orders, work_order("WO-999"))[0] == 201
        status, case = upload(base, invoices + "?correction=" + unmatched["id"],
                              fake_invoice(invoice="INV-303", work_order="WO-999"),
                              {"X-Reviewer": "Reviewer", "X-Review-Note": "Work order registered"})
        assert status == 201 and case["classification"] == "Authorised"
        assert request(base, "/api/demo/success", "POST")[0] == 201
        assert request(base, "/api/reset", "POST")[0] == 200
        assert len(request(base, "/api/intake/results.json")[1]) == 24
        assert len(request(base, orders)[1]["workOrders"]) == 25

        with urlopen(base + "/api/intake/outcome.zip", timeout=15) as response:
            with ZipFile(BytesIO(response.read())) as archive:
                assert sum(name.startswith("payments/") for name in archive.namelist()) == 22
                with ZipFile(BytesIO(archive.read("outcome.xlsx"))) as workbook:
                    sheet = ET.fromstring(workbook.read(SHEET))
                    assert sheet.find(S + "dimension").get("ref") == "A1:F25"
                    assert len(sheet.find(S + "sheetData")) == 25


def test_handwriting_response_flows_through_invoice_review(tmp_path, monkeypatch):
    monkeypatch.setenv("SMARTINVOICE_AZURE_OCR_ENDPOINT", "https://example.invalid")
    monkeypatch.setenv("SMARTINVOICE_AZURE_OCR_KEY", "test-key")
    monkeypatch.setattr(handwriting, "sleep", lambda _: None)
    words = []
    for row, line in enumerate(["SERVICE INVOICE", "Invoice INV-742", "Work order WO-401", "Nov 11, 2026",
                                "Terms: Net 30", "Total $490.00", "COMPLETION NOTES: Maintained five SD boxes"], 1):
        left, top = 20, row * 25
        for word in line.split():
            right = left + len(word) * 8
            words.append({"content": word, "confidence": 0.95,
                          "polygon": [left, top, right, top, right, top + 12, left, top + 12]})
            left = right + 6
    requests = []

    class AzureConnection:
        def __init__(self, host, port, timeout):
            assert host == "example.invalid"

        def request(self, method, path, **kwargs):
            requests.append((method, path, kwargs))

        def getresponse(self):
            result = {"status": "succeeded", "analyzeResult": {"pages": [
                {"pageNumber": 1, "width": 600, "height": 400, "words": words},
            ]}}
            response = BytesIO(json.dumps(result).encode())
            response.status = 202 if len(requests) == 1 else 200
            response.getheader = lambda *_: f"https://example.invalid{handwriting.MODEL}/analyzeResults/abc"
            return response

        def close(self):
            pass

    monkeypatch.setattr(handwriting, "HTTPSConnection", AzureConnection)
    png = BytesIO()
    Image.new("RGB", (600, 400), "white").save(png, "PNG")
    with local_api(tmp_path) as base:
        status, case = upload(base, "/api/intake/invoices?ocr=handwriting", png.getvalue())
        assert status == 201 and case["classification"] == "Need Review"
        assert case["invoice"]["methods"] == ["Azure Document Intelligence Read"]
        notes = case["invoice"]["fields"]["completionNotes"]
        assert notes["value"] == "Maintained five SD boxes"
        assert notes["confidence"] == 0.95 and notes["source"][0]["box"]
        assert case["receipt"] is None
        assert [method for method, _, _ in requests] == ["POST", "GET"]
        assert requests[0][2]["body"] == png.getvalue()
