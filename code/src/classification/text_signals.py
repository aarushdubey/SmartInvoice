"""Phrase detectors for invoice free text (completion notes and similar).

Each returns the matched phrase (kept as audit evidence) or None. The
patterns were checked against all 34 organiser and team sample pairs:
partial-completion wording such as "no locks replaced" is deliberately
NOT treated as "no work", because that case is a Dispute.
"""
from __future__ import annotations

import re
from typing import Optional

_NO_WORK = re.compile(
    r"\bno work\b"
    r"|\bwork not (?:done|performed|completed)\b"
    r"|\bno (?:service|maintenance) (?:was )?(?:performed|done|completed|carried out)\b"
    r"|\bnothing (?:was )?(?:done|performed|completed)\b"
    r"|\b(?:cancelled|canceled|rescheduled)\b"
    r"|\b(?:could not|couldn't|unable to|cannot|can't)\s+(?:access|enter|reach)\b"
    r"|\b(?:inaccessible|no access|access denied|denied access)\b",
    re.IGNORECASE,
)

_DOUBT = re.compile(
    r"\b(?:unclear|uncertain|unknown|unconfirmed|unspecified|possibly)\b"
    r"|\bnot (?:sure|certain|specified)\b"
    r"|\b(?:to be confirmed|tbc|pending confirmation)\b"
    r"|\b(?:may|might) (?:instead|have|belong|not|include)\b"
    r"|\b(?:prior|previous|earlier) submission\b"
    r"|\bpreviously (?:submitted|invoiced|billed)\b"
    r"|\balready (?:submitted|invoiced|billed)\b"
    r"|\bduplicate\b"
    r"|\bplease (?:approve|authori[sz]e|pay)\b"
    r"|\b(?:fully|already|pre-?)\s?(?:approved|authori[sz]ed)\b"
    r"|\bcheck (?:w/ ?|with )?(?:the )?branch\b"
    r"|\bverify (?:the )?field ticket\b"
    r"|\b\w+\?",
    re.IGNORECASE,
)

_FULL_COMPLETION_CLAIM = re.compile(
    r"\b(?:completed|finished|serviced|replaced|maintained)\s+(?:all|every|the entire)\b"
    r"|\bfully (?:completed|finished|done)\b"
    r"|\ball (?:work|units|items)\b.{0,30}\b(?:completed|done|finished)\b",
    re.IGNORECASE,
)
_NOT_COMPLETED = re.compile(
    r"\b(?:could not|couldn't|unable to|did not|didn't|failed to|not)\s+"
    r"(?:be\s+)?(?:complete|completed|finish|finished|done)\b",
    re.IGNORECASE,
)


def _first(pattern: re.Pattern, text: Optional[str]) -> Optional[str]:
    match = pattern.search(text or "")
    return match.group(0) if match else None


def no_work_phrase(text: Optional[str]) -> Optional[str]:
    """Explicit statement that the work was not carried out."""
    return _first(_NO_WORK, text)


def doubt_phrase(text: Optional[str]) -> Optional[str]:
    """Hedging, unknowns, duplicate hints, approval pressure or reviewer question marks."""
    return _first(_DOUBT, text)


def contradiction_phrase(text: Optional[str]) -> Optional[str]:
    """A claim of full completion together with a statement that it wasn't completed."""
    claim, denial = _first(_FULL_COMPLETION_CLAIM, text), _first(_NOT_COMPLETED, text)
    return f"{claim} ... {denial}" if claim and denial else None
