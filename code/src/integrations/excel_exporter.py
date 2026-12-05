"""Template-preserving outcome.xlsx exporter."""

from __future__ import annotations

import io
from pathlib import Path
from typing import Optional

import openpyxl

from ..models import CaseResult, Classification

DEFAULT_TEMPLATE_PATH = (
    Path(__file__).resolve().parents[3] / "docs" / "Data and FAQs" / "outcome.xlsx"
)

EXPECTED_HEADERS = [
    "WO#",
    "Description",
    "Completion Notes",
    "Classification",
    "Classification rationale",
    "Payment Request(JSON)",
]


def export_outcome_workbook(
    cases: list[CaseResult],
    output_path: Optional[str | Path] = None,
    template_path: Optional[str | Path] = None,
) -> bytes:
    """
    Populate the supplied outcome.xlsx template preserving its sheet structure and headers.
    Payment Request(JSON) is populated ONLY for Authorised cases.
    Returns workbook bytes (and optionally writes to output_path).
    """
    tpl = Path(template_path) if template_path else DEFAULT_TEMPLATE_PATH
    if tpl.exists():
        wb = openpyxl.load_workbook(tpl)
        ws = wb.active
        # Clear any pre-existing blank/placeholder rows below header row 1
        if ws.max_row > 1:
            ws.delete_rows(2, ws.max_row - 1)
    else:
        wb = openpyxl.Workbook()
        ws = wb.active
        ws.append(EXPECTED_HEADERS)

    sorted_cases = sorted(cases, key=lambda c: c.wo_number)
    for row_idx, case in enumerate(sorted_cases, start=2):
        completion_text = case.invoice.consolidated_work_summary or case.invoice.completion_notes or ""
        pr_json = (
            case.payment_request.model_dump_json()
            if case.classification == Classification.AUTHORISED and case.payment_request is not None
            else ""
        )
        ws.cell(row=row_idx, column=1, value=case.wo_number)
        ws.cell(row=row_idx, column=2, value=case.work_order.description or "")
        ws.cell(row=row_idx, column=3, value=completion_text)
        ws.cell(row=row_idx, column=4, value=case.classification.value)
        ws.cell(row=row_idx, column=5, value=case.rationale)
        ws.cell(row=row_idx, column=6, value=pr_json)

    buf = io.BytesIO()
    wb.save(buf)
    data = buf.getvalue()
    if output_path is not None:
        Path(output_path).write_bytes(data)
    return data
