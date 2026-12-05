"""Opt-in handwriting OCR for synthetic uploads via Azure Document Intelligence."""
from contextlib import closing
from http.client import HTTPException, HTTPSConnection
import json
import os
from time import monotonic, sleep
from urllib.parse import urlsplit

from .documents import Document, visual_lines

MODEL = "/documentintelligence/documentModels/prebuilt-read"
VERSION = "api-version=2024-11-30"


class HandwritingError(Exception):
    pass


def handwriting_configured():
    return bool(os.getenv("SMARTINVOICE_AZURE_OCR_ENDPOINT") and os.getenv("SMARTINVOICE_AZURE_OCR_KEY"))


def read_handwriting(data, digest, page_count):
    try:
        endpoint = urlsplit(os.getenv("SMARTINVOICE_AZURE_OCR_ENDPOINT", ""))
        key = os.getenv("SMARTINVOICE_AZURE_OCR_KEY")
        if (endpoint.scheme != "https" or not endpoint.hostname or endpoint.username or endpoint.password
                or endpoint.path not in ("", "/") or endpoint.query or endpoint.fragment or not key):
            raise HandwritingError("Configure an HTTPS Azure Document Intelligence endpoint and key.")
        with closing(HTTPSConnection(endpoint.hostname, endpoint.port, timeout=10)) as connection:
            result = analyze(connection, key, data)
        pages = result["pages"]
        if [page["pageNumber"] for page in pages] != list(range(1, page_count + 1)):
            raise HandwritingError("Handwriting OCR returned only part of the document. Check the Azure page limit.")
        lines = []
        for page in pages:
            # Use a common display scale for PDF coordinates and image pixels.
            scale = 2000 / max(page["width"], page["height"])
            words = []
            for word in page["words"]:
                polygon = word["polygon"]
                xs, ys = polygon[::2], polygon[1::2]
                box = tuple(n * scale for n in (min(xs), min(ys), max(xs), max(ys)))
                words.append((box, word["content"], 100 * word["confidence"]))
            lines.extend(visual_lines(words, page["pageNumber"], page["width"] * scale, page["height"] * scale))
    except (HTTPException, OSError, KeyError, TypeError, ValueError, ZeroDivisionError) as exc:
        raise HandwritingError("Handwriting OCR is unavailable. Check the Azure endpoint and retry this file.") from exc
    return Document(digest, lines, ["Azure Document Intelligence Read"], None if lines else "No readable text was found.")


def analyze(connection, key, data):
    headers = {"Ocp-Apim-Subscription-Key": key}
    connection.request("POST", f"{MODEL}:analyze?{VERSION}", body=data,
                       headers={**headers, "Content-Type": "application/octet-stream"})
    with connection.getresponse() as response:
        operation = urlsplit(response.getheader("Operation-Location", ""))
        prefix = f"{MODEL}/analyzeResults/"
        if response.status != 202 or not operation.path.startswith(prefix):
            raise HandwritingError("Azure rejected the OCR request. Check the document, credentials and service quota.")
        response.read()

    # Use the configured host for every poll and keep the key out of redirects.
    deadline = monotonic() + 45
    while monotonic() < deadline:
        sleep(2)
        connection.request("GET", f"{operation.path}?{VERSION}", headers=headers)
        with connection.getresponse() as response:
            if response.status != 200:
                raise HandwritingError("Azure could not return OCR results. Retry this file.")
            result = json.load(response)
        if result["status"] == "succeeded":
            return result["analyzeResult"]
        if result["status"] not in ("notStarted", "running"):
            raise HandwritingError("Azure could not read this document. Check the file and retry.")
    raise HandwritingError("Handwriting OCR timed out. Retry this file.")
