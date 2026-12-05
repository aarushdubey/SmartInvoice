"""Ingestion orchestration: one document, one pair, loose files, archives and folders."""
from __future__ import annotations

from hashlib import sha256
from concurrent.futures import ProcessPoolExecutor, ThreadPoolExecutor, as_completed
from io import BytesIO
from pathlib import Path, PurePosixPath
from typing import Callable, Iterable, Optional
from zipfile import BadZipFile, ZipFile
import os

from src.models import SecurityCheckResult

from .classify import INVOICE, OTHER, WORK_ORDER, classify_text, word_count
from .config import LIMITS, Limits
from .fields import extract_invoice, extract_work_order, normal_id
from .reader import read_document
from .results import BatchIngestion, IngestedDocument, IngestedPair, IngestionIssue
from .security import INJECTION, redact
from .types import IngestionError, RawDocument

SUPPORTED_SUFFIXES = {".pdf", ".png", ".jpg", ".jpeg", ".tif", ".tiff", ".webp", ".bmp", ".gif"}
SHORT_SCAN_WORDS = 15


def security_report(raw: RawDocument, doc) -> SecurityCheckResult:
    findings = [f"hidden text removed: {h}" for h in raw.hidden_text[:10]]
    injected = any(INJECTION.search(line.text) for line in raw.lines) or any(INJECTION.search(h) for h in raw.hidden_text)
    if injected:
        findings.append("instruction-like text found in the document. It was treated as data only.")
    flagged = bool(getattr(doc, "bank_detail_change_flag", False))
    if flagged:
        findings.append("possible bank or remittance detail change")
    return SecurityCheckResult(injection_detected=injected, hidden_pdf_text_detected=bool(raw.hidden_text),
                               bank_change_flagged=flagged, findings=findings,
                               pii_redactions_count=redact(raw.text)[1])


def ingest_document(data: bytes, filename: Optional[str] = None, expected: Optional[str] = None,
                    limits: Limits = LIMITS) -> IngestedDocument:
    """Read, classify and extract one file. `expected` ("invoice" or "work_order") enforces the slot it was
    uploaded to. Without it the content alone decides. Failures are returned, never raised."""
    try:
        raw = read_document(data, limits)
    except IngestionError as exc:
        return IngestedDocument(ok=False, filename=filename,
                                error=IngestionIssue(code=exc.code, message=exc.message, document=filename))
    except Exception:  # an unexpected decoder fault must degrade to a rejected file, not abort a batch
        return IngestedDocument(ok=False, filename=filename, error=IngestionIssue(
            code="UNREADABLE", message="The document could not be processed.", document=filename))
    return classify_and_extract(raw, filename, expected)


def classify_and_extract(raw: RawDocument, filename: Optional[str], expected: Optional[str]) -> IngestedDocument:
    kind = classify_text(raw.text)
    want = {"invoice": INVOICE, "work_order": WORK_ORDER}.get(expected or "")
    short = word_count(raw.text) < SHORT_SCAN_WORDS
    if want and kind != want and not short:
        label = "an invoice" if kind == INVOICE else "a work order" if kind == WORK_ORDER else "not an invoice or work order"
        slot = "an invoice" if want == INVOICE else "a work order"
        return IngestedDocument(ok=False, filename=filename, sha256=raw.sha256, doc_type=kind, error=IngestionIssue(
            code="WRONG_DOCUMENT_TYPE", message=f"This looks like {label}, but {slot} was expected.", document=filename))
    if not want and kind == OTHER and not short:
        return IngestedDocument(ok=False, filename=filename, sha256=raw.sha256, doc_type=OTHER, error=IngestionIssue(
            code="NOT_A_BUSINESS_DOCUMENT", message="This does not look like an invoice or a work order.", document=filename))
    final = want or (kind if kind != OTHER else INVOICE)
    doc = extract_invoice(raw) if final == INVOICE else extract_work_order(raw)
    return IngestedDocument(ok=True, filename=filename, sha256=raw.sha256, doc_type=final,
                            invoice=doc if final == INVOICE else None, work_order=doc if final == WORK_ORDER else None,
                            security=security_report(raw, doc), warnings=list(doc.warnings))


