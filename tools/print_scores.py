"""Print the extraction confidence scores for an invoice.

Run from the project folder (D:\\SmartInvoice):
    python tools\\print_scores.py "path\\to\\invoice.pdf"     one file
    python tools\\print_scores.py --bundled WO-103-A          one bundled invoice
    python tools\\print_scores.py --all                       lowest score of every bundled invoice
Uses a temporary database, so nothing is added to your app's cases.
"""
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "code" / "src"))
from smartinvoice.service import FIXTURES, Store, fixture_data   # noqa: E402


def process(data):
    return Store(Path(tempfile.mkdtemp()) / "scores.sqlite3").process(data)


def show(case):
    print(f"\nCase decision: {case['classification']}  |  pipeline: {case.get('pipelineStatus', '-')}"
          f"  |  overall evidence confidence: {case['confidence']:.0%}")
    print(f"{'Field':<22}{'Value':<34}{'Score':>7}   Where it was read")
    print("-" * 90)
    for name, field in case["invoice"]["fields"].items():
        if not isinstance(field, dict) or "confidence" not in field:
            continue
        value = str(field.get("value", ""))[:32]
        source = field.get("source") or [{}]
        where = f"page {source[0].get('page', '?')}, line {source[0].get('line', '?')}" if source[0] else ""
        print(f"{name:<22}{value:<34}{field['confidence']:>7.0%}   {where}")


def main(args):
    if args[:1] == ["--all"]:
        print(f"{'Invoice':<10}{'Decision':<15}{'Lowest field score':>20}")
        for wo in FIXTURES:
            case = process(fixture_data(wo, True))
            scores = [f["confidence"] for f in case["invoice"]["fields"].values() if isinstance(f, dict) and "confidence" in f]
            print(f"{wo:<10}{case['classification']:<15}{min(scores):>20.0%}")
    elif args[:1] == ["--bundled"] and len(args) == 2:
        show(process(fixture_data(args[1], True)))
    elif len(args) == 1:
        try:
            show(process(Path(args[0]).read_bytes()))
        except ValueError as error:
            print("Rejected:", error)
    else:
        print(__doc__)


if __name__ == "__main__":
    main(sys.argv[1:])
    