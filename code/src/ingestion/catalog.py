"""Service catalog: the services the business buys, with the words that name and complete them.

Defaults ship in services.json. Point SMARTINVOICE_SERVICES at another JSON file of the same shape to
extend ingestion to new service types without code changes.
"""
from __future__ import annotations

from functools import lru_cache
from pathlib import Path
import json
import os
import re


class Catalog:
    def __init__(self, data: dict):
        self.services = data
        self.nouns = {k: re.compile(v["nouns"], re.I) for k, v in data.items()}
        self.labels = {}
        for key, svc in data.items():
            re.compile(svc["verbs"])
            self.labels[key] = svc["label"]
            if "lesser" in svc:
                re.compile(svc["lesser"]["verbs"])
                self.labels[svc["lesser"]["key"]] = svc["lesser"]["label"]

    def classify(self, text: str) -> str:
        """Catalog key for a service description, or a slug of the description when unknown."""
        for key, pattern in self.nouns.items():
            if re.search(rf"\b{pattern.pattern}\b", text or "", re.I):
                return key
        return slug(text)

    def known(self, key: str) -> bool:
        return key in self.labels


def slug(text: str) -> str:
    return re.sub(r"[^A-Z0-9]+", "_", (text or "").upper()).strip("_") or "UNKNOWN_SERVICE"


@lru_cache(maxsize=2)
def _load(path: str) -> Catalog:
    return Catalog(json.loads(Path(path).read_text(encoding="utf-8")))


def get_catalog() -> Catalog:
    return _load(os.environ.get("SMARTINVOICE_SERVICES") or str(Path(__file__).with_name("services.json")))
