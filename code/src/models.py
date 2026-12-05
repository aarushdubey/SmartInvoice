"""Canonical Pydantic v2 schemas for SmartInvoice AI (UC05)."""

from __future__ import annotations

from datetime import datetime, timezone
from enum import Enum
from typing import Any, Literal, Optional
from pydantic import BaseModel, Field, field_validator


class Classification(str, Enum):
    """Exact 4 allowed classifications from docs/Data and FAQs/FAQ.md (Q13)."""

    AUTHORISED = "Authorised"
    WORK_NOT_DONE = "Work not done"
    DISPUTE = "Dispute"
    NEED_REVIEW = "Need Review"


class FieldStatus(str, Enum):
    """Distinction required by validation spec for every compared field."""

    PRESENT_MATCH = "PRESENT_MATCH"
    PRESENT_CONFLICT = "PRESENT_CONFLICT"
    MISSING = "MISSING"
    UNREADABLE_UNCERTAIN = "UNREADABLE_UNCERTAIN"
    NOT_APPLICABLE = "NOT_APPLICABLE"


class RuleVerdict(str, Enum):
    PASS = "PASS"
    FAIL = "FAIL"
    REVIEW = "REVIEW"


class CaseStatus(str, Enum):
    PROCESSING = "PROCESSING"
    AUTHORISED = "AUTHORISED"
    EXCEPTION = "EXCEPTION"
    OVERRIDDEN = "OVERRIDDEN"
    FAILED = "FAILED"


class BatchStatus(str, Enum):
    QUEUED = "QUEUED"
    RUNNING = "RUNNING"
    COMPLETED = "COMPLETED"
    COMPLETED_WITH_ERRORS = "COMPLETED_WITH_ERRORS"
    FAILED = "FAILED"


class BoundingBox(BaseModel):
    page: int = Field(ge=1)
    x0: float
    y0: float
    x1: float
    y1: float


class ExtractedField(BaseModel):
    """Any extracted field with confidence, source snippet, and optional bbox."""

    value: Any = None
    confidence: float = Field(default=1.0, ge=0.0, le=1.0)
    source_snippet: Optional[str] = None
    bbox: Optional[BoundingBox] = None
    extraction_method: Literal["digital_pdf", "ocr", "llm_fallback", "derived"] = "digital_pdf"


class LineItem(BaseModel):
    raw_description: str
    normalized_item: str  # e.g., SD_BOX, LOCK_REPLACEMENT, or slugified service
    quantity: Optional[float] = None
    unit_rate: Optional[float] = None
    amount: Optional[float] = None
    confidence: float = Field(default=1.0, ge=0.0, le=1.0)


class IngestionMeta(BaseModel):
    """How a document was read. Lets reviewers judge extraction quality without re-opening the file."""

    kind: str = ""                       # pdf | png | jpeg | tiff | ...
    size_bytes: int = 0
    pages: int = 0
    page_methods: list[str] = Field(default_factory=list)   # pdf_text | ocr per page
    ocr_backend: Optional[str] = None
    ocr_variants: list[str] = Field(default_factory=list)
    min_page_confidence: float = Field(default=0.0, ge=0.0, le=1.0)
    hidden_text_findings: list[str] = Field(default_factory=list)
    elapsed_ms: int = 0


class WorkOrderDoc(BaseModel):
    wo_number: str
    description: str = ""
    requester: Optional[str] = None
    assigned_vendor_name: Optional[str] = None
    assigned_vendor_id: Optional[str] = None
    branch_location: Optional[str] = None
    wo_date: Optional[str] = None
    field_ticket: Optional[str] = None
    coordinator: Optional[str] = None
    currency: str = "USD"
    authorized_estimate: Optional[float] = None
    line_items: list[LineItem] = Field(default_factory=list)
    site_instructions: Optional[str] = None
    raw_text_redacted: str = ""
    extraction_method: Literal["digital_pdf", "ocr"] = "digital_pdf"
    overall_confidence: float = Field(default=1.0, ge=0.0, le=1.0)
    sha256: str = ""
    warnings: list[str] = Field(default_factory=list)
    field_evidence: dict[str, ExtractedField] = Field(default_factory=dict)
    description_quantities: dict[str, float] = Field(default_factory=dict)   # counts stated in the description
    ingestion: IngestionMeta = Field(default_factory=IngestionMeta)


