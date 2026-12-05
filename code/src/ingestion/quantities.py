"""Read counts of completed work from free text, in every form a vendor writes them.

The reader is exact or it says it is not. Negations, implicit counts ("both locks"), numbers it cannot
attribute and approximate wording each produce a flag. Callers must treat any flag as "not verified".
"""
from __future__ import annotations

import re

from .catalog import Catalog, get_catalog

ONES = {"zero": 0, "one": 1, "two": 2, "three": 3, "four": 4, "five": 5, "six": 6, "seven": 7, "eight": 8,
        "nine": 9, "ten": 10, "eleven": 11, "twelve": 12, "thirteen": 13, "fourteen": 14, "fifteen": 15,
        "sixteen": 16, "seventeen": 17, "eighteen": 18, "nineteen": 19}
TENS = {"twenty": 20, "thirty": 30, "forty": 40, "fifty": 50, "sixty": 60, "seventy": 70, "eighty": 80, "ninety": 90}
_ONE = "|".join(sorted(ONES, key=len, reverse=True))
_TEN = "|".join(TENS)
NUMBER_WORD = rf"(?:(?:{_TEN})(?:[\s-]+(?:{_ONE}))?|{_ONE})"
NO_WORK = re.compile(
    r"\b(?:no (?:work|maintenance|service|repairs?) (?:was |were )?(?:done|performed|completed|carried out)"
    r"|(?:work|service|maintenance|visit) (?:was |were |could )?(?:not|n't) (?:be )?(?:done|performed|completed|carried out)"
    r"|(?:unable|could not|couldn't|did not|failed) to (?:perform|complete|access|service|maintain|replace)"
    r"|(?:all )?work (?:deferred|cancelled|canceled|postponed)|visit (?:cancelled|canceled|postponed)"
    r"|(?:vault|site|branch|room) (?:was )?(?:inaccessible|closed|locked out)|no access|nothing (?:was )?done)\b", re.I)
UNCERTAIN = re.compile(
    r"\b(?:unclear|uncertain|ambiguous|pending (?:confirmation|verification)|unable to (?:confirm|verify)"
    r"|approximately|approx|roughly|around \d+|several|various|some|about \d+|as needed|not sure|might have"
    r"|unknown (?:number|count)|may (?:instead have|belong|have)|(?:another|wrong) branch|a (?:few|couple)"
    r"|estimated|unverified|to be confirmed|tbc|tbd|possibly|probably|presumably|to be verified"
    r"|scheduled to|will (?:complete|replace|maintain|service)|pending (?:service|replacement|maintenance))\b", re.I)
NEGATION = re.compile(r"\b(?:not|never|without|unable|failed|couldn't|could not|didn't|did not|wasn't|weren't)\b|n't\b", re.I)
DONE = r"\b(?:completed|done|performed|finished|carried out)\b"


def number_word(text: str) -> int:
    return sum(TENS.get(p, ONES.get(p, 0)) for p in re.split(r"[\s-]+", text.lower()))


def digitize(text: str) -> str:
    """Rewrite number words ("twenty-one", "a dozen", "two (2)") as digits so one grammar covers both."""
    text = text.lower().replace("–", "-").replace("—", "-")
    text = re.sub(r"\bdual\w{0,3}[-~_\s]{1,3}\w{0,2}custody\b", "dual-custody", text)  # OCR: "duali-~custody"
    text = re.sub(r"(?<=\d),(?=\d{3}\b)", "", text)
    text = re.sub(r"\bhalf\s+a\s+dozen\b", "6", text)
    text = re.sub(rf"\b({NUMBER_WORD})\s+dozen\b", lambda m: str(number_word(m[1]) * 12), text)
    text = re.sub(r"\b(?:a|one)\s+dozen\b|\bdozen\b", "12", text)
    text = re.sub(rf"\b({NUMBER_WORD})\s+hundred(?:\s+(?:and\s+)?({NUMBER_WORD}))?\b",
                  lambda m: str(number_word(m[1]) * 100 + (number_word(m[2]) if m[2] else 0)), text)
    text = re.sub(rf"\b{NUMBER_WORD}\b", lambda m: str(number_word(m[0])), text)
    return re.sub(r"\b(\d+)\s*\(\s*\1\s*\)", r"\1", text)


def _count(word: str) -> int:
    word = word.strip().lower()
    return int(word) if word.isdigit() else 0


def _before(text: str, start: int) -> str:
    return re.split(r"[.;:,\n]|\b(?:and|but|while|however|then)\b", text[max(0, start - 70):start])[-1]


