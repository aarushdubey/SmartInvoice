import os
from pathlib import Path

import pytest



def pytest_collection_modifyitems(config, items):
    from src.ingestion.ocr import get_backend
    if get_backend() is None:
        skip = pytest.mark.skip(reason="no OCR backend (install tesseract-ocr)")
        for item in items:
            if "needs_ocr" in item.keywords:
                item.add_marker(skip)


def pytest_configure(config):
    config.addinivalue_line("markers", "needs_ocr: requires a working OCR backend")
