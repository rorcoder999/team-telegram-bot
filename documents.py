"""Text extraction from uploaded files.

Kept separate from the handler so the parsing is testable without Telegram.
"""

from __future__ import annotations

import csv
import io
import logging

logger = logging.getLogger(__name__)

# Telegram's own ceiling for bot downloads is 20MB.
MAX_FILE_BYTES = 20 * 1024 * 1024
# Roughly 30k characters keeps a request well inside the model's context.
MAX_CHARS = 30_000

PLAIN_SUFFIXES = {
    ".txt", ".md", ".markdown", ".rst", ".log", ".json", ".yaml", ".yml",
    ".py", ".c", ".h", ".cpp", ".hpp", ".ino", ".js", ".ts", ".sh", ".ini",
    ".cfg", ".toml", ".xml", ".html", ".css", ".sql",
}


class UnsupportedFile(ValueError):
    pass


class EmptyDocument(ValueError):
    pass


def suffix_of(filename: str) -> str:
    _, _, ext = filename.rpartition(".")
    return f".{ext.lower()}" if ext else ""


def extract(data: bytes, filename: str) -> str:
    """Pull readable text out of a supported file, or explain why we cannot."""
    suffix = suffix_of(filename)

    if suffix == ".pdf":
        text = _from_pdf(data)
    elif suffix == ".docx":
        text = _from_docx(data)
    elif suffix == ".csv":
        text = _from_csv(data)
    elif suffix in PLAIN_SUFFIXES:
        text = data.decode("utf-8", errors="replace")
    else:
        raise UnsupportedFile(
            f"I can't read {suffix or 'that file type'} — "
            "send a PDF, DOCX, CSV, or a plain text/code file."
        )

    text = text.strip()
    if not text:
        raise EmptyDocument(
            "I couldn't find any text in that. If it's a scanned PDF it's images, "
            "not text, and I can't read it."
        )

    if len(text) > MAX_CHARS:
        logger.info("Truncating %s from %d chars", filename, len(text))
        text = text[:MAX_CHARS] + "\n\n[... truncated ...]"
    return text


def _from_pdf(data: bytes) -> str:
    from pypdf import PdfReader

    reader = PdfReader(io.BytesIO(data))
    pages = []
    for number, page in enumerate(reader.pages, start=1):
        try:
            content = page.extract_text() or ""
        except Exception as exc:  # noqa: BLE001 - one bad page must not kill the read
            logger.warning("Could not read page %d: %s", number, exc)
            continue
        if content.strip():
            pages.append(f"--- page {number} ---\n{content}")
    return "\n\n".join(pages)


def _from_docx(data: bytes) -> str:
    import docx

    document = docx.Document(io.BytesIO(data))
    parts = [p.text for p in document.paragraphs if p.text.strip()]

    for table in document.tables:
        for row in table.rows:
            cells = [c.text.strip() for c in row.cells if c.text.strip()]
            if cells:
                parts.append(" | ".join(cells))
    return "\n".join(parts)


def _from_csv(data: bytes) -> str:
    text = data.decode("utf-8", errors="replace")
    rows = list(csv.reader(io.StringIO(text)))
    return "\n".join(" | ".join(row) for row in rows if any(row))
