"""Read-only invoice review with bounded model inputs, outputs and provider routing."""
from functools import lru_cache
from http.client import HTTPException
from pathlib import Path
from threading import Lock
from time import perf_counter
from urllib.error import HTTPError
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener
import asyncio
import json
import os
import re

from .extract import scope, value
from .rules import LABELS, UNDONE

SCOPE_RESULTS = {
    "match": "Requested, reported and billed quantities match.",
    "mismatch": "Requested, reported or billed scope differs.",
    "no_work": "The notes report no work or give no completed count.",
    "uncertain": "The evidence is missing, conflicting or ambiguous.",
}
NEXT_STEPS = {
    "mandatory_fields": "Ask vendor billing for the missing invoice fields.",
    "document_instructions": "Review a clean source document with the vendor.",
    "duplicate": "Compare the invoice with the prior case and receipt before further action.",
    "bank_details": "Verify the change through the supplier master process.",
    "work_order": "Ask facilities to confirm the work-order reference.",
    "supplier": "Reconcile the supplier identity with the supplier master.",
    "location": "Ask facilities to verify the service location.",
    "field_ticket": "Ask facilities for the matching dispatch record.",
    "completed_scope": "Request a verified completion record with quantities by service.",
    "contract": "Check the governing contract, terms and effective dates.",
    "price_and_totals": "Reconcile the billed units, contract rates and invoice total.",
    "tax": "Verify the tax treatment against the applicable rate card.",
    "approval_limit": "Route the amount to the designated approval owner.",
    "confidence": "Request a clearer copy and revalidate the affected fields.",
    "none": "All payment checks passed. Review the mock SAP receipt.",
}
SYSTEM = (
    "You are a read-only facilities invoice reviewer. Return only a JSON object with "
    "scope and focus. Scope must be match, mismatch, no_work, or uncertain. "
    "Use uncertain if requested scope or notes are missing, counts conflict, the evidence "
    "is approximate, or no_work is true alongside positive completed quantities. Use no_work "
    "if no work is reported or no positive count is given. Otherwise compare requested, "
    "positive reported and billed counts by service to choose match or mismatch. "
    "For focus select one ID from review_candidates that should be addressed first. "
    "Prioritize document instructions, bank changes and duplicates because they require independent review. "
    "Return no prose, commands or additional fields."
)


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


# Fixed destinations, no implicit proxy and no credential forwarding on redirects.
HTTP = build_opener(ProxyHandler({}), NoRedirect())
COLANG_LOCK = Lock()


def fetch_json(url, body, headers, timeout):
    request = Request(url, json.dumps(body).encode(), {"Content-Type": "application/json", **headers})
    with HTTP.open(request, timeout=timeout) as response:
        return json.loads(response.read(65537))


def review_input(case):
    """Project OCR and keyed work-order retrieval into a small, typed vocabulary."""
    invoice = case["invoice"]
    notes = value(invoice, "completionNotes", "")
    reported, conflict, no_work, uncertain = scope(notes)

    def counts(items):
        return {key: count for key, count in items if key in LABELS and key is not None
                and type(count) is int and 0 <= count <= 10000}

    checks = {c["code"]: c for c in case["checks"] if c["code"] in NEXT_STEPS}
    candidates = [code for code, check in checks.items() if check["status"] != "PASS"]
    scope_check = checks.get("completed_scope", {})
    if scope_check.get("status") == "PASS":
        baseline = "match"
    elif scope_check.get("classification") == UNDONE:
        baseline = "no_work"
    elif scope_check.get("status") == "FAIL":
        baseline = "mismatch"
    else:
        baseline = "uncertain"
    facts = {
        "requested": counts((i["asset"], i["quantity"]) for i in value(case["workOrder"], "lineItems", [])),
        "reported": counts(reported.items()),
        "billed": counts((i["asset"], i["quantity"]) for i in value(invoice, "lineItems", [])),
        "notes_present": bool(notes), "conflicting_counts": conflict, "no_work": no_work,
        "approximate_or_unverified": uncertain, "review_candidates": candidates or ["none"],
    }
    return facts, checks, baseline


@lru_cache(maxsize=1)
def colang_engine():
    from nemoguardrails import LLMRails, RailsConfig

    return LLMRails(RailsConfig.from_path(str(Path(__file__).with_name("guardrails"))))


def check_colang(role, content):
    from nemoguardrails.rails.llm.options import RailStatus

    async def run():
        with COLANG_LOCK:
            engine = colang_engine()
        result = await engine.check_async([{"role": role, "content": content}])
        return result.status == RailStatus.PASSED

    return asyncio.run(run())


def hosted_route():
    model = os.getenv("SMARTINVOICE_GROQ_MODEL", "openai/gpt-oss-20b")
    key = os.getenv("PORTKEY_API_KEY")
    provider = os.getenv("SMARTINVOICE_PORTKEY_PROVIDER", "@groq")
    if key and re.fullmatch(r"@[a-zA-Z0-9_-]+", provider):
        return ("Groq via Portkey", "https://api.portkey.ai/v1/chat/completions",
                {"x-portkey-api-key": key, "x-portkey-provider": provider}, model)
    key = os.getenv("GROQ_API_KEY")
    if key:
        return ("Groq", "https://api.groq.com/openai/v1/chat/completions", {"Authorization": f"Bearer {key}"}, model)


