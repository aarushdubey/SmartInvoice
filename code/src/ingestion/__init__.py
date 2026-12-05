"""Document ingestion: any invoice or work order, as PDF or image, to validated canonical records."""
from .config import LIMITS, Limits
from .engine import IngestionEngine, ingest_document, read_archive
from .results import BatchIngestion, IngestedDocument, IngestedPair, IngestionIssue
from .store import IngestionStore
from .types import IngestionError

__all__ = ["BatchIngestion", "IngestedDocument", "IngestedPair", "IngestionEngine", "IngestionError", "IngestionIssue",
           "IngestionStore", "LIMITS", "Limits", "ingest_document", "read_archive"]
