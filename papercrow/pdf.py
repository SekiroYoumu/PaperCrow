"""In-process PDFium operations. All native handles stay inside the document lock."""

import re
import threading
from contextlib import closing, contextmanager

import pypdfium2 as pdfium

from .source import Problem

LOCK = threading.RLock()


@contextmanager
def document(path):
    with LOCK:
        try:
            book = pdfium.PdfDocument(path)
        except pdfium.PdfiumError as exc:
            raise Problem(
                "locked_or_empty" if "password" in str(exc).lower() else "invalid_pdf"
            ) from None
        with book:
            if not len(book):
                raise Problem("locked_or_empty")
            yield book


def text(page):
    with closing(page.get_textpage()) as source:
        return source.get_text_range().replace("\ufffe", "-").replace("\r\n", "\n").strip()


def blocks(page):
    # Preserve the PDF's reading order. Split at paragraph gaps, starts of
    # captions, headings and column jumps, without reordering a two-column page.
    with closing(page.get_textpage()) as source:
        raw = source.get_text_range()
        lines = []
        previous = None
        for match in re.finditer(r"[^\r\n]+", raw):
            line = match[0].replace("\ufffe", "-").strip()
            if not line:
                continue
            try:
                pos = source.get_charbox(match.start() + len(match[0]) - len(match[0].lstrip()))
            except (IndexError, pdfium.PdfiumError):
                pos = None
            split = (
                not pos
                or not previous
                or re.match(
                    r"(?i)^(?:abstract\b|摘要|(?:supplement\w*\s+)?(?:fig(?:ure)?\.?|table)\s*[s\d])",
                    line,
                )
            )
            if previous and pos:
                height = max(previous[3] - previous[1], pos[3] - pos[1], 5)
                split = (
                    split
                    or previous[3] - pos[3] > height * 2.25
                    or pos[3] - previous[3] > height
                    or abs(previous[0] - pos[0]) > 56
                )
            if lines and split:
                yield "\n".join(lines)
                lines = []
            lines.append(line)
            previous = pos
        if lines:
            yield "\n".join(lines)
