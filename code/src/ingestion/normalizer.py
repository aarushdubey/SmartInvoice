"""Text, ID, quantity-word, currency, and service-item normalization utilities."""

from __future__ import annotations

import re
from typing import Optional
from rapidfuzz import fuzz

NUMBER_WORDS: dict[str, int] = {
    "zero": 0,
    "no": 0,
    "none": 0,
    "one": 1,
    "two": 2,
    "three": 3,
    "four": 4,
    "five": 5,
    "six": 6,
    "seven": 7,
    "eight": 8,
    "nine": 9,
    "ten": 10,
    "eleven": 11,
    "twelve": 12,
    "thirteen": 13,
    "fourteen": 14,
    "fifteen": 15,
    "sixteen": 16,
    "seventeen": 17,
    "eighteen": 18,
    "nineteen": 19,
    "twenty": 20,
    "thirty": 30,
    "forty": 40,
    "fifty": 50,
    "sixty": 60,
    "seventy": 70,
    "eighty": 80,
    "ninety": 90,
}

KNOWN_SERVICE_ALIASES: dict[str, list[str]] = {
    "SD_BOX": [
        "sd box maintenance",
        "sd box",
        "sd boxes",
        "safe deposit box",
        "safe deposit boxes",
        "deposit box",
        "deposit boxes",
        "boxes",
        "box",
    ],
    "LOCK_REPLACEMENT": [
        "dual-custody lock replacement",
        "dual custody lock replacement",
        "lock replacement",
        "dual-custody lock",
        "dual custody lock",
        "locks replaced",
        "lock replaced",
        "locks",
        "lock",
    ],
    "LOCK_INSPECTION": [
        "lock inspection",
        "inspected locks",
        "inspected lock",
        "lock servicing",
    ],
}


def normalize_id(raw: Optional[str]) -> Optional[str]:
    """Normalize WO/Invoice IDs, fixing OCR spaces (e.g. 'WO-1 18-A' -> 'WO-118-A') and dashes."""
    if not raw:
        return None
    cleaned = raw.strip().upper().replace("–", "-").replace("—", "-")
    cleaned = re.sub(r"\s*-\s*", "-", cleaned)
    cleaned = re.sub(r"\s+", "", cleaned)
    # Fix common OCR leading '1NV-' -> 'INV-' and 'WO104-A' -> 'WO-104-A'
    cleaned = re.sub(r"^1NV-", "INV-", cleaned)
    cleaned = re.sub(r"^WO(\d)", r"WO-\1", cleaned)
    return cleaned


def replace_number_words(text: str) -> str:
    """Convert idiomatic and written numbers ('a dozen', 'three', 'twenty') to digits."""
    out = re.sub(r"\ba\s+dozen\b", "12", text, flags=re.I)
    out = re.sub(r"\bhalf\s+a\s+dozen\b", "6", out, flags=re.I)
    out = re.sub(r"\ba\s+couple\s+of\b", "2", out, flags=re.I)

    def _repl(match: re.Match[str]) -> str:
        word = match.group(0).lower()
        return str(NUMBER_WORDS[word])

    pattern = re.compile(r"\b(" + "|".join(NUMBER_WORDS.keys()) + r")\b", re.I)
    return pattern.sub(_repl, out)


def normalize_service_name(raw: str) -> str:
    """
    Map service descriptions to canonical item keys using exact aliases + fuzzy matching,
    falling back to a clean uppercase slug for unseen services (e.g. 'AC Repair' -> 'AC_REPAIR').
    """
    low = re.sub(r"\s+", " ", raw.strip().lower())
    if not low:
        return "UNKNOWN_SERVICE"

    # Special check for inspection/servicing vs replacement
    if ("inspect" in low or "servic" in low or "lubricat" in low) and "lock" in low and "replac" not in low:
        return "LOCK_INSPECTION"

    for canonical, aliases in KNOWN_SERVICE_ALIASES.items():
        for alias in aliases:
            if alias in low:
                return canonical

    # Fuzzy match for OCR/typo resilience against known aliases
    best_score = 0.0
    best_key: Optional[str] = None
    for canonical, aliases in KNOWN_SERVICE_ALIASES.items():
        for alias in aliases:
            if len(alias) < 5:
                continue
            score = fuzz.partial_ratio(alias, low)
            if score > best_score:
                best_score = score
                best_key = canonical
    if best_score >= 86.0 and best_key:
        return best_key

    # Generalize cleanly for unseen services (e.g., "AC Repair" -> "AC_REPAIR")
    slug = re.sub(r"[^A-Z0-9]+", "_", raw.strip().upper()).strip("_")
    return slug[:64] or "UNKNOWN_SERVICE"


def detect_currency(text: str) -> str:
    """Detect currency code from symbols or ISO codes."""
    if "₹" in text or re.search(r"\bINR\b", text, re.I):
        return "INR"
    if "€" in text or re.search(r"\bEUR\b", text, re.I):
        return "EUR"
    if "£" in text or re.search(r"\bGBP\b", text, re.I):
        return "GBP"
    return "USD"


def parse_amount(raw: str) -> Optional[float]:
    """Parse monetary strings like '$490.00', '₹25,000', '1,200.50' into float."""
    if not raw:
        return None
    cleaned = re.sub(r"[$₹€£,\s]", "", raw.strip())
    m = re.search(r"-?\d+(?:\.\d{1,2})?", cleaned)
    if not m:
        return None
    try:
        return round(float(m.group(0)), 2)
    except ValueError:
        return None