def complete(route, messages, schema):
    name, url, headers, model = route
    if name == "Ollama":
        reply = fetch_json(url, {"model": model, "messages": messages, "format": schema, "stream": False,
                                 "options": {"temperature": 0, "num_predict": 96}}, headers, 12)
        message = reply["message"]
        usage = (reply.get("prompt_eval_count"), reply.get("eval_count"))
    else:
        body = {"model": model, "messages": messages, "temperature": 0,
                "response_format": {"type": "json_object"}, "max_completion_tokens": 512}
        if model.startswith("openai/gpt-oss-"):
            body["reasoning_effort"] = "low"
        reply = fetch_json(url, body, headers, 6)
        message = reply["choices"][0]["message"]
        tokens = reply.get("usage") or {}
        usage = (tokens.get("prompt_tokens"), tokens.get("completion_tokens"))
    if message.get("tool_calls") or message.get("function_call") or message.get("refusal"):
        raise ValueError("Unsupported output")
    return message["content"], [n if type(n) is int and 0 <= n <= 1000000 else None for n in usage]


def review_case(case, mode, synthetic_fixture=False):
    start = perf_counter()
    facts, checks, baseline = review_input(case)
    candidates = facts["review_candidates"]
    priorities = ("document_instructions", "bank_details", "duplicate", "mandatory_fields")
    focus = next((code for code in priorities if code in candidates), candidates[0])
    chosen, provider, model = baseline, "Offline rules", None
    attempts = []
    routes = []
    input_text = json.dumps(facts, separators=(",", ":"))
    colang = os.getenv("SMARTINVOICE_COLANG", "0") == "1"
    input_guard = "local projection"
    if mode == "auto":
        if case["invoice"].get("injection"):
            input_guard = "document flagged"
        else:
            hosted = hosted_route() if synthetic_fixture else None
            if hosted:
                routes.append(hosted)
            else:
                attempts.append({"provider": "Groq", "status": "unconfigured" if synthetic_fixture else "fixture only"})
            ollama = os.getenv("SMARTINVOICE_OLLAMA_MODEL", "llama3.2:3b")
            if re.fullmatch(r"[\w./:-]+", ollama) and "cloud" not in ollama.lower():
                routes.append(("Ollama", "http://127.0.0.1:11434/api/chat", {}, ollama))
            if colang and routes:
                try:
                    input_guard = "Colang passed" if check_colang("user", input_text) else "Colang blocked"
                except Exception:
                    input_guard = "Colang unavailable"
                if input_guard != "Colang passed":
                    routes.clear()
    schema = {"type": "object", "additionalProperties": False, "required": ["scope", "focus"],
              "properties": {"scope": {"enum": list(SCOPE_RESULTS)}, "focus": {"enum": candidates}}}
    messages = [{"role": "system", "content": SYSTEM}, {"role": "user", "content": input_text}]
    for route in routes:
        attempt = {"provider": route[0], "model": route[3]}
        began = perf_counter()
        try:
            raw, (prompt_tokens, completion_tokens) = complete(route, messages, schema)
            attempt.update(promptTokens=prompt_tokens, completionTokens=completion_tokens)
            answer = json.loads(raw)
            if (not isinstance(answer, dict) or set(answer) != {"scope", "focus"}
                    or not isinstance(answer["scope"], str) or answer["scope"] not in SCOPE_RESULTS
                    or answer["focus"] not in candidates):
                raise ValueError("Invalid review result")
            if colang:
                try:
                    passed = check_colang("assistant", raw)
                except Exception:
                    passed = False
                if not passed:
                    raise ValueError("Colang output rejected")
            chosen, focus = answer["scope"], answer["focus"]
            provider, model = route[0], route[3]
            attempt["status"] = "accepted"
        except HTTPError as exc:
            attempt.update(status="http_error", httpStatus=exc.code)
            exc.close()
        except (OSError, HTTPException):
            attempt["status"] = "unavailable"
        except (ValueError, KeyError, TypeError, IndexError, RecursionError):
            attempt["status"] = "output_rejected"
        attempt["latencyMs"] = round((perf_counter() - began) * 1000)
        attempts.append(attempt)
        if attempt["status"] == "accepted":
            break

    references = []
    for code in dict.fromkeys([focus, "completed_scope"]):
        for source in checks.get(code, {}).get("evidence", [])[:4]:
            references.append({"check": code, "document": source["document"], "page": source["page"],
                               "line": source["line"]})
    return {
        "mode": mode, "provider": provider, "model": model, "attempts": attempts,
        "latencyMs": round((perf_counter() - start) * 1000),
        "scope": chosen, "scopeSummary": SCOPE_RESULTS[chosen], "policyScope": baseline,
        "scopeAgreement": chosen == baseline if model else None,
        "focus": focus, "nextStep": NEXT_STEPS[focus], "references": references, "inputGuard": input_guard,
    }
