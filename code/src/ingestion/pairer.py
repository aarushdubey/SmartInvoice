"""Metadata-first Work Order and Invoice discovery & pairing."""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import PurePosixPath

from ..models import InvoiceDoc, WorkOrderDoc
from ..security import safe_extract_zip_entries
from .extractor import parse_invoice, parse_work_order
from .normalizer import normalize_id


@dataclass
class PairedDocumentSet:
    pair_key: str
    work_order: WorkOrderDoc
    invoice: InvoiceDoc
    wo_filename: str
    invoice_filename: str


@dataclass
class PairingReport:
    pairs: list[PairedDocumentSet] = field(default_factory=list)
    errors: list[dict[str, str]] = field(default_factory=list)


def discover_and_pair_zip(zip_bytes: bytes) -> PairingReport:
    """
    Safely stream a ZIP archive, extract PDFs, and pair Work Orders with Invoices
    primarily by extracted WO identifier metadata (falling back to folder name).
    Malformed or unpaired files are recorded in `errors` without aborting the batch.
    """
    report = PairingReport()
    wos_by_id: dict[str, tuple[str, WorkOrderDoc]] = {}
    invs_by_wo_ref: dict[str, list[tuple[str, InvoiceDoc]]] = {}
    folder_buckets: dict[str, dict[str, tuple[str, bytes]]] = {}

    for rel_path, content in safe_extract_zip_entries(zip_bytes):
        if not rel_path.lower().endswith(".pdf"):
            continue
        p = PurePosixPath(rel_path)
        folder = str(p.parent) if str(p.parent) != "." else p.stem
        is_invoice = "invoice" in p.stem.lower() or "inv" in p.stem.lower()
        bucket = folder_buckets.setdefault(folder, {})
        bucket["invoice" if is_invoice else "wo"] = (rel_path, content)

    # Parse all files with partial-failure isolation
    unmatched_invoices: list[tuple[str, str, InvoiceDoc]] = []
    for folder, docs in sorted(folder_buckets.items()):
        folder_wo_hint = normalize_id(PurePosixPath(folder).name)
        if "wo" in docs:
            wo_path, wo_bytes = docs["wo"]
            try:
                wo_doc = parse_work_order(wo_bytes, fallback_wo_number=folder_wo_hint, filename=wo_path)
                wos_by_id[wo_doc.wo_number] = (wo_path, wo_doc)
            except Exception as exc:
                report.errors.append({"file": wo_path, "error": str(exc)})
        if "invoice" in docs:
            inv_path, inv_bytes = docs["invoice"]
            try:
                inv_doc = parse_invoice(inv_bytes, filename=inv_path)
                ref = inv_doc.wo_reference or folder_wo_hint or "UNKNOWN"
                invs_by_wo_ref.setdefault(ref, []).append((inv_path, inv_doc))
                unmatched_invoices.append((folder_wo_hint or "", inv_path, inv_doc))
            except Exception as exc:
                report.errors.append({"file": inv_path, "error": str(exc)})

    paired_inv_paths: set[str] = set()
    for wo_id, (wo_path, wo_doc) in wos_by_id.items():
        matched = invs_by_wo_ref.get(wo_id, [])
        if not matched:
            # Fallback: check if an invoice in the same folder belongs to this WO
            for folder_hint, inv_path, inv_doc in unmatched_invoices:
                if inv_path not in paired_inv_paths and folder_hint == wo_id:
                    matched = [(inv_path, inv_doc)]
                    break
        if not matched:
            report.errors.append({"file": wo_path, "error": f"No matching invoice found for {wo_id}"})
            continue
        for inv_path, inv_doc in matched:
            paired_inv_paths.add(inv_path)
            report.pairs.append(
                PairedDocumentSet(
                    pair_key=wo_id,
                    work_order=wo_doc,
                    invoice=inv_doc,
                    wo_filename=wo_path,
                    invoice_filename=inv_path,
                )
            )

    for _, inv_path, inv_doc in unmatched_invoices:
        if inv_path not in paired_inv_paths:
            report.errors.append(
                {"file": inv_path, "error": f"Orphan invoice: no matching Work Order for ref {inv_doc.wo_reference}"}
            )

    return report
