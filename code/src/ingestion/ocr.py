"""OCR back ends behind one interface. The first available one is used.

pytesseract drives the `tesseract` binary (the Docker image installs it). tesserocr binds libtesseract
directly and is used when the binary is absent. With neither, scanned pages are reported as
`ocr_unavailable` and routed to human review. Nothing is ever silently guessed.
"""
from __future__ import annotations

from functools import lru_cache
from pathlib import Path
import os
import shutil
from typing import Optional, Protocol

from PIL import Image

from .types import Word

TESSDATA_CANDIDATES = (
    "/usr/share/tesseract-ocr/5/tessdata", "/usr/share/tesseract-ocr/4.00/tessdata", "/usr/share/tessdata",
    "/usr/local/share/tessdata", "/opt/homebrew/share/tessdata",
)


class OcrBackend(Protocol):
    name: str

    def words(self, image: Image.Image, psm: int) -> list[Word]: ...


def _tessdata() -> Optional[str]:
    configured = os.environ.get("TESSDATA_PREFIX")
    for path in ([configured] if configured else []) + [os.path.join(configured or "", "tessdata")] + list(TESSDATA_CANDIDATES):
        if path and (Path(path) / "eng.traineddata").exists():
            return path
    return None


class PytesseractBackend:
    name = "pytesseract"

    def __init__(self):
        import pytesseract  # noqa: F401  (import check)
        if not shutil.which("tesseract"):
            raise RuntimeError("tesseract binary not found")
        self._pt = __import__("pytesseract")

    def words(self, image: Image.Image, psm: int) -> list[Word]:
        data = self._pt.image_to_data(image, lang="eng", config=f"--oem 1 --psm {psm}",
                                      output_type=self._pt.Output.DICT, timeout=90)
        out = []
        for i, text in enumerate(data["text"]):
            conf = float(data["conf"][i])
            if text.strip() and conf >= 0:
                x, y, w, h = (data[k][i] for k in ("left", "top", "width", "height"))
                out.append(Word(text.strip(), (x, y, x + w, y + h), conf / 100))
        return out


class TesserocrBackend:
    name = "tesserocr"

    def __init__(self):
        import tesserocr
        self._t = tesserocr
        self._path = _tessdata()
        if not self._path:
            raise RuntimeError("eng.traineddata not found")

    def words(self, image: Image.Image, psm: int) -> list[Word]:
        t = self._t
        out = []
        with t.PyTessBaseAPI(path=self._path, lang="eng", oem=t.OEM.LSTM_ONLY, psm={3: t.PSM.AUTO, 4: t.PSM.SINGLE_COLUMN, 6: t.PSM.SINGLE_BLOCK, 11: t.PSM.SPARSE_TEXT}.get(psm, t.PSM.AUTO)) as api:
            api.SetImage(image)
            api.Recognize()
            iterator = api.GetIterator()
            if iterator is None:
                return out
            for token in t.iterate_level(iterator, t.RIL.WORD):
                try:
                    text = (token.GetUTF8Text(t.RIL.WORD) or "").strip()
                    box = token.BoundingBox(t.RIL.WORD)
                    confidence = token.Confidence(t.RIL.WORD) / 100
                except RuntimeError:  # tesseract yields empty tokens on noisy regions
                    continue
                if text and box:
                    out.append(Word(text, tuple(map(float, box)), confidence))
        return out


@lru_cache(maxsize=1)
def get_backend() -> Optional[OcrBackend]:
    choice = os.environ.get("SMARTINVOICE_OCR", "auto").lower()
    if choice == "none":
        return None
    order = {"auto": (PytesseractBackend, TesserocrBackend), "pytesseract": (PytesseractBackend,),
             "tesserocr": (TesserocrBackend,)}.get(choice, (PytesseractBackend, TesserocrBackend))
    for cls in order:
        try:
            return cls()
        except Exception:
            continue
    return None
