"""AI ledger: every model call is recorded so it can be audited, reproduced, replayed and rolled back.

One row per call in table `llm_calls` (same SQLite database as the rest of the app): which model (name + exact
digest), which prompt version (+ hash of the template), fingerprint of the exact input, generation settings
(temperature 0, fixed seed), the redacted prompt, raw answer, verified verdict and timing. Each call is also
appended to the hash-chained `audit_logs`, so AI activity is tamper-evident like every other decision.
A cache keyed on (input, prompt version, model digest) means identical documents always get the identical
answer and are never sent to the model twice.
"""
from __future__ import annotations

import json
import sqlite3
import uuid
from datetime import datetime, timezone
from typing import Any, Optional

from ..db.database import append_audit_log

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS llm_calls (
    call_id TEXT PRIMARY KEY,
    case_id TEXT,
    created_at TEXT NOT NULL,
    provider TEXT NOT NULL,
    model TEXT,
    model_digest TEXT,
    prompt_version TEXT NOT NULL,
    prompt_sha256 TEXT NOT NULL,
    input_sha256 TEXT NOT NULL,
    options_json TEXT NOT NULL,
    prompt_text TEXT,
    response_raw TEXT,
    parsed_json TEXT,
    verdict TEXT,
    verdict_reason TEXT,
    suggested_classification TEXT,
    latency_ms INTEGER,
    cache_hit INTEGER NOT NULL DEFAULT 0,
    error TEXT,
    replay_of TEXT
);
CREATE INDEX IF NOT EXISTS idx_llm_cache ON llm_calls(input_sha256, prompt_version, model_digest);
CREATE INDEX IF NOT EXISTS idx_llm_case ON llm_calls(case_id);
"""

COLUMNS = ["call_id", "case_id", "created_at", "provider", "model", "model_digest", "prompt_version",
           "prompt_sha256", "input_sha256", "options_json", "prompt_text", "response_raw", "parsed_json",
           "verdict", "verdict_reason", "suggested_classification", "latency_ms", "cache_hit", "error",
           "replay_of"]


def ensure_schema(conn: sqlite3.Connection) -> None:
    conn.executescript(SCHEMA_SQL)


def record(conn: sqlite3.Connection, **fields: Any) -> str:
    ensure_schema(conn)
    row = {c: None for c in COLUMNS}
    row.update(fields)
    row["call_id"] = row["call_id"] or f"LLM-{uuid.uuid4().hex[:12].upper()}"
    row["created_at"] = datetime.now(timezone.utc).isoformat()
    row["cache_hit"] = int(row["cache_hit"] or 0)
    for k in ("options_json", "parsed_json"):
        if row[k] is not None and not isinstance(row[k], str):
            row[k] = json.dumps(row[k], sort_keys=True)
    conn.execute(f"INSERT INTO llm_calls ({','.join(COLUMNS)}) VALUES ({','.join('?' * len(COLUMNS))})",
                 [row[c] for c in COLUMNS])
    conn.commit()
    append_audit_log(
        conn, row["case_id"] or "UNASSIGNED", "AI_REVIEWER", "AI_CALL",
        {k: row[k] for k in ("call_id", "provider", "model", "model_digest", "prompt_version", "prompt_sha256",
                             "input_sha256", "verdict", "suggested_classification", "cache_hit", "error",
                             "replay_of", "latency_ms")},
        {"verdict_reason": row["verdict_reason"]},
    )
    return row["call_id"]


def _as_dict(r: Optional[sqlite3.Row]) -> Optional[dict]:
    return {c: r[c] for c in COLUMNS} if r else None


def cached(conn: sqlite3.Connection, input_sha256: str, prompt_version: str, model_digest: str) -> Optional[dict]:
    """Latest successful, non-cached answer for exactly this input + prompt version + model build."""
    ensure_schema(conn)
    return _as_dict(conn.execute(
        "SELECT * FROM llm_calls WHERE input_sha256=? AND prompt_version=? AND model_digest=? "
        "AND error IS NULL AND parsed_json IS NOT NULL AND cache_hit=0 ORDER BY created_at DESC LIMIT 1",
        (input_sha256, prompt_version, model_digest)).fetchone())


def get_call(conn: sqlite3.Connection, call_id: str) -> Optional[dict]:
    ensure_schema(conn)
    return _as_dict(conn.execute("SELECT * FROM llm_calls WHERE call_id=?", (call_id,)).fetchone())


def list_calls(conn: sqlite3.Connection, case_id: Optional[str] = None, limit: int = 50,
               offset: int = 0) -> list[dict]:
    ensure_schema(conn)
    q, args = "SELECT * FROM llm_calls", []
    if case_id:
        q, args = q + " WHERE case_id=?", [case_id]
    rows = conn.execute(q + " ORDER BY created_at DESC LIMIT ? OFFSET ?",
                        args + [max(1, min(limit, 500)), max(0, offset)]).fetchall()
    out = [_as_dict(r) for r in rows]
    for o in out:
        o.pop("prompt_text", None)  # large; fetch a single call to see the full prompt
    return out
