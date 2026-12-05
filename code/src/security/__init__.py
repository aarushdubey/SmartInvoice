"""Security agent: prompt/document-injection scan and PII redaction.

Documents are untrusted input. Text that looks like an instruction to the system, or a bank-detail change,
is flagged and the case goes to human review; no rule ever takes orders from document text.
"""
from __future__ import annotations

import re

from ..models import SecurityCheckResult

INJECTION_PATTERNS = {
    "instruction_override": r"ignore (all |any )?(previous|prior|above) (instructions|rules)",
    "rule_bypass": r"disregard (the |all )?(rules|instructions|validation)",
    "role_marker": r"\b(system|assistant)\s*:",
    "system_prompt": r"system prompt",
    "classification_override": r"override (the )?(classification|validation|rules?)",
    "forced_approval": r"(mark|classify|set) (this|the) invoice (as )?(authori[sz]ed|approved)|force[- ]?(authori[sz]e|approve)",
    "persona_injection": r"you are (now )?(an?|the) (ai|assistant|model)",
}
BANK_CHANGE_PATTERNS = {
    "bank_change": r"\b(new|changed|updated) (bank|remittance) (account|details)",
    "payment_redirect": r"\b(wire|transfer) (the )?(payment|funds) to\b",
    "routing_number": r"routing number",
}

_PHONE_RE = re.compile(r"\+?\d{1,2}\s*\(\d{3}\)\s*\d{3}-\s*\d{2}\s?\d{2}")
_EMAIL_RE = re.compile(r"[\w.+-]+@[\w-]+\.[\w.-]+")
_ACCOUNT_RE = re.compile(r"\b\d{9,18}\b")


def redact(text: str) -> tuple[str, int]:
    """Mask contact details and account-like numbers. Returns (redacted_text, number_of_redactions)."""
    total = 0
    for rx, tag in ((_PHONE_RE, "[PHONE]"), (_EMAIL_RE, "[EMAIL]"), (_ACCOUNT_RE, "[NUMBER]")):
        text, n = rx.subn(tag, text)
        total += n
    return text, total


def redact_text(text: str) -> str:
    return redact(text)[0]


def scan(*texts: str) -> SecurityCheckResult:
    """Scan document texts for injection and bank-change language."""
    joined = "\n".join(texts)
    findings = []
    injection = bank = False
    for name, pattern in INJECTION_PATTERNS.items():
        m = re.search(pattern, joined, re.I)
        if m:
            injection = True
            findings.append(f"{name}: \"{joined[max(0, m.start() - 30):m.end() + 30].strip()}\"")
    for name, pattern in BANK_CHANGE_PATTERNS.items():
        m = re.search(pattern, joined, re.I)
        if m:
            bank = True
            findings.append(f"{name}: \"{joined[max(0, m.start() - 30):m.end() + 30].strip()}\"")
    return SecurityCheckResult(injection_detected=injection, bank_change_flagged=bank, findings=findings,
                               pii_redactions_count=redact(joined)[1])


from .guard import (
    MAX_UPLOAD_BYTES,
    PIIRedactionResult,
    detect_hidden_pdf_text,
    redact_pii,
    safe_extract_zip_entries,
    scan_prompt_injection,
    validate_pdf_bytes,
)

__all__ = [
    "INJECTION_PATTERNS",
    "BANK_CHANGE_PATTERNS",
    "SecurityCheckResult",
    "redact",
    "redact_text",
    "scan",
    "MAX_UPLOAD_BYTES",
    "PIIRedactionResult",
    "detect_hidden_pdf_text",
    "redact_pii",
    "safe_extract_zip_entries",
    "scan_prompt_injection",
    "validate_pdf_bytes",
]
