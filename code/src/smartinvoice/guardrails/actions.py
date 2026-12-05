"""Local NeMo actions. Neither rail uses a moderation model."""
import json

from nemoguardrails.actions import action
from smartinvoice.agent import NEXT_STEPS, SCOPE_RESULTS

COUNT_FIELDS = {"requested", "reported", "billed"}
FLAGS = {"notes_present", "conflicting_counts", "no_work", "approximate_or_unverified"}
ASSETS = {"box_maintenance", "lock_replacement", "lock_inspection"}


def payload(text):
    if isinstance(text, str) and len(text) <= 2048:
        try:
            data = json.loads(text)
            if isinstance(data, dict):
                return data
        except (ValueError, RecursionError):
            pass
    return {}


@action(name="validate_review_input")
async def validate_review_input(context=None):
    data = payload((context or {}).get("user_message"))
    if set(data) != COUNT_FIELDS | FLAGS | {"review_candidates"}:
        return False
    for key in COUNT_FIELDS:
        counts = data[key]
        if not isinstance(counts, dict) or not set(counts) <= ASSETS:
            return False
        if any(type(n) is not int or not 0 <= n <= 10000 for n in counts.values()):
            return False
    candidates = data["review_candidates"]
    return (all(type(data[key]) is bool for key in FLAGS) and
            isinstance(candidates, list) and bool(candidates) and
            all(isinstance(code, str) and code in NEXT_STEPS for code in candidates))


@action(name="validate_review_output")
async def validate_review_output(context=None):
    data = payload((context or {}).get("bot_message"))
    return (set(data) == {"scope", "focus"} and isinstance(data["scope"], str)
            and data["scope"] in SCOPE_RESULTS and isinstance(data["focus"], str)
            and data["focus"] in NEXT_STEPS)