def _after(text: str, end: int) -> str:
    return re.split(r"[.;,\n]|\b(?:and|but|while|however)\b", text[end:end + 45])[0]


def read_quantities(notes: str, catalog: Catalog | None = None) -> dict:
    """Interpret free text as counts by catalog service.

    Returns {"quantities": {key: n}, "conflict": bool, "no_work": bool, "flags": [str], "mentions": [...]}.
    """
    catalog = catalog or get_catalog()
    text = digitize(notes or "")
    scrub = re.sub(r"\b[a-z]{1,4}-\d[\w-]*\b|\b\d{4}-\d{2}-\d{2}\b|\+?\d[\d\s().-]{8,}\d", " ", text)
    keys = list(catalog.services)
    nouns = "|".join(f"(?P<k{i}>{catalog.services[k]['nouns']})" for i, k in enumerate(keys))
    mention = re.compile(rf"\b(?:{nouns})\b")
    count_before = re.compile(
        r"(?P<count>\d+|no|none)\s+(?:(?:of|out\s+of)\s+(?:the\s+)?(?P<total>\d+)\s+(?:specified\s+|listed\s+|assigned\s+)?"
        r"|additional\s+|specified\s+|total\s+|more\s+|extra\s+|dual[\s-]+custody\s+)?$")
    count_after = re.compile(r"^(?:\s+[a-z]+){0,3}\s*[:=]\s*(?P<count>\d+)\b")
    result: dict[str, int] = {}
    mentions, flags, consumed = [], [], set()
    conflict = False

    def flag(reason: str):
        if reason not in flags:
            flags.append(reason)

    for match in mention.finditer(scrub):
        key = keys[next(i for i in range(len(keys)) if match.group(f"k{i}") is not None)]
        service = catalog.services[key]
        counted = count_before.search(scrub[:match.start()])
        labelled = None if counted else count_after.match(scrub[match.end():])
        context = f"{_before(scrub, match.start())} {_after(scrub, match.end())}"
        record = {"text": match.group(0).strip(), "service": key, "start": match.start()}
        hit = counted or labelled
        if not hit:
            record.update(count=None, negated=bool(NEGATION.search(context)),
                          action=bool(re.search(rf"\b(?:{service['verbs']})\b", context)))
            mentions.append(record)
            continue
        count = _count(hit["count"])
        offset = 0 if counted else match.end()
        consumed.update(range(hit.start("count") + offset, hit.end("count") + offset))
        if counted and counted["total"]:
            consumed.update(range(counted.start("total"), counted.end("total")))
        kind = key
        lesser = service.get("lesser")
        main_hit = re.search(rf"\b(?:{service['verbs']})\b", context)
        lesser_hit = lesser and re.search(rf"\b(?:{lesser['verbs']})\b", context)
        if lesser_hit and not main_hit:
            kind = lesser["key"]
        verified = bool(main_hit or lesser_hit or re.search(DONE, context))
        negated = bool(NEGATION.search(context)) and count > 0
        record.update(count=count, kind=kind, negated=negated, verified=verified,
                      partialOf=int(counted["total"]) if counted and counted["total"] else None)
        mentions.append(record)
        if negated:
            flag(f"{count} {catalog.labels[kind]} is described with a negated action")
            continue
        if count > 0 and not verified:
            flag(f"{count} {catalog.labels[kind]} appears without a completion verb")
        if kind in result and result[kind] != count:
            conflict = True
        result[kind] = count

    positive = any(n > 0 for n in result.values())
    for record in mentions:
        if record["count"] is None and positive and not record["negated"] and record["action"]:
            flag(f"'{record['text']}' is mentioned as done without a count")
    for number in re.finditer(r"\b\d+\b", scrub):
        if number.start() not in consumed and any(abs(number.start() - m["start"]) <= 22 for m in mentions):
            flag(f"number {number.group(0)} near a service word could not be attributed")
    implicit = re.search(rf"\b(?:both|all|every|each)\b(?:\s+(?:of\s+)?(?:the\s+)?\w+){{0,2}}\s+(?:{nouns})\b", scrub)
    if implicit:
        flag("an implicit quantity (" + implicit.group(0).strip() + ") needs a verified count")
    vague = UNCERTAIN.search(text)
    if vague:
        flag("approximate or ambiguous wording: '" + vague.group(0) + "'")
    return {"quantities": result, "conflict": conflict, "no_work": bool(NO_WORK.search(text)), "flags": flags,
            "mentions": [{k: v for k, v in m.items() if k != "start"} for m in mentions]}
