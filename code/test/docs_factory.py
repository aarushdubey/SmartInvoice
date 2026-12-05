"""Synthetic invoices and work orders in every container the ingestion layer must accept."""
from __future__ import annotations

from io import BytesIO
import random

import numpy as np
import pymupdf
from PIL import Image, ImageFilter

PAGE_W, PAGE_H = 612, 792


def usd(cents: int) -> str:
    return f"${cents / 100:,.2f}"


def invoice_lines(number="INV-5001", wo="WO-201-B", site="Uptown Branch - Main Vault", vendor=("V-204", "XYZ Corp"),
                  notes="Completed maintenance on 5 boxes and replaced 2 dual-custody locks.",
                  items=(("SD box maintenance", 5, 5000), ("Dual-custody lock replacement", 2, 12000)),
                  ticket="FT-201-B", date="Nov 12, 2026", terms="Net 30", extra=""):
    total = sum(q * r for _, q, r in items)
    rows = [f"{n}    {q}    {usd(r)}    {usd(q * r)}" for n, q, r in items]
    return [f"XYZ CORP    {number}", date, "SERVICE INVOICE", f"Work order reference: {wo}", "BILL TO    ISSUED BY",
            f"ABC Corp | Facilities    {vendor[1]} | Vendor {vendor[0]}", f"{site}    Service desk: +1 (202) 555-0110",
            f"Terms: {terms}", "", "COMPLETION NOTES", notes, "", "BILLING DETAIL (USD)",
            "Service item    Qty    Unit rate    Amount", *rows, f"Total    {usd(total)}", "", "SERVICE RECORD",
            f"Field ticket: {ticket}. No tax charged in this synthetic example.", "Technician: Jordan Ellis", extra]


def work_order_lines(number="WO-201-B", site="Uptown Branch - Main Vault", vendor=("V-204", "XYZ Corp"),
                     items=(("SD box maintenance", 5, 5000), ("Dual-custody lock replacement", 2, 12000)),
                     ticket="FT-201-B", date="Nov 02, 2026",
                     description="Maintain 5 sd boxes and replace 2 dual-custody locks. Verify operation."):
    total = sum(q * r for _, q, r in items)
    rows = [f"{n}    {q}    {usd(r)}    {usd(q * r)}" for n, q, r in items]
    return [f"ABC CORP    {number}", f"Facilities operations | Corrigo    {date}", "CORRIGO WORK ORDER",
            "REQUESTED BY    ASSIGNED VENDOR", f"ABC Corp | Facilities    {vendor[1]} | Vendor {vendor[0]}",
            f"{site}    Service desk: +1 (202) 555-0110", "", "WORK DESCRIPTION", description, "",
            "AUTHORIZED SERVICE SCOPE (USD)", "Service item    Qty    Unit rate    Amount", *rows,
            f"Authorized estimate    {usd(total)}", "", "SITE INSTRUCTIONS", f"Field ticket: {ticket}. Secure access.",
            "Coordinator: Morgan Reed"]


def pdf(lines, hidden=(), header_band=False, pages=1, size=10) -> bytes:
    """A digital PDF with a real text layer. `hidden` lines are printed in white (invisible)."""
    doc = pymupdf.open()
    for _ in range(pages):
        page = doc.new_page(width=PAGE_W, height=PAGE_H)
        y = 60
        for line in lines:
            if line.startswith("Service item") and header_band:
                page.draw_rect(pymupdf.Rect(40, y - 12, 570, y + 4), color=None, fill=(0.1, 0.2, 0.4))
                page.insert_text((50, y), line, fontname="cour", fontsize=size, color=(1, 1, 1))
            else:
                page.insert_text((50, y), line, fontname="cour", fontsize=size)
            y += size + 5
        for line in hidden:
            page.insert_text((50, y), line, fontname="cour", fontsize=size, color=(1, 1, 1))
            y += size + 5
    return doc.tobytes()


def render(pdf_bytes: bytes, dpi=200) -> Image.Image:
    with pymupdf.open(stream=pdf_bytes, filetype="pdf") as doc:
        pix = doc[0].get_pixmap(dpi=dpi, alpha=False)
        return Image.frombytes("RGB", (pix.width, pix.height), pix.samples)


def scanned_pdf(lines, dpi=200) -> bytes:
    """An image-only PDF: no text layer at all."""
    picture = render(pdf(lines), dpi)
    buffer = BytesIO()
    picture.save(buffer, "PNG")
    doc = pymupdf.open()
    page = doc.new_page(width=PAGE_W, height=PAGE_H)
    page.insert_image(page.rect, stream=buffer.getvalue())
    return doc.tobytes()


def encode(image: Image.Image, fmt: str, **kw) -> bytes:
    buffer = BytesIO()
    image.save(buffer, fmt, **kw)
    return buffer.getvalue()


def skew(image: Image.Image, degrees: float) -> Image.Image:
    return image.rotate(degrees, resample=Image.Resampling.BICUBIC, expand=True, fillcolor=(255, 255, 255))


def noisy(image: Image.Image, sigma=18, seed=7) -> Image.Image:
    rng = np.random.default_rng(seed)
    arr = np.asarray(image.convert("L"), dtype=np.float64)
    arr = np.clip(arr + rng.normal(0, sigma, arr.shape), 0, 255).astype(np.uint8)
    return Image.fromarray(arr).convert("RGB").filter(ImageFilter.GaussianBlur(0.6))


def multipage_tiff(images: list[Image.Image]) -> bytes:
    buffer = BytesIO()
    images[0].save(buffer, "TIFF", save_all=True, append_images=images[1:], compression="tiff_lzw")
    return buffer.getvalue()


def zipped(files: dict[str, bytes]) -> bytes:
    from zipfile import ZIP_DEFLATED, ZipFile
    out = BytesIO()
    with ZipFile(out, "w", ZIP_DEFLATED) as z:
        for name, data in files.items():
            z.writestr(name, data)
    return out.getvalue()


def blank_png(width, height) -> bytes:
    return encode(Image.new("L", (width, height), 255), "PNG", optimize=True)
