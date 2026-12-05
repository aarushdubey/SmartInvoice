"""Local HTTP application and reproducible batch runner."""
from argparse import ArgumentParser
from email import policy
from email.parser import BytesParser
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import BoundedSemaphore
from urllib.parse import parse_qs, unquote, urlsplit
import json
import logging
import os

from .agent import review_case
from .documents import MAX_BYTES, ROOT, read_document, redact
from .export import outcome_archive, outcome_workbook, write_batch
from .extract import value
from .handwriting import HandwritingError, handwriting_configured, read_handwriting
from .intake import IntakeRejected
from .rules import REFERENCE
from .service import CaseConflict, FIXTURES, Store, as_json, fixture_data, run_batch, synthetic_invoice_digests, work_order_record

WEB = Path(__file__).with_name("web")
DEMO = Path(__file__).with_name("demo")
MAX_ATTACHMENTS = 3
MIMES = {"index.html": "text/html; charset=utf-8", "style.css": "text/css; charset=utf-8",
         "app.js": "text/javascript; charset=utf-8", "openapi.json": "application/json"}
XLSX = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"


def result_rows(cases):
    return [{"workOrder": case["linkedWorkOrder"], "description": value(case["workOrder"], "description", ""),
             "completionNotes": value(case["invoice"], "completionNotes", ""),
             "classification": case["classification"], "rationale": case["rationale"],
             "payment": case["receipt"]["payload"] if case.get("receipt") else None} for case in cases]

SCENARIOS = [
    {"id": "success", "name": "Straight-through approval", "detail": "Matching scope, rates and tax", "wo": "WO-101-A"},
    {"id": "missing", "name": "Missing invoice information", "detail": "Invoice date absent", "wo": "WO-105-A"},
    {"id": "mismatch", "name": "Work-order mismatch", "detail": "Four boxes billed, six requested", "wo": "WO-103-A"},
    {"id": "duplicate", "name": "Duplicate invoice", "detail": "Re-submit the passing invoice", "wo": "WO-101-A"},
    {"id": "scan", "name": "Scanned invoice", "detail": "Local OCR with source locations", "wo": "WO-120-A"},
]


class APIError(Exception):
    def __init__(self, status, message):
        self.status, self.message = status, message


def required_text(value, name, max_length):
    if not isinstance(value, str) or not value.strip() or len(value) > max_length:
        raise ValueError(f"{name} must contain 1–{max_length} characters.")
    return redact(value.strip())


