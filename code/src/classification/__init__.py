"""Rules-engine classification of a work-order/invoice pair into the four allowed classes."""
from .rules_engine import ClassificationOutcome, classify

__all__ = ["ClassificationOutcome", "classify"]
