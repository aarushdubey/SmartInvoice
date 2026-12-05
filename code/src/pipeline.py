"""End-to-end single-pair pipeline entrypoint used by scorecard and CLI."""

from __future__ import annotations

from pathlib import Path

from src.agents.orchestrator import process_pair as orchestrate_pair
from src.ingestion.extractor import parse_invoice, parse_work_order
from src.models import CaseResult


def process_pair(wo_pdf: Path, inv_pdf: Path) -> CaseResult:
    """Parse a Work Order PDF and Invoice PDF and run the reconciliation & rule pipeline."""
    wo_path = Path(wo_pdf)
    inv_path = Path(inv_pdf)
    wo = parse_work_order(wo_path.read_bytes(), filename=wo_path.name)
    inv = parse_invoice(inv_path.read_bytes(), filename=inv_path.name)
    return orchestrate_pair(wo, inv, conn=None, persist=False)