def _task(args):  # top level so process pools can pickle it
    data, filename, expected, limits = args
    return ingest_document(data, filename, expected, limits)


def _merge_security(*parts: SecurityCheckResult) -> SecurityCheckResult:
    return SecurityCheckResult(
        injection_detected=any(p.injection_detected for p in parts),
        hidden_pdf_text_detected=any(p.hidden_pdf_text_detected for p in parts),
        bank_change_flagged=any(p.bank_change_flagged for p in parts),
        findings=[f for p in parts for f in p.findings], pii_redactions_count=sum(p.pii_redactions_count for p in parts))


def _status(wo: Optional[IngestedDocument], inv: Optional[IngestedDocument], issues: list[IngestionIssue]) -> str:
    if wo is None or inv is None:
        return "INCOMPLETE" if not any(i.code not in ("WORK_ORDER_NOT_FOUND", "INVOICE_NOT_FOUND") for i in issues) else "FAILED"
    if not (wo.ok and inv.ok):
        return "FAILED"
    clean = not [w for w in wo.warnings + inv.warnings if not w.startswith("ocr_identifier_repairs")]
    return "READY" if clean and not issues else "READY_WITH_WARNINGS"


CONFUSABLE = [set("4A"), set("0O"), set("1IL"), set("5S"), set("8B"), set("2Z"), set("6G"), set("7T")]


def ocr_equivalent(a: str, b: str) -> bool:
    """True when two identifiers differ only in characters OCR routinely swaps ("WO-114-4" and "WO-114-A")."""
    if a == b or len(a) != len(b):
        return False
    diffs = [(x, y) for x, y in zip(a, b) if x != y]
    return 0 < len(diffs) <= 2 and all(any(x in g and y in g for g in CONFUSABLE) for x, y in diffs)


def reconcile_reference(inv: Optional[IngestedDocument], wo: Optional[IngestedDocument]) -> Optional[IngestedDocument]:
    """If an OCR-read invoice reference is a look-alike of its paired work order's number, correct it and say so."""
    if not (inv and inv.ok and inv.invoice and wo and wo.ok and wo.work_order):
        return inv
    ref, number = inv.invoice.wo_reference, wo.work_order.wo_number
    if ref and ocr_equivalent(ref, number) and inv.invoice.extraction_method == "ocr":
        fixed = inv.invoice.model_copy(update={"wo_reference": number}, deep=True)
        field = fixed.field_evidence.get("wo")
        if field:
            field.value = number
        fixed.warnings.append(f"wo_reference_ocr_corrected:{ref}->{number}")
        return inv.model_copy(update={"invoice": fixed, "warnings": inv.warnings + [fixed.warnings[-1]]})
    return inv


def build_pair(label: str, wo: Optional[IngestedDocument], inv: Optional[IngestedDocument], link: str,
               extra_issues: Iterable[IngestionIssue] = ()) -> IngestedPair:
    issues = list(extra_issues)
    inv = reconcile_reference(inv, wo)
    for item in (wo, inv):
        if item is not None and item.error:
            issues.append(item.error)
    if wo is None:
        issues.append(IngestionIssue(code="WORK_ORDER_NOT_FOUND", message="No work order was supplied for this invoice."))
    if inv is None:
        issues.append(IngestionIssue(code="INVOICE_NOT_FOUND", message="No invoice was supplied for this work order."))
    parts = [d.security for d in (wo, inv) if d is not None]
    warnings = [f"{name}: {w}" for name, d in (("work order", wo), ("invoice", inv)) if d is not None for w in d.warnings]
    return IngestedPair(label=label, status=_status(wo, inv, issues),
                        work_order=wo.work_order if wo and wo.ok else None, invoice=inv.invoice if inv and inv.ok else None,
                        security=_merge_security(*parts) if parts else SecurityCheckResult(),
                        issues=issues, warnings=warnings, link=link)


