"""Document ingestion: any invoice or work order, as PDF or image, to validated canonical records."""
from .config import LIMITS, Limits
from .engine import IngestionEngine, ingest_document, read_archive
from .extractor import ExtractedTextResult, extract_pdf_content, parse_invoice, parse_work_order
from .normalizer import (
    detect_currency,
    normalize_id,
    normalize_service_name,
    parse_amount,
    replace_number_words,
)
from .pairer import PairedDocumentSet, PairingReport, discover_and_pair_zip
from .results import BatchIngestion, IngestedDocument, IngestedPair, IngestionIssue
from .store import IngestionStore
from .types import IngestionError

__all__ = [
    "BatchIngestion",
    "ExtractedTextResult",
    "IngestedDocument",
    "IngestedPair",
    "IngestionEngine",
    "IngestionError",
    "IngestionIssue",
    "IngestionStore",
    "LIMITS",
    "Limits",
    "PairedDocumentSet",
    "PairingReport",
    "detect_currency",
    "discover_and_pair_zip",
    "extract_pdf_content",
    "ingest_document",
    "normalize_id",
    "normalize_service_name",
    "parse_amount",
    "parse_invoice",
    "parse_work_order",
    "read_archive",
    "replace_number_words",
]
