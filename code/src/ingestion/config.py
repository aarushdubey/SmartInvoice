"""Ingestion limits. Every value can be overridden by an environment variable of the same name."""
from __future__ import annotations

from dataclasses import dataclass, fields
import os


def _env(name: str, default: int | float) -> int | float:
    raw = os.environ.get(name)
    if raw is None:
        return default
    try:
        return type(default)(raw)
    except ValueError:
        return default


@dataclass(frozen=True)
class Limits:
    SI_MAX_FILE_BYTES: int = 25 * 1024 * 1024        # one document
    SI_MAX_PAGES: int = 20                             # pages per document
    SI_MAX_PIXELS: int = 60_000_000                    # hard ceiling for one image (decompression bombs)
    SI_OCR_MAX_SIDE: int = 3200                        # images are scaled to this longest side before OCR
    SI_OCR_DPI: int = 300                              # rasterisation DPI for scanned PDF pages
    SI_MAX_ARCHIVE_BYTES: int = 512 * 1024 * 1024      # uncompressed total of one ZIP
    SI_MAX_ARCHIVE_FILES: int = 2000
    SI_MAX_COMPRESSION_RATIO: int = 200                # per member, guards ZIP bombs
    SI_MIN_TEXT_CHARS: int = 40                        # below this a PDF page is treated as scanned
    SI_OCR_ACCEPT_CONF: float = 0.80                   # stop trying preprocessing variants above this
    SI_MIN_PAGE_CONF: float = 0.60                     # below this a page is flagged as poor quality

    @classmethod
    def from_env(cls) -> "Limits":
        return cls(**{f.name: _env(f.name, f.default) for f in fields(cls)})


LIMITS = Limits.from_env()
