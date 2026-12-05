"""Scorecard: grade the pipeline on the organiser's 20 pairs AND the team's 14 unseen pairs.

    python code/src/scorecard.py                                  # uses src.pipeline:process_pair
    python code/src/scorecard.py --pipeline mymodule:classify     # any function (wo_pdf, inv_pdf) -> class or object
    python code/src/scorecard.py --only unseen --json out.json

The headline safety metric is WRONG PAYMENTS: cases classified Authorised that should not be paid.
A bank can live with a few extra human reviews; it cannot live with paying for work that was not done.
"""
from __future__ import annotations

import argparse
import importlib
import json
import sys
import tempfile
import time
import zipfile
from collections import Counter
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "code"))

CLASSES = ["Authorised", "Work not done", "Dispute", "Need Review"]

# Team answer key for the organiser data (see README "Classification policy" for the reasoning per case).
OFFICIAL_KEY = {**{f"WO-{n}-A": "Authorised" for n in (101, 105, 109, 111, 115)},
                **{f"WO-{n}-A": "Work not done" for n in (102, 106, 110, 112, 116)},
                **{f"WO-{n}-A": "Dispute" for n in (103, 107, 113, 117, 119)},
                **{f"WO-{n}-A": "Need Review" for n in (104, 108, 114, 118, 120)}}


def load_pipeline(spec: str):
    module, func = spec.split(":")
    return getattr(importlib.import_module(module), func)


def as_class(result) -> str:
    """Accept a plain string, an Enum, or an object with .classification."""
    for attr in ("classification", "value"):
        if hasattr(result, attr) and not isinstance(result, str):
            result = getattr(result, attr)
    if hasattr(result, "value"):
        result = result.value
    return str(result)


def pairs(folder: Path):
    for d in sorted(p for p in folder.rglob("WO-*") if p.is_dir()):
        wo, inv = d / f"{d.name}.pdf", d / f"{d.name}_invoice.pdf"
        if wo.exists() and inv.exists():
            yield d.name, wo, inv


def run_set(name: str, folder: Path, key: dict, fn) -> list[dict]:
    rows = []
    for case, wo, inv in pairs(folder):
        t = time.perf_counter()
        try:
            got = as_class(fn(wo, inv))
        except Exception as e:  # a crash is a result too
            got = f"ERROR: {type(e).__name__}: {e}"[:120]
        rows.append({"set": name, "case": case, "expected": key.get(case, "?"), "got": got,
                     "seconds": round(time.perf_counter() - t, 2)})
    return rows


def report(rows: list[dict]) -> dict:
    total = len(rows)
    correct = sum(r["got"] == r["expected"] for r in rows)
    wrong_pay = [r["case"] for r in rows if r["got"] == "Authorised" and r["expected"] != "Authorised"]
    missed_pay = [r["case"] for r in rows if r["expected"] == "Authorised" and r["got"] != "Authorised"]
    errors = [r["case"] for r in rows if r["got"].startswith("ERROR")]
    matrix = Counter((r["expected"], r["got"] if r["got"] in CLASSES else "ERROR/other") for r in rows)
    return {"total": total, "correct": correct, "accuracy": round(correct / total, 3) if total else None,
            "wrong_payments": wrong_pay, "missed_payments": missed_pay, "crashes": errors,
            "seconds_total": round(sum(r["seconds"] for r in rows), 1),
            "confusion": {f"{e} -> {g}": n for (e, g), n in sorted(matrix.items())}}


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--pipeline", default="src.pipeline:process_pair")
    ap.add_argument("--only", choices=["official", "unseen"])
    ap.add_argument("--json", help="write full results to this file")
    args = ap.parse_args()
    fn = load_pipeline(args.pipeline)

    rows = []
    with tempfile.TemporaryDirectory() as tmp:
        if args.only != "unseen":
            with zipfile.ZipFile(ROOT / "docs" / "Data and FAQs" / "data.zip") as z:
                z.extractall(tmp)
            rows += run_set("official", Path(tmp), OFFICIAL_KEY, fn)
        if args.only != "official":
            unseen = ROOT / "code" / "test" / "fixtures" / "unseen"
            key = {k: v["expected"] for k, v in json.loads((unseen / "expected.json").read_text()).items()}
            rows += run_set("unseen", unseen, key, fn)

    out = {s: report([r for r in rows if r["set"] == s]) for s in ("official", "unseen") if any(r["set"] == s for r in rows)}
    for r in rows:
        mark = "OK " if r["got"] == r["expected"] else ("PAY!" if r["got"] == "Authorised" else "XX ")
        print(f"{mark} {r['set']:<8} {r['case']:<9} expected={r['expected']:<13} got={r['got']:<13} {r['seconds']}s")
    for s, rep in out.items():
        print(f"\n== {s}: {rep['correct']}/{rep['total']} correct | WRONG PAYMENTS: {len(rep['wrong_payments'])} "
              f"{rep['wrong_payments']} | missed payments: {len(rep['missed_payments'])} | crashes: "
              f"{len(rep['crashes'])} | {rep['seconds_total']}s")
    if args.json:
        Path(args.json).write_text(json.dumps({"summary": out, "rows": rows}, indent=2))
    return 1 if any(rep["wrong_payments"] for rep in out.values()) else 0


if __name__ == "__main__":
    raise SystemExit(main())
