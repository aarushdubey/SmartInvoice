"""Rebuild reading-order text lines, with column gaps, from positioned words."""
from __future__ import annotations

from .types import Line, Word


def rows_from_words(words: list[Word], page: int, width: float, height: float) -> list[Line]:
    """Group words on one visual baseline into a line. Wide gaps become three spaces so that table
    columns and side-by-side blocks stay separable ("Qty   Unit rate   Amount")."""
    words = [w for w in words if w.text.strip()]
    rows: list[list] = []  # [center, height, [words]]
    for word in sorted(words, key=lambda w: (w.box[1] + w.box[3]) / 2):
        center = (word.box[1] + word.box[3]) / 2
        h = max(word.box[3] - word.box[1], 1e-6)
        if rows and abs(center - rows[-1][0]) <= max(min(h, rows[-1][1]) * 0.6, 1.0):
            rows[-1][2].append(word)
            n = len(rows[-1][2])
            rows[-1][0] += (center - rows[-1][0]) / n
        else:
            rows.append([center, h, [word]])
    lines: list[Line] = []
    for index, (_, h, row) in enumerate(rows, 1):
        row.sort(key=lambda w: w.box[0])
        text, spans = "", []
        for i, word in enumerate(row):
            if i:
                prev = row[i - 1]
                gap = word.box[0] - prev.box[2]
                glyph = (prev.box[2] - prev.box[0]) / max(len(prev.text), 1)
                text += "   " if gap > max(glyph * 2.2, h * 1.1) else " "
            spans.append((len(text), len(text) + len(word.text), word.conf))
            text += word.text
        x0 = min(w.box[0] for w in row) / width
        y0 = min(w.box[1] for w in row) / height
        x1 = max(w.box[2] for w in row) / width
        y1 = max(w.box[3] for w in row) / height
        conf = round(sum(w.conf for w in row) / len(row), 3)
        lines.append(Line(text, page, index, conf, tuple(round(v, 4) for v in (x0, y0, x1, y1)), tuple(spans)))
    return lines
