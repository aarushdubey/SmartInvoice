"""Image normalisation for OCR: mode repair, orientation, deskew and contrast variants."""
from __future__ import annotations

from typing import Iterator

import numpy as np
from PIL import Image, ImageFilter, ImageOps

from .config import LIMITS


def to_gray(image: Image.Image) -> Image.Image:
    """Any PIL mode (palette, alpha, CMYK, 16-bit, 1-bit) to 8-bit grayscale on a white background."""
    image = ImageOps.exif_transpose(image)
    if image.mode in ("RGBA", "LA") or (image.mode == "P" and "transparency" in image.info):
        rgba = image.convert("RGBA")
        base = Image.new("RGBA", rgba.size, (255, 255, 255, 255))
        image = Image.alpha_composite(base, rgba)
    if image.mode in ("I;16", "I;16B", "I;16L", "I"):
        arr = np.asarray(image, dtype=np.float64)
        span = max(arr.max() - arr.min(), 1)
        image = Image.fromarray(((arr - arr.min()) / span * 255).astype(np.uint8))
    elif image.mode == "F":
        arr = np.asarray(image, dtype=np.float64)
        span = max(arr.max() - arr.min(), 1e-9)
        image = Image.fromarray(((arr - arr.min()) / span * 255).astype(np.uint8))
    return ImageOps.grayscale(image.convert("RGB") if image.mode not in ("L", "1") else image)


def fit(image: Image.Image) -> Image.Image:
    """Scale so text height is OCR-friendly: small scans up, huge scans down."""
    longest = max(image.size)
    if image.width < 1400 and longest < 2000:
        scale = 1600 / image.width
        return image.resize((1600, max(1, round(image.height * scale))), Image.Resampling.LANCZOS)
    if longest > LIMITS.SI_OCR_MAX_SIDE:
        scale = LIMITS.SI_OCR_MAX_SIDE / longest
        return image.resize((max(1, round(image.width * scale)), max(1, round(image.height * scale))),
                            Image.Resampling.LANCZOS)
    return image


def skew_angle(gray: Image.Image) -> float:
    """Estimate page skew in degrees by maximising the contrast of horizontal text rows."""
    preview = gray.resize((480, max(1, round(gray.height * 480 / gray.width))))
    width, height = preview.size
    if height < 40:
        return 0.0

    def score(angle: float) -> float:
        rotated = preview.rotate(angle, resample=Image.Resampling.BILINEAR, fillcolor=255)
        crop = rotated.crop((width // 8, height // 8, width * 7 // 8, height * 7 // 8))
        profile = np.asarray(crop, dtype=np.float64).mean(axis=1)
        return float(np.sum(np.diff(profile) ** 2))

    coarse = max(range(-8, 9), key=score)
    return max((coarse + step / 4 for step in range(-3, 4)), key=score)


def otsu(gray: Image.Image) -> Image.Image:
    arr = np.asarray(gray)
    hist = np.bincount(arr.ravel(), minlength=256).astype(np.float64)
    total = arr.size
    sum_all = float(np.dot(np.arange(256), hist))
    weight_b = sum_b = 0.0
    best, threshold = -1.0, 127
    for t in range(256):
        weight_b += hist[t]
        if weight_b == 0 or weight_b == total:
            continue
        sum_b += t * hist[t]
        mean_b, mean_f = sum_b / weight_b, (sum_all - sum_b) / (total - weight_b)
        between = weight_b * (total - weight_b) * (mean_b - mean_f) ** 2
        if between > best:
            best, threshold = between, t
    return Image.fromarray(((arr > threshold) * 255).astype(np.uint8))


def variants(image: Image.Image) -> Iterator[tuple[str, Image.Image]]:
    """Yield progressively heavier preprocessing. Callers stop at the first good-enough result."""
    gray = fit(to_gray(image))
    contrast = ImageOps.autocontrast(gray, cutoff=1)
    angle = skew_angle(contrast)
    if abs(angle) >= 0.25:
        contrast = contrast.rotate(angle, resample=Image.Resampling.BICUBIC, fillcolor=255)
    yield "contrast", contrast
    yield "binary", otsu(contrast.filter(ImageFilter.MedianFilter(3)))
    yield "sharpen", ImageOps.autocontrast(contrast.filter(ImageFilter.UnsharpMask(radius=2, percent=180, threshold=2)))