class IngestionEngine:
    """Thread-pooled by default. Set executor="process" (or SMARTINVOICE_INGEST_EXECUTOR=process) to spread
    OCR across CPU cores for large batches."""

    def __init__(self, limits: Limits = LIMITS, workers: Optional[int] = None, executor: Optional[str] = None):
        self.limits = limits
        self.workers = workers or int(os.environ.get("SMARTINVOICE_INGEST_WORKERS", 0)) or min(4, os.cpu_count() or 1)
        self.executor = executor or os.environ.get("SMARTINVOICE_INGEST_EXECUTOR", "thread")

    def _map(self, jobs: list[tuple], progress: Optional[Callable[[int, int], None]] = None) -> list[IngestedDocument]:
        """Run documents in parallel, in input order. `progress(done, total)` fires as each one finishes."""
        total = len(jobs)
        if total <= 1 or self.workers <= 1:
            out = []
            for n, job in enumerate(jobs, 1):
                out.append(_task(job))
                if progress:
                    progress(n, total)
            return out
        pool = ProcessPoolExecutor if self.executor == "process" else ThreadPoolExecutor
        results: list[Optional[IngestedDocument]] = [None] * total
        with pool(max_workers=self.workers) as ex:
            futures = {ex.submit(_task, job): i for i, job in enumerate(jobs)}
            for n, future in enumerate(as_completed(futures), 1):
                results[futures[future]] = future.result()
                if progress:
                    progress(n, total)
        return results  # type: ignore[return-value]

    def ingest_document(self, data: bytes, filename: Optional[str] = None, expected: Optional[str] = None):
        return ingest_document(data, filename, expected, self.limits)

    def ingest_pair(self, work_order: Optional[bytes], invoice: Optional[bytes], label: Optional[str] = None) -> IngestedPair:
        jobs = [(d, n, e, self.limits) for d, n, e in ((work_order, "work_order", "work_order"), (invoice, "invoice", "invoice"))
                if d is not None]
        done = iter(self._map(jobs))
        wo = next(done) if work_order is not None else None
        inv = next(done) if invoice is not None else None
        label = label or (wo.work_order.wo_number if wo and wo.work_order else None) or \
            (inv.invoice.invoice_number if inv and inv.invoice else None) or "pair"
        return build_pair(label, wo, inv, "explicit")

    def ingest_files(self, files: list[tuple[str, bytes]],
                     progress: Optional[Callable[[int, int], None]] = None) -> BatchIngestion:
        """Any mix of PDFs and images. Content decides which is which. Folders pair their own two files;
        everything else is matched by the work-order number the invoice cites."""
        supported = [(n, d) for n, d in files if PurePosixPath(n).suffix.lower() in SUPPORTED_SUFFIXES
                     and not PurePosixPath(n).name.startswith(".")]
        rejected = [IngestionIssue(code="UNSUPPORTED_TYPE", message="Not a PDF or image file.", document=n)
                    for n, _ in files if (n, _) not in supported and not PurePosixPath(n).name.startswith(".")
                    and not n.endswith("/")]
        unique: dict[str, int] = {}
        jobs = []
        for n, d in supported:
            key = sha256(d).hexdigest()
            if key not in unique:
                unique[key] = len(jobs)
                jobs.append((d, n, None, self.limits))
        results = self._map(jobs, progress)
        named = []
        for n, d in supported:
            first = results[unique[sha256(d).hexdigest()]]
            named.append((n, first.model_copy(update={"filename": n})))
        pairs, used = [], set()
        by_folder: dict[str, list[tuple[str, IngestedDocument]]] = {}
        for n, r in named:
            by_folder.setdefault(str(PurePosixPath(n).parent), []).append((n, r))
        for folder, group in sorted(by_folder.items()):
            wos = [(n, r) for n, r in group if r.doc_type == WORK_ORDER and r.ok]
            invs = [(n, r) for n, r in group if r.doc_type == INVOICE and r.ok]
            if folder not in (".", "") and len(wos) == 1 and len(invs) == 1:
                (wn, w), (inn, i) = wos[0], invs[0]
                extra = []
                i = reconcile_reference(i, w)
                ref = i.invoice.wo_reference if i.invoice else None
                if ref and w.work_order and ref != w.work_order.wo_number:
                    extra.append(IngestionIssue(code="WORK_ORDER_REFERENCE_MISMATCH", document=inn, message=(
                        f"The invoice cites {ref} but the work order in the same folder is {w.work_order.wo_number}.")))
                pairs.append(build_pair(PurePosixPath(folder).name, w, i, "folder", extra))
                used.update({wn, inn})
        remaining = [(n, r) for n, r in named if n not in used]
        orders = {r.work_order.wo_number: (n, r) for n, r in remaining if r.doc_type == WORK_ORDER and r.ok}
        matched = set()
        for n, r in remaining:
            if r.doc_type == INVOICE and r.ok:
                ref = r.invoice.wo_reference
                hit = orders.get(ref) if ref else None
                if ref and not hit:
                    hit = next((o for number, o in orders.items() if ocr_equivalent(ref, number)), None)
                if hit:
                    matched.add(hit[0])
                pairs.append(build_pair(ref or Path(n).stem, hit[1] if hit else None, r,
                                        "work_order_reference" if hit else "none"))
        for number, (n, r) in orders.items():
            if n not in matched:
                pairs.append(build_pair(number, r, None, "none"))
        for n, r in remaining:
            if not r.ok:
                rejected.append(r.error or IngestionIssue(code="UNREADABLE", message="Unreadable.", document=n))
        summary: dict[str, int] = {}
        for p in pairs:
            summary[p.status] = summary.get(p.status, 0) + 1
        summary["rejected_files"] = len(rejected)
        return BatchIngestion(pairs=pairs, rejected=rejected, summary=summary)

    def ingest_archive(self, data: bytes, progress: Optional[Callable[[int, int], None]] = None) -> BatchIngestion:
        return self.ingest_files(read_archive(data, self.limits), progress)

    def ingest_directory(self, directory: str | Path) -> BatchIngestion:
        root = Path(directory)
        files = []
        for p in sorted(root.rglob("*")):
            if p.is_file() and p.stat().st_size <= self.limits.SI_MAX_FILE_BYTES:
                files.append((p.relative_to(root).as_posix(), p.read_bytes()))
        return self.ingest_files(files)