class InvoiceDoc(BaseModel):
    invoice_number: Optional[str] = None
    invoice_date: Optional[str] = None
    wo_reference: Optional[str] = None
    bill_to: Optional[str] = None
    issued_by_name: Optional[str] = None
    issued_by_vendor_id: Optional[str] = None
    branch_location: Optional[str] = None
    field_ticket: Optional[str] = None
    payment_terms: Optional[str] = None
    currency: str = "USD"
    completion_notes: str = ""
    consolidated_work_summary: str = ""
    line_items: list[LineItem] = Field(default_factory=list)
    subtotal: Optional[float] = None
    tax_amount: Optional[float] = None
    total_amount: Optional[float] = None
    technician: Optional[str] = None
    bank_detail_change_flag: bool = False
    amendment_attached: bool = False
    raw_text_redacted: str = ""
    extraction_method: Literal["digital_pdf", "ocr"] = "digital_pdf"
    overall_confidence: float = Field(default=1.0, ge=0.0, le=1.0)
    sha256: str = ""
    warnings: list[str] = Field(default_factory=list)
    field_evidence: dict[str, ExtractedField] = Field(default_factory=dict)
    reported_quantities: dict[str, float] = Field(default_factory=dict)      # normalized_item -> completed count
    quantity_flags: list[str] = Field(default_factory=list)                  # why a count is doubtful
    no_work_stated: bool = False
    conflicting_quantities: bool = False
    ingestion: IngestionMeta = Field(default_factory=IngestionMeta)


class FieldComparison(BaseModel):
    field_name: str
    wo_value: Any = None
    invoice_value: Any = None
    status: FieldStatus
    evidence: Optional[str] = None


class RuleResult(BaseModel):
    rule_id: str
    rule_name: str
    verdict: RuleVerdict
    reason: str
    evidence: Optional[str] = None


class SecurityCheckResult(BaseModel):
    injection_detected: bool = False
    hidden_pdf_text_detected: bool = False
    bank_change_flagged: bool = False
    findings: list[str] = Field(default_factory=list)
    pii_redactions_count: int = 0


# ---- Strict Payment Request Schema (matches docs/Data and FAQs/payment-request-template.json) ----

class PaymentInvoiceRef(BaseModel):
    invoiceNumber: str
    invoiceDate: str
    amount: float = Field(gt=0)


class PaymentWorkOrderRef(BaseModel):
    workOrderNumber: str
    description: str


class PaymentVendorRef(BaseModel):
    vendorId: str
    vendorName: str


class PaymentMethodDetails(BaseModel):
    paymentMethod: str = "BANK_TRANSFER"
    paymentAmount: float = Field(gt=0)


class PaymentRequest(BaseModel):
    """Exact schema matching docs/Data and FAQs/payment-request-template.json."""

    paymentRequestId: str
    currency: str = "USD"
    invoice: PaymentInvoiceRef
    workOrder: PaymentWorkOrderRef
    vendor: PaymentVendorRef
    payment: PaymentMethodDetails

    @field_validator("paymentRequestId")
    @classmethod
    def non_empty_id(cls, v: str) -> str:
        if not v.strip():
            raise ValueError("paymentRequestId cannot be empty")
        return v


class CaseResult(BaseModel):
    case_id: str
    wo_number: str
    invoice_number: Optional[str] = None
    status: CaseStatus
    classification: Classification
    rationale: str
    overall_confidence: float = Field(ge=0.0, le=1.0)
    work_order: WorkOrderDoc
    invoice: InvoiceDoc
    comparisons: list[FieldComparison] = Field(default_factory=list)
    rules: list[RuleResult] = Field(default_factory=list)
    security: SecurityCheckResult = Field(default_factory=SecurityCheckResult)
    payment_request: Optional[PaymentRequest] = None
    created_at: str = Field(default_factory=lambda: datetime.now(timezone.utc).isoformat())
    updated_at: str = Field(default_factory=lambda: datetime.now(timezone.utc).isoformat())


class HumanOverrideRequest(BaseModel):
    new_classification: Classification
    reviewer_name: str = Field(min_length=2, max_length=100)
    override_reason: str = Field(min_length=5, max_length=1000)
