"""File readers. Structured formats are parsed in code; TXT/PDF yield text for
the ingestion agent (LLM extraction online, rule-based extraction offline)."""
from __future__ import annotations

from pathlib import Path

import pdfplumber

from ..models import Invoice
from .structured import parse_csv, parse_json, parse_xml
from .text_rules import parse_text_rules

STRUCTURED_PARSERS = {".json": parse_json, ".xml": parse_xml, ".csv": parse_csv}
TEXT_EXTENSIONS = {".txt", ".pdf"}


class ReaderError(Exception):
    """The file could not be read or parsed (corrupt, empty, wrong format)."""


def is_structured(path: str | Path) -> bool:
    return Path(path).suffix.lower() in STRUCTURED_PARSERS


def extract_text(path: str | Path) -> str:
    """Return the document's text. PDFs go through pdfplumber."""
    path = Path(path)
    try:
        if path.suffix.lower() == ".pdf":
            with pdfplumber.open(path) as pdf:
                text = "\n".join(page.extract_text() or "" for page in pdf.pages)
        else:
            text = path.read_text(encoding="utf-8", errors="replace")
    except Exception as exc:  # pdfplumber raises several types for corrupt files
        raise ReaderError(f"could not read {path.name}: {type(exc).__name__}") from exc
    if not text.strip():
        raise ReaderError(f"{path.name} contains no extractable text")
    return text


def parse_structured(path: str | Path, text: str) -> Invoice:
    path = Path(path)
    parser = STRUCTURED_PARSERS[path.suffix.lower()]
    try:
        return parser(text, path.name)
    except Exception as exc:
        raise ReaderError(f"could not parse {path.name}: {type(exc).__name__}: {exc}") from exc


def read_invoice_offline(path: str | Path) -> Invoice:
    """Deterministic read of any supported file (no LLM). Used offline and in tests."""
    path = Path(path)
    text = extract_text(path)
    if is_structured(path):
        return parse_structured(path, text)
    return parse_text_rules(text, path.name)


__all__ = [
    "ReaderError", "extract_text", "is_structured", "parse_structured",
    "parse_text_rules", "read_invoice_offline", "TEXT_EXTENSIONS", "STRUCTURED_PARSERS",
]
