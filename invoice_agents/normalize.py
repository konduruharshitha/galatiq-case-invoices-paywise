"""Pure helpers that turn messy strings into clean values. No I/O, no LLM."""
from __future__ import annotations

import re
from datetime import date, datetime

from .db import SEED_INVENTORY

KNOWN_ITEMS = {name.lower(): name for name, _, _ in SEED_INVENTORY}

# --- OCR repair --------------------------------------------------------------
# Letter O/o or l/I sitting inside a number ("2O26", "$3,500.O0", "1l0") -> digit.
_OCR_ZERO = re.compile(r"(?<=\d)[Oo](?=[\d.,])|(?<=[\d.,])[Oo](?=\d)")
_OCR_ONE = re.compile(r"(?<=\d)[lI](?=\d)")


def repair_ocr(text: str) -> tuple[str, list[str]]:
    """Fix letter-for-digit OCR errors inside numeric tokens.

    Returns the repaired text and a list of human-readable repairs so the
    change is auditable (and can trigger human review downstream).
    """
    repairs: list[str] = []

    def fix_token(m: re.Match) -> str:
        tok = m.group(0)
        fixed = _OCR_ONE.sub("1", _OCR_ZERO.sub("0", tok))
        if fixed != tok:
            repairs.append(f"{tok} -> {fixed}")
        return fixed

    return re.sub(r"\S+", fix_token, text), repairs


# --- Items -------------------------------------------------------------------
def normalize_item(name: str) -> tuple[str, str | None]:
    """'Widget A' -> 'WidgetA'; 'WidgetA (rush order)' -> ('WidgetA', 'rush order').

    Known inventory names are matched case-insensitively; unknown names are
    collapsed to CamelCase without spaces so lookups stay consistent.
    """
    note = None
    m = re.search(r"\(([^)]*)\)", name)
    if m:
        note = m.group(1).strip() or None
        name = name[: m.start()] + name[m.end():]
    name = name.strip().lstrip("-*• ").strip()
    compact = re.sub(r"[^A-Za-z0-9]", "", name)
    if compact.lower() in KNOWN_ITEMS:
        return KNOWN_ITEMS[compact.lower()], note
    words = re.split(r"[^A-Za-z0-9]+", name)
    camel = "".join(w[:1].upper() + w[1:] for w in words if w)
    return camel or name, note


# --- Numbers -----------------------------------------------------------------
def parse_money(value) -> float | None:
    """'$1,000.00' -> 1000.0, '-250' -> -250.0, '' / None / garbage -> None."""
    if value is None:
        return None
    if isinstance(value, (int, float)):
        return float(value)
    s = str(value).strip()
    if not s:
        return None
    s, _ = repair_ocr(s)
    neg = s.startswith("-") or (s.startswith("(") and s.endswith(")"))
    digits = re.sub(r"[^\d.]", "", s)
    if not digits or digits.count(".") > 1:
        return None
    try:
        num = float(digits)
    except ValueError:
        return None
    return -num if neg else num


# --- Dates -------------------------------------------------------------------
_DATE_FORMATS = (
    "%Y-%m-%d", "%m/%d/%Y", "%d/%m/%Y", "%b %d %Y", "%b %d, %Y", "%B %d %Y", "%B %d, %Y",
    "%d-%b-%Y", "%d-%B-%Y", "%d %b %Y", "%d %B %Y", "%Y/%m/%d",
)


def parse_date(value) -> date | None:
    """Parse common invoice date formats. Returns None (never a guess) when unsure.

    Relative words like 'yesterday' or 'ASAP' are deliberately NOT resolved.
    """
    if value is None:
        return None
    if isinstance(value, date):
        return value
    s, _ = repair_ocr(str(value).strip())
    s = re.sub(r"\s+", " ", s).strip(" .")
    for fmt in _DATE_FORMATS:
        try:
            return datetime.strptime(s, fmt).date()
        except ValueError:
            continue
    return None


def normalize_invoice_number(value) -> str | None:
    """'1002', 'INV 1012', '#INV-1010' -> 'INV-1002' etc. Other schemes kept as-is."""
    if value is None:
        return None
    s = str(value).strip().lstrip("#").strip()
    if not s:
        return None
    m = re.fullmatch(r"(?i)(?:inv)?[\s#\-]*(\d+)", s)
    return f"INV-{m.group(1)}" if m else s


def clean_str(value) -> str | None:
    if value is None:
        return None
    s = re.sub(r"\s+", " ", str(value)).strip()
    return s or None
