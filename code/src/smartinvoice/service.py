"""Transactional case orchestration, mock integrations, and audit trail."""
from contextlib import contextmanager
from datetime import datetime, timezone
from functools import lru_cache
from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory
from zipfile import ZipFile
import json
import sqlite3
import uuid

from .documents import ROOT, read_document, redact
from .extract import extract, value
from .intake import (WORK_ORDER, IntakeRejected, inspect_invoice, inspect_work_order,
                     pipeline_status, validate_invoice_type)
from .rules import AUTH, REFERENCE, validate

SOURCE = ROOT / "docs/Data and FAQs"

def now():
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


def fixture_ids():
    with ZipFile(SOURCE / "data.zip") as archive:
        return sorted(n.name for n in map(Path, archive.namelist()) if n.suffix == "")


@lru_cache(maxsize=32)
def fixture_data(work_order, invoice=False):
    if work_order not in FIXTURES:
        raise KeyError(work_order)
    member = f"{work_order}/{work_order}{'_invoice' if invoice else ''}.pdf"
    with ZipFile(SOURCE / "data.zip") as archive:
        return archive.read(member)


@lru_cache(maxsize=32)
def work_order_record(work_order):
    return extract(read_document(fixture_data(work_order)), invoice=False)


@lru_cache(maxsize=1)
def synthetic_invoice_digests():
    missing = Path(__file__).with_name("demo") / "missing-invoice-date.pdf"
    return {sha256(fixture_data(wo, True)).hexdigest() for wo in FIXTURES} | {sha256(missing.read_bytes()).hexdigest()}


FIXTURES = fixture_ids()
EMPTY_WO = {"fields": {}, "issue": "No linked work order."}


class CaseConflict(Exception):
    pass


def as_json(obj):
    return json.dumps(obj, ensure_ascii=False, separators=(",", ":"))


class Store:
    def __init__(self, path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.connection() as conn:
            conn.executescript("""
                PRAGMA journal_mode=WAL;
                CREATE TABLE IF NOT EXISTS cases(
                    id TEXT PRIMARY KEY, created TEXT NOT NULL, content TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS events(
                    seq INTEGER PRIMARY KEY, case_id TEXT NOT NULL, ts TEXT NOT NULL,
                    kind TEXT NOT NULL, details TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS receipts(
                    case_id TEXT PRIMARY KEY, supplier TEXT NOT NULL, invoice TEXT NOT NULL,
                    work_order TEXT NOT NULL, content TEXT NOT NULL,
                    UNIQUE(supplier, invoice), UNIQUE(supplier, work_order));
                CREATE TABLE IF NOT EXISTS mailbox(
                    case_id TEXT PRIMARY KEY, content TEXT NOT NULL);
                CREATE INDEX IF NOT EXISTS audit_by_case ON events(case_id, seq);
                CREATE TABLE IF NOT EXISTS rejected_uploads(
                    ts TEXT NOT NULL, sha256 TEXT NOT NULL, size INTEGER NOT NULL, reason TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS uploaded_work_orders(
                    id TEXT PRIMARY KEY, content TEXT NOT NULL);
            """)

    @contextmanager
    def connection(self, write=False):
        conn = sqlite3.connect(self.path, timeout=15)
        conn.row_factory = sqlite3.Row
        try:
            if write:
                conn.execute("BEGIN IMMEDIATE")
            yield conn
            conn.commit()
        except BaseException:
            conn.rollback()
            raise
        finally:
            conn.close()

    def event(self, conn, case_id, kind, details):
        conn.execute("INSERT INTO events(case_id,ts,kind,details) VALUES(?,?,?,?)",
                     (case_id, now(), kind, as_json(details)))

    def _get(self, conn, case_id):
        row = conn.execute("SELECT content FROM cases WHERE id=?", (case_id,)).fetchone()
        if row is None:
            raise KeyError(case_id)
        return json.loads(row["content"])

    def case(self, case_id):
        with self.connection() as conn:
            case = self._get(conn, case_id)
            case["invoiceValidation"] = validate_invoice_type(case["invoice"])
            case["pipelineStatus"] = pipeline_status(case, case["invoiceValidation"])
            case["audit"] = [
                {"at": row["ts"], "event": row["kind"], "details": json.loads(row["details"])}
                for row in conn.execute("SELECT * FROM events WHERE case_id=? ORDER BY seq", (case_id,))
            ]
            return case

    def record_agent_review(self, case_id, review):
        with self.connection(write=True) as conn:
            self._get(conn, case_id)
            self.event(conn, case_id, "agent_review", review)

    def agent_metrics(self):
        providers = {}
        reviews = fallbacks = 0
        with self.connection() as conn:
            results = conn.execute("SELECT details FROM events WHERE kind='agent_review'")
            for row in results:
                review = json.loads(row["details"])
                reviews += 1
                fallbacks += review["mode"] == "auto" and review["model"] is None
                for attempt in review["attempts"]:
                    name = attempt["provider"]
                    counters = providers.setdefault(name, {
                        "attempts": 0, "accepted": 0, "rejected": 0, "errors": 0, "skipped": 0,
                        "scopeMatches": 0, "latencyMs": 0, "reportedTokens": 0,
                    })
                    if "latencyMs" not in attempt:
                        counters["skipped"] += 1
                        continue
                    counters["attempts"] += 1
                    counters["latencyMs"] += attempt["latencyMs"]
                    counters["reportedTokens"] += (attempt.get("promptTokens") or 0) + (attempt.get("completionTokens") or 0)
                    status = attempt["status"]
                    if status == "accepted":
                        counters["accepted"] += 1
                        counters["scopeMatches"] += bool(review["scopeAgreement"])
                    elif status == "output_rejected":
                        counters["rejected"] += 1
                    else:
                        counters["errors"] += 1
        return {"reviews": reviews, "offlineFallbacks": fallbacks, "providers": providers}

    def reset(self):
        with self.connection(write=True) as conn:
            demo_cases = "SELECT id FROM cases WHERE json_extract(content, '$.intake') IS NOT 'manual'"
            for table in ("events", "receipts", "mailbox"):
                conn.execute(f"DELETE FROM {table} WHERE case_id IN ({demo_cases})")
            conn.execute(f"DELETE FROM cases WHERE id IN ({demo_cases})")

    def cases(self):
        with self.connection() as conn:
            human = {r["case_id"]: r["n"] for r in conn.execute(
                "SELECT case_id, COUNT(*) AS n FROM events "
                "WHERE kind IN ('request_correction','reject','human_correction') GROUP BY case_id")}
            return [
                {**{name: case[name] for name in ("id", "created", "classification", "status", "invoiceNumber",
                                                  "linkedWorkOrder", "confidence", "rationale")},
                 "humanActions": human.get(case["id"], 0),
                 "pipelineStatus": pipeline_status(case, validate_invoice_type(case["invoice"]))}
                for row in conn.execute("SELECT content FROM cases ORDER BY created DESC, rowid DESC")
                for case in [json.loads(row["content"])]
            ]

    def mock_list(self, resource):
        sql = {"mailbox": "SELECT content FROM mailbox ORDER BY rowid DESC LIMIT 250",
               "receipts": "SELECT content FROM receipts ORDER BY rowid DESC LIMIT 250"}[resource]
        with self.connection() as conn:
            return [json.loads(r["content"]) for r in conn.execute(sql)]

    def rejected_upload_count(self):
        with self.connection() as conn:
            return conn.execute("SELECT COUNT(*) FROM rejected_uploads").fetchone()[0]

    def uploaded_work_order_ids(self):
        with self.connection() as conn:
            return [row["id"] for row in conn.execute("SELECT id FROM uploaded_work_orders ORDER BY id")]

    def _uploaded_work_order(self, conn, reference):
        row = conn.execute("SELECT content FROM uploaded_work_orders WHERE id=?", (reference,)).fetchone()
        return json.loads(row["content"]) if row else EMPTY_WO

    def register_work_order(self, data, reader=read_document):
        record = extract(inspect_work_order(data, reader), invoice=False)
        field = record["fields"].get("workOrderNumber", {})
        reference = field.get("value")
        if len(record["references"]) != 1 or field.get("confidence", 0) < REFERENCE["approval"]["minimumConfidence"]:
            raise IntakeRejected(WORK_ORDER, "The work order needs one clearly readable reference. Check the scan and retry.")
        with self.connection(write=True) as conn:
            existing = self._uploaded_work_order(conn, reference)
            if existing != EMPTY_WO:
                if existing["digest"] != record["digest"]:
                    raise CaseConflict(f"A different file is already registered for {reference}. Verify the work order before validating its invoices.")
                return {"workOrder": reference, "registered": False}
            conn.execute("INSERT INTO uploaded_work_orders VALUES(?,?)", (reference, as_json(record)))
        return {"workOrder": reference, "registered": True}

    def manual_cases(self):
        with self.connection() as conn:
            return [json.loads(row["content"]) for row in conn.execute(
                "SELECT content FROM cases WHERE json_extract(content, '$.intake') = 'manual' "
                "AND json_extract(content, '$.status') != 'Superseded' ORDER BY created, rowid")]

    def _previous(self, conn, supersedes):
        result = []
        # Held cases still count as duplicate evidence unless this is their explicit correction.
        for row in conn.execute("SELECT content FROM cases WHERE id IS NOT ? ORDER BY rowid DESC", (supersedes,)):
            data = json.loads(row["content"])
            if data["status"] == "Superseded":
                continue
            invoice = data["invoice"]
            result.append({"digest": invoice["digest"], "invoiceNumber": data["invoiceNumber"],
                           "supplierId": value(invoice, "supplierId"), "amountCents": value(invoice, "amount"),
                           "workOrderNumber": data["linkedWorkOrder"] if data["status"] == "SAP submitted" else None})
        return result

    def _mail(self, conn, case):
        contact = REFERENCE["contacts"][case["owner"]]
        msg = {"caseId": case["id"], "to": contact["address"], "role": contact["role"],
               "subject": f"Invoice exception {case['invoiceNumber'] or 'unidentified'}",
               "body": f"Case {case['id']}. Invoice {case['invoiceNumber'] or 'unidentified'}. "
                       f"{case['rationale']} Required action: verify the flagged evidence and provide a "
                       "corrected invoice or close the case with a reviewer decision.",
               "state": "stored in mock mailbox", "createdAt": now()}
        conn.execute("INSERT INTO mailbox VALUES(?,?)", (case["id"], as_json(msg)))
        self.event(conn, case["id"], "mock_email_sent", {"mail": msg})
        return msg

    def _sap(self, conn, case):
        if case["classification"] != AUTH or any(c["status"] != "PASS" for c in case["checks"]):
            raise CaseConflict("Payment request requires a fully validated case.")
        previous = conn.execute("SELECT content FROM receipts WHERE case_id=?", (case["id"],)).fetchone()
        if previous is not None:
            return json.loads(previous["content"])
        inv, wo = case["invoice"], case["workOrder"]
        contract, approval = REFERENCE["contract"], REFERENCE["approval"]
        amount = value(inv, "amount") / 100
        invoice_number = value(inv, "invoiceNumber")
        wo_number = value(wo, "workOrderNumber")
        supplier_id = value(inv, "supplierId")
        payload = {
            "paymentRequestId": "PR-" + case["id"].removeprefix("CASE-"),
            "currency": value(inv, "currency"),
            "invoice": {"invoiceNumber": invoice_number, "invoiceDate": value(inv, "invoiceDate"),
                        "amount": amount, "tax": value(inv, "tax") / 100,
                        "serviceDate": value(inv, "serviceDate"), "paymentTerms": value(inv, "paymentTerms")},
            "workOrder": {"workOrderNumber": wo_number, "description": value(wo, "description")},
            "vendor": {"vendorId": supplier_id, "vendorName": value(inv, "supplierName")},
            "payment": {"paymentMethod": REFERENCE["supplier"]["paymentMethod"], "paymentAmount": amount},
            "accountingUnit": approval["accountingUnit"], "gl": approval["gl"], "costCenter": approval["costCenter"],
            "contractReference": contract["id"], "approver": approval["approver"],
            "approverPolicy": approval["id"],
            "attachments": [{"type": "invoice", "sha256": inv["digest"]}, {"type": "workOrder", "sha256": wo["digest"]}]
                           + case.get("supportingAttachments", []),
            "validationEvidence": [{"check": check["code"], "status": check["status"],
                                    "evidence": [{"document": ev["document"], "page": ev["page"], "line": ev["line"]}
                                                 for ev in check["evidence"][:2]]} for check in case["checks"]],
        }
        receipt = {"caseId": case["id"], "status": "accepted_by_mock_sap", "createdAt": now(), "payload": payload}
        try:
            conn.execute("INSERT INTO receipts VALUES(?,?,?,?,?)",
                         (case["id"], supplier_id, invoice_number, wo_number, as_json(receipt)))
        except sqlite3.IntegrityError as exc:
            raise CaseConflict("A payment request already exists for the invoice or work order.") from exc
        self.event(conn, case["id"], "mock_sap_accepted", {"receipt": receipt})
        return receipt

    def submit_to_mock_sap(self, case_id):
        with self.connection(write=True) as conn:
            return self._sap(conn, self._get(conn, case_id))

    def process(self, data, expected_wo=None, correction=None, reviewer=None, review_note=None, attachments=(),
                *, manual=False, reader=None):
        try:
            document = inspect_invoice(data, reader or read_document, manual)
        except IntakeRejected as exc:
            with self.connection(write=True) as conn:
                conn.execute("INSERT INTO rejected_uploads(ts,sha256,size,reason) VALUES(?,?,?,?)",
                             (now(), sha256(data).hexdigest(), len(data), str(exc)))
            raise
        invoice = extract(document)
        supporting = [{"type": "supportingDocument", "sha256": sha256(file).hexdigest()} for file in attachments]
        reference = expected_wo or value(invoice, "workOrderNumber")
        work_order = work_order_record(reference) if not manual and reference in FIXTURES else EMPTY_WO
        case_id = "CASE-" + uuid.uuid4().hex[:12].upper()
        with self.connection(write=True) as conn:
            if manual:
                work_order = self._uploaded_work_order(conn, reference)
            original = None
            if correction:
                original = self._get(conn, correction)
                if manual != (original.get("intake") == "manual"):
                    raise CaseConflict("Submit the correction through the original intake workflow.")
                if original["status"] not in ("Review queued", "Correction requested"):
                    raise CaseConflict("Only an open review case can receive corrected evidence.")
                newly_linked = manual and original["workOrder"].get("issue") and not work_order.get("issue")
                if original["invoice"]["digest"] == invoice["digest"] and not newly_linked:
                    raise CaseConflict("Submit a revised invoice with new evidence.")
                original_wo = original["linkedWorkOrder"]
                if original_wo and reference != original_wo:
                    raise CaseConflict("Correction must remain linked to the original work order.")
            decision = validate(invoice, work_order, reference, self._previous(conn, correction))
            case = {"id": case_id, "created": now(), **decision, "invoice": invoice, "workOrder": work_order,
                    "supportingAttachments": supporting,
                    "referenceData": {k: REFERENCE[k] for k in ("provenance", "supplier", "contract", "approval")},
                    "status": "SAP submitted" if decision["classification"] == AUTH else "Review queued",
                    "mail": None, "receipt": None, "supersedes": correction}
            if manual:
                case["intake"] = "manual"
            self.event(conn, case_id, "received", {"sha256": invoice["digest"], "methods": invoice["methods"],
                                                  "supportingAttachments": supporting})
            if original:
                original["status"] = "Superseded"
                original["replacementCaseId"] = case_id
                conn.execute("UPDATE cases SET content=? WHERE id=?", (as_json(original), correction))
                audit = {"reviewer": reviewer, "note": review_note, "replacementCaseId": case_id}
                self.event(conn, correction, "corrected_evidence_submitted", audit)
                self.event(conn, case_id, "human_correction", {**audit, "originalCaseId": correction})
            self.event(conn, case_id, "validated", {"classification": case["classification"],
                                                    "rationale": case["rationale"], "checks": case["checks"]})
            if case["classification"] == AUTH:
                self.event(conn, case_id, "policy_approved", {"policy": REFERENCE["approval"]["id"]})
                case["receipt"] = self._sap(conn, case)
            else:
                case["mail"] = self._mail(conn, case)
            conn.execute("INSERT INTO cases VALUES(?,?,?)", (case_id, case["created"], as_json(case)))
        return self.case(case_id)

    def review(self, case_id, action, reviewer, note):
        states = {"reject": "Rejected", "request_correction": "Correction requested"}
        if action not in states:
            raise ValueError("Use reject or request_correction, or submit a replacement invoice for revalidation.")
        with self.connection(write=True) as conn:
            case = self._get(conn, case_id)
            if case["status"] not in ("Review queued", "Correction requested"):
                raise CaseConflict("This case has no open review.")
            case["status"] = states[action]
            conn.execute("UPDATE cases SET content=? WHERE id=?", (as_json(case), case_id))
            self.event(conn, case_id, action, {"reviewer": redact(reviewer), "note": redact(note)})
        return self.case(case_id)


def run_batch():
    with TemporaryDirectory() as tmp:
        store = Store(Path(tmp) / "batch.sqlite3")
        return [store.process(fixture_data(wo, invoice=True), expected_wo=wo) for wo in FIXTURES]
