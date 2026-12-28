"""Cell and row helpers shared by the bank parsers."""
from __future__ import annotations

import re
from dataclasses import replace
from datetime import date, datetime
from typing import Any

from paisa.models import TransactionInput
from paisa.parsers.merchant_cleaner import clean_merchant_name


DATE_FORMATS = ("%d/%m/%Y", "%d-%m-%Y", "%d/%m/%y", "%d-%m-%y", "%d %b %Y", "%d-%b-%Y", "%d-%b-%y")


def find_column(header: list[str], *needles: str) -> int | None:
    for index, cell in enumerate(header):
        lower_cell = cell.lower()
        if any(needle in lower_cell for needle in needles):
            return index
    return None


def cell_text(cell: Any) -> str:
    return str(cell or "").replace("\n", " ").strip()


def parse_date(value: str) -> date | None:
    value = value.strip()
    if not value:
        return None
    for date_format in DATE_FORMATS:
        try:
            return datetime.strptime(value, date_format).date()
        except ValueError:
            continue
    return None


def parse_money(value: str) -> float | None:
    cleaned = value.replace(",", "").strip()
    cleaned = re.sub(r"\s*(cr|dr)\s*$", "", cleaned, flags=re.IGNORECASE)
    if not cleaned or cleaned in {"-", "0", "0.00"}:
        return None
    match = re.search(r"-?\d+(?:\.\d{1,2})?", cleaned)
    return abs(float(match.group(0))) if match else None


def best_text_cell(row: list[str]) -> str:
    text_cells = [cell for cell in row if cell and not parse_date(cell) and parse_money(cell) is None]
    return max(text_cells, key=len, default="")


def append_narration(transaction: TransactionInput, extra_text: str) -> TransactionInput:
    narration = f"{transaction.narration} {extra_text}".strip()
    return replace(transaction, narration=narration, merchant_name=clean_merchant_name(narration))
