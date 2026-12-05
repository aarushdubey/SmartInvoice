"""Typed outputs of ingestion: what downstream validation receives."""
from __future__ import annotations

from typing import Optional

from pydantic import BaseModel, Field

from src.models import InvoiceDoc, SecurityCheckResult, WorkOrderDoc


class IngestionIssue(BaseModel):
    code: str
    message: str
    document: Optional[str] = None


class IngestedDocument(BaseModel):
    ok: bool
    filename: Optional[str] = None
    sha256: Optional[str] = None
    doc_type: str = "UNKNOWN"                # INVOICE | WORK_ORDER | OTHER | UNKNOWN
    work_order: Optional[WorkOrderDoc] = None
    invoice: Optional[InvoiceDoc] = None
    security: SecurityCheckResult = Field(default_factory=SecurityCheckResult)
    error: Optional[IngestionIssue] = None
    warnings: list[str] = Field(default_factory=list)
    from_cache: bool = False

    @property
    def doc(self):
        return self.invoice or self.work_order


class IngestedPair(BaseModel):
    label: str
    status: str                              # READY | READY_WITH_WARNINGS | INCOMPLETE | FAILED
    work_order: Optional[WorkOrderDoc] = None
    invoice: Optional[InvoiceDoc] = None
    security: SecurityCheckResult = Field(default_factory=SecurityCheckResult)
    issues: list[IngestionIssue] = Field(default_factory=list)
    warnings: list[str] = Field(default_factory=list)
    link: str = "folder"                     # folder | work_order_reference | explicit


class BatchIngestion(BaseModel):
    pairs: list[IngestedPair]
    rejected: list[IngestionIssue] = Field(default_factory=list)   # files that were not usable documents
    summary: dict[str, int] = Field(default_factory=dict)