def create_server(host, port, store):
    intake = BoundedSemaphore(4)
    agent_slots = BoundedSemaphore(2)
    batch_cache = {}

    class Handler(BaseHTTPRequestHandler):
        server_version = "SmartInvoice/1.0"
        sys_version = ""

        def log_request(self, code="-", size="-"):
            # Paths and request bodies can contain uploaded or typed information.
            logging.info("%s HTTP %s", self.command, code)

        def send_data(self, status, data, content_type, attachment=None):
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(data)))
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Referrer-Policy", "no-referrer")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Security-Policy",
                             "default-src 'none'; script-src 'self'; style-src 'self'; connect-src 'self'; "
                             "img-src 'self' data:; base-uri 'none'; form-action 'self'; frame-ancestors 'none'")
            if attachment:
                self.send_header("Content-Disposition", f'attachment; filename="{attachment}"')
            self.end_headers()
            self.wfile.write(data)

        def send_json(self, data, status=200):
            self.send_data(status, as_json(data).encode("utf-8"), "application/json; charset=utf-8")

        def read_body(self, mime, limit):
            if self.headers.get_content_type() != mime:
                raise APIError(415, f"Expected Content-Type {mime}.")
            if self.headers.get("Transfer-Encoding"):
                raise APIError(411, "Supply Content-Length.")
            try:
                size = int(self.headers.get("Content-Length", "0"))
            except ValueError as exc:
                raise APIError(400, "Invalid Content-Length.") from exc
            if size <= 0:
                raise APIError(400, "Request body is empty.")
            if size > limit:
                raise APIError(413, "Request exceeds the size limit.")
            self.connection.settimeout(15)
            body = self.rfile.read(size)
            if len(body) != size:
                raise APIError(400, "Incomplete request body.")
            return body

        def read_json(self):
            data = json.loads(self.read_body("application/json", 8192))
            if not isinstance(data, dict):
                raise ValueError("Expected a JSON object.")
            return data

        def read_invoice(self):
            mime = self.headers.get_content_type()
            if mime != "multipart/form-data":
                return self.read_body("application/octet-stream", MAX_BYTES), []
            content = self.read_body(mime, MAX_BYTES + 16384)
            header = self.headers.get("Content-Type")
            if not header.isascii() or "\n" in header or "\r" in header:
                raise APIError(400, "Invalid multipart header.")
            message = BytesParser(policy=policy.default).parsebytes(
                b"Content-Type: " + header.encode("ascii") + b"\r\n\r\n" + content
            )
            if message.defects or not message.is_multipart():
                raise APIError(400, "Invalid multipart invoice.")
            invoice, attachments = None, []
            for part in message.iter_parts():
                field = part.get_param("name", header="Content-Disposition")
                payload = part.get_payload(decode=True)
                if not payload or part.defects:
                    raise APIError(400, "Every uploaded document must contain data.")
                if field == "invoice" and invoice is None:
                    invoice = payload
                elif field == "attachment" and len(attachments) < MAX_ATTACHMENTS:
                    attachments.append(payload)
                else:
                    raise APIError(400, "Send one invoice and up to three supporting attachments.")
            if not invoice:
                raise APIError(400, "Select an invoice.")
            if len(invoice) + sum(map(len, attachments)) > MAX_BYTES:
                raise APIError(413, "The invoice and attachments exceed the combined 12 MiB limit.")
            return invoice, attachments

        def run_intake(self, work):
            if not intake.acquire(blocking=False):
                raise APIError(429, "Intake is busy. Retry in a moment.")
            try:
                return work()
            finally:
                intake.release()

        def manual_reader(self, query):
            mode = query.get("ocr", ["local"])[0]
            if mode == "local":
                return read_document
            if mode != "handwriting" or not handwriting_configured():
                raise APIError(422, "Select local OCR or configure Azure handwriting OCR.")
            return lambda data: read_document(data, handwriting_reader=read_handwriting)

        def do_GET(self):
            self.dispatch()

        def do_POST(self):
            self.dispatch()

        def dispatch(self):
            try:
                if host in {"127.0.0.1", "localhost", "::1"}:
                    authority = urlsplit("//" + self.headers.get("Host", ""))
                    if authority.hostname not in {"127.0.0.1", "localhost", "::1"}:
                        raise APIError(403, "Use the local SmartInvoice address.")
                target = urlsplit(self.path)
                path = target.path
                query = parse_qs(target.query)
                if self.command == "GET":
                    self.get(path)
                else:
                    origin = self.headers.get("Origin")
                    if origin and urlsplit(origin).netloc != self.headers.get("Host"):
                        raise APIError(403, "Cross-origin actions are unavailable.")
                    self.post(path, query)
            except APIError as exc:
                self.send_json({"error": exc.message}, exc.status)
            except IntakeRejected as exc:
                self.send_json({"error": str(exc), "code": "WRONG_FILE", "documentType": exc.document_type}, 400)
            except HandwritingError as exc:
                self.send_json({"error": str(exc)}, 502)
            except KeyError:
                self.send_json({"error": "Resource was not found."}, HTTPStatus.NOT_FOUND)
            except CaseConflict as exc:
                self.send_json({"error": str(exc)}, HTTPStatus.CONFLICT)
            except (ValueError, UnicodeError, TimeoutError) as exc:
                message = str(exc) if type(exc) is ValueError else "Invalid or incomplete request body."
                self.send_json({"error": message}, HTTPStatus.BAD_REQUEST)
            except (BrokenPipeError, ConnectionResetError):
                return
            except Exception:
                logging.error("Request failed unexpectedly.")
                self.send_json({"error": "Request failed. Consult the local service logs."}, 500)

        def get(self, path):
            if path == "/health":
                self.send_json({"status": "ok", "mode": "offline", "integrations": "mock"})
            elif path in {"/", "/style.css", "/app.js", "/openapi.json"}:
                name = "index.html" if path == "/" else path[1:]
                self.send_data(200, (WEB / name).read_bytes(), MIMES[name])
            elif path == "/api/cases":
                self.send_json(store.cases())
            elif path == "/api/scenarios":
                self.send_json(SCENARIOS)
            elif path == "/api/agent/metrics":
                self.send_json(store.agent_metrics())
            elif path == "/api/intake/stats":
                self.send_json({"rejectedUploads": store.rejected_upload_count()})
            elif path == "/api/work-orders":
                self.send_json(list(FIXTURES))
            elif path == "/api/intake/work-orders":
                self.send_json({"workOrders": store.uploaded_work_order_ids(), "handwritingOCR": handwriting_configured()})
            elif path == "/api/intake/results.json":
                self.send_json(result_rows(store.manual_cases()))
            elif path == "/api/intake/outcome.xlsx":
                self.send_data(200, outcome_workbook(store.manual_cases()), XLSX, "uploaded-invoices.xlsx")
            elif path == "/api/intake/outcome.zip":
                self.send_data(200, outcome_archive(store.manual_cases()), "application/zip", "uploaded-invoices.zip")
            elif path.startswith("/api/cases/"):
                self.send_json(store.case(path.split("/")[3]))
            elif path.startswith("/mock/work-orders/"):
                self.send_json(work_order_record(path.rsplit("/", 1)[1]))
            elif path == "/mock/suppliers/V-204":
                self.send_json(REFERENCE["supplier"])
            elif path == "/mock/contracts/SOW-SD-2026":
                self.send_json(REFERENCE["contract"])
            elif path == "/mock/approval-rules":
                self.send_json(REFERENCE["approval"])
            elif path == "/mock/mailbox":
                self.send_json(store.mock_list("mailbox"))
            elif path == "/mock/sap/payment-requests":
                self.send_json(store.mock_list("receipts"))
            elif path == "/api/batch/results.json":
                if "rows" not in batch_cache:
                    batch_cache["rows"] = result_rows(self.run_intake(run_batch))
                self.send_json(batch_cache["rows"])
            elif path == "/api/batch/outcome.xlsx":
                cases = self.run_intake(run_batch)
                self.send_data(200, outcome_workbook(cases), XLSX, "outcome.xlsx")
            elif path == "/api/batch/outcome.zip":
                self.send_data(200, outcome_archive(self.run_intake(run_batch)), "application/zip",
                               "smartinvoice-outcome.zip")
            elif path == "/api/demo/outcome.xlsx":
                self.send_data(200, (DEMO / "preview-outcome.xlsx").read_bytes(), XLSX, "outcome.xlsx")
            elif path == "/api/demo/outcome.zip":
                self.send_data(200, (DEMO / "preview-outcome.zip").read_bytes(), "application/zip",
                               "smartinvoice-outcome.zip")
            else:
                raise KeyError(path)

        def post(self, path, query):
            if path == "/api/intake/work-orders":
                content = self.read_body("application/octet-stream", MAX_BYTES)
                reader = self.manual_reader(query)
                result = self.run_intake(lambda: store.register_work_order(content, reader))
                self.send_json(result, 201 if result["registered"] else 200)
            elif path in ("/api/invoices", "/api/intake/invoices"):
                manual = path == "/api/intake/invoices"
                reader = self.manual_reader(query) if manual else None
                content, attachments = self.read_invoice()
                expected = query.get("workOrder", [None])[0]
                correction = query.get("correction", [None])[0]
                reviewer, note = None, None
                if expected and not manual and expected not in FIXTURES:
                    raise APIError(422, "Select a known work order.")
                if correction:
                    reviewer = required_text(unquote(self.headers.get("X-Reviewer", "")), "Reviewer", 80)
                    note = required_text(unquote(self.headers.get("X-Review-Note", "")), "Review note", 500)
                self.send_json(self.run_intake(lambda: store.process(content, expected, correction, reviewer, note,
                                                                    attachments, manual=manual, reader=reader)), 201)
            elif path.startswith("/api/demo/"):
                name = path.rsplit("/", 1)[1]
                scene = next((s for s in SCENARIOS if s["id"] == name), None)
                if not scene:
                    raise KeyError(name)
                wo = scene["wo"]
                source = (DEMO / "missing-invoice-date.pdf").read_bytes() if name == "missing" else fixture_data(wo, True)
                def process_scenario():
                    if name == "duplicate" and not any(
                        r["payload"]["invoice"]["invoiceNumber"] == "INV-88901" for r in store.mock_list("receipts")
                    ):
                        store.process(source, wo)
                    return store.process(source, wo)
                self.send_json(self.run_intake(process_scenario), 201)
            elif path.startswith("/api/cases/") and path.endswith("/agent") and path.count("/") == 4:
                case_id = path.split("/")[3]
                data = self.read_json()
                mode = data.get("mode")
                if set(data) != {"mode"} or mode not in ("offline", "auto"):
                    raise APIError(422, "Supply mode as offline or auto.")
                if not agent_slots.acquire(blocking=False):
                    raise APIError(429, "AI review is busy. Retry in a moment.")
                try:
                    case = store.case(case_id)
                    fixture = case["invoice"]["digest"] in synthetic_invoice_digests()
                    review = review_case(case, mode, fixture)
                    store.record_agent_review(case_id, review)
                    self.send_json(review)
                finally:
                    agent_slots.release()
            elif path.startswith("/api/cases/") and path.endswith("/review"):
                case_id = path.split("/")[3]
                data = self.read_json()
                reviewer = required_text(data.get("reviewer"), "Reviewer", 80)
                note = required_text(data.get("note"), "Review note", 500)
                action = required_text(data.get("action"), "Action", 30)
                self.send_json(store.review(case_id, action, reviewer, note))
            elif path == "/api/reset":
                store.reset()
                self.send_json({"cleared": True})
            elif path == "/mock/sap/payment-requests":
                data = self.read_json()
                if set(data) != {"caseId"}:
                    raise APIError(422, "Supply only caseId. The mock builds the payload from validated evidence.")
                self.send_json(store.submit_to_mock_sap(required_text(data["caseId"], "Case ID", 40)))
            else:
                raise KeyError(path)

    return ThreadingHTTPServer((host, port), Handler)


