"""Populate the supplied Excel template and produce reviewable export files."""
from collections import Counter
from io import BytesIO
import json
from pathlib import Path
from xml.etree import ElementTree as ET
from zipfile import ZIP_DEFLATED, ZipFile

from .extract import value
from .service import SOURCE, as_json

S = "{http://schemas.openxmlformats.org/spreadsheetml/2006/main}"
XML = "{http://www.w3.org/XML/1998/namespace}"
SHEET = "xl/worksheets/sheet1.xml"
MC = "{http://schemas.openxmlformats.org/markup-compatibility/2006}"
REVISION = "{http://schemas.microsoft.com/office/spreadsheetml/2014/revision}"
DECISION_STYLE = {"Authorised": "4", "Work not done": "5", "Dispute": "6", "Need Review": "7"}


def outcome_workbook(cases):
    output = BytesIO()
    with ZipFile(SOURCE / "outcome.xlsx") as template, ZipFile(output, "w") as result:
        root = ET.fromstring(template.read(SHEET))
        root.attrib.pop(MC + "Ignorable", None)
        root.attrib.pop(REVISION + "uid", None)
        sheet = root.find(S + "sheetData")
        view = root.find(f"{S}sheetViews/{S}sheetView")
        view.find(S + "pane").set("topLeftCell", "A2")
        view.find(S + "selection").attrib.update({"activeCell": "A2", "sqref": "A2"})
        widths = (16, 40, 48, 19, 74, 75)
        for col, width in zip(root.find(S + "cols"), widths):
            col.set("width", str(width))
        for row_number, case in enumerate(cases, 2):
            row = sheet.find(f"{S}row[@r='{row_number}']")
            if row is None:
                row = ET.SubElement(sheet, S + "row", r=str(row_number))
            row.set("ht", "48")
            row.set("customHeight", "1")
            receipt = case.get("receipt")
            payment = as_json(receipt["payload"]) if receipt else ""
            values = (case["linkedWorkOrder"], value(case["workOrder"], "description", ""),
                      value(case["invoice"], "completionNotes", ""), case["classification"], case["rationale"], payment)
            for column, content in zip("ABCDEF", values):
                address = f"{column}{row_number}"
                cell = row.find(f"{S}c[@r='{address}']")
                if cell is None:
                    cell = ET.SubElement(row, S + "c", r=address, s="3" if row_number % 2 == 0 else "2")
                if column == "D":
                    cell.set("s", DECISION_STYLE[case["classification"]])
                for child in list(cell):
                    cell.remove(child)
                cell.set("t", "inlineStr")
                ET.SubElement(ET.SubElement(cell, S + "is"), S + "t", {XML + "space": "preserve"}).text = content or ""
        root.find(S + "dimension").set("ref", f"A1:F{max(1, len(cases) + 1)}")
        ET.register_namespace("", S[1:-1])
        for member in template.infolist():
            result.writestr(member, ET.tostring(root, encoding="utf-8", xml_declaration=True)
                            if member.filename == SHEET else template.read(member))
    return output.getvalue()


def outcome_archive(cases):
    output = BytesIO()
    with ZipFile(output, "w", ZIP_DEFLATED) as archive:
        archive.writestr("outcome.xlsx", outcome_workbook(cases))
        for case in cases:
            if case["receipt"]:
                payload = case["receipt"]["payload"]
                archive.writestr(f"payments/{payload['paymentRequestId']}.json", as_json(payload))
    return output.getvalue()


def write_batch(cases, directory):
    output = Path(directory)
    output.mkdir(parents=True, exist_ok=True)
    (output / "payments").mkdir(exist_ok=True)
    (output / "outcome.xlsx").write_bytes(outcome_workbook(cases))
    (output / "cases.json").write_text(json.dumps(cases, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    with (output / "audit.jsonl").open("w", encoding="utf-8") as audit:
        for case in cases:
            for event in case["audit"]:
                audit.write(as_json({"caseId": case["id"], **event}) + "\n")
            if case["receipt"]:
                payload = case["receipt"]["payload"]
                (output / "payments" / (payload["paymentRequestId"] + ".json")).write_text(
                    json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
                )
    return dict(Counter(case["classification"] for case in cases))