def read_archive(data: bytes, limits: Limits = LIMITS) -> list[tuple[str, bytes]]:
    """Read a ZIP into memory with zip-bomb, path-traversal and size defences. Nothing touches the disk."""
    try:
        archive = ZipFile(BytesIO(data))
    except BadZipFile as exc:
        raise IngestionError("CORRUPT_ARCHIVE", "The upload is not a valid ZIP archive.") from exc
    with archive:
        infos = [i for i in archive.infolist() if not i.is_dir()]
        if len(infos) > limits.SI_MAX_ARCHIVE_FILES:
            raise IngestionError("ARCHIVE_TOO_MANY_FILES", f"The archive has more than {limits.SI_MAX_ARCHIVE_FILES} files.")
        if sum(i.file_size for i in infos) > limits.SI_MAX_ARCHIVE_BYTES:
            raise IngestionError("ARCHIVE_TOO_LARGE", "The archive expands beyond the size limit.")
        out = []
        for info in infos:
            name = info.filename.replace("\\", "/")
            parts = PurePosixPath(name).parts
            if name.startswith("/") or ".." in parts or info.flag_bits & 0x1 or "__MACOSX" in parts:
                continue  # traversal, encrypted and resource-fork entries are skipped, never extracted
            if info.compress_size and info.file_size / info.compress_size > limits.SI_MAX_COMPRESSION_RATIO \
                    and info.file_size > 1024 * 1024:
                continue  # implausible compression ratio: zip bomb
            if info.file_size > limits.SI_MAX_FILE_BYTES:
                continue
            out.append((name, archive.read(info)))
        return out