def main():
    parser = ArgumentParser(description=__doc__)
    parser.add_argument("--host", default=os.environ.get("APP_HOST", "127.0.0.1"))
    parser.add_argument("--port", type=int, default=int(os.environ.get("APP_PORT", "8080")))
    parser.add_argument("--db", default=os.environ.get("SMARTINVOICE_DB", str(ROOT / "state/smartinvoice.sqlite3")))
    commands = parser.add_mutually_exclusive_group()
    commands.add_argument("--batch", metavar="OUTPUT_DIRECTORY", type=Path)
    commands.add_argument("--evaluate-agent", choices=("offline", "auto"),
                          help="Compare AI scope review to hand-labeled synthetic fixtures.")
    args = parser.parse_args()
    if args.batch:
        print(json.dumps(write_batch(run_batch(), args.batch), indent=2))
        return
    if args.evaluate_agent:
        labels = {"WO-101-A": "match", "WO-102-A": "no_work", "WO-103-A": "mismatch",
                  "WO-104-A": "uncertain", "WO-108-A": "match", "WO-120-A": "uncertain"}
        samples, scores = [], {}
        with TemporaryDirectory() as directory:
            store = Store(Path(directory) / "agent-evaluation.sqlite3")
            for wo, expected in labels.items():
                case = store.process(fixture_data(wo, True), wo)
                review = review_case(case, args.evaluate_agent, synthetic_fixture=True)
                score = scores.setdefault(review["provider"], {"correct": 0, "samples": 0})
                score["correct"] += review["scope"] == expected
                score["samples"] += 1
                samples.append({"workOrder": wo, "expectedScope": expected, "review": review})
        print(json.dumps({"scores": scores, "samples": samples}, indent=2))
        return
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    with create_server(args.host, args.port, Store(args.db)) as server:
        print(f"SmartInvoice is listening on http://{args.host}:{server.server_port}", flush=True)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass


if __name__ == "__main__":
    main()
