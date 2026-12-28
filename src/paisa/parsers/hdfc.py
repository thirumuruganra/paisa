from __future__ import annotations

from typing import Any

from paisa.models import TransactionInput, TransactionType
from paisa.parsers.common import (
    append_narration,
    best_text_cell,
    cell_text,
    find_column,
    parse_date,
    parse_money,
)
from paisa.parsers.merchant_cleaner import clean_merchant_name


def is_hdfc_statement(text: str) -> bool:
    upper_text = text.upper()
    return "HDFC" in upper_text and "ICICI" not in upper_text


def parse_hdfc_tables(tables: list[list[list[Any]]]) -> list[TransactionInput]:
    transactions: list[TransactionInput] = []
    header: list[str] | None = None
    current: TransactionInput | None = None

    for table in tables:
        for raw_row in table:
            row = [cell_text(cell) for cell in raw_row]
            if not any(row):
                continue
            if _looks_like_header(row):
                header = row
                continue
            if header is None:
                continue

            date_index = find_column(header, "date")
            narration_index = find_column(header, "narration", "description", "particulars")
            debit_index = find_column(header, "withdrawal", "debit")
            credit_index = find_column(header, "deposit", "credit")
            balance_index = find_column(header, "closing balance", "balance")

            transaction_date = parse_date(row[date_index]) if date_index is not None else None
            if transaction_date is None:
                if current is not None:
                    extra_text = _continuation_text(row, debit_index, credit_index)
                    if extra_text:
                        current = append_narration(current, extra_text)
                        transactions[-1] = current
                continue

            narration = row[narration_index] if narration_index is not None else best_text_cell(row)
            debit = parse_money(row[debit_index]) if debit_index is not None else None
            credit = parse_money(row[credit_index]) if credit_index is not None else None
            running_balance = parse_money(row[balance_index]) if balance_index is not None else None

            amount = debit or credit
            if amount is None:
                continue

            transaction_type: TransactionType = "DEBIT" if debit else "CREDIT"
            current = TransactionInput(
                bank="HDFC",
                date=transaction_date,
                narration=narration,
                merchant_name=clean_merchant_name(narration),
                amount=amount,
                type=transaction_type,
                running_balance=running_balance,
            )
            transactions.append(current)

    if not transactions:
        raise ValueError("No HDFC transactions found")
    return transactions


def _looks_like_header(row: list[str]) -> bool:
    joined = " ".join(row).lower()
    return "date" in joined and any(word in joined for word in ["narration", "description"])


def _continuation_text(row: list[str], debit_index: int | None, credit_index: int | None) -> str:
    ignored = {index for index in [debit_index, credit_index] if index is not None}
    parts = [
        cell
        for index, cell in enumerate(row)
        if index not in ignored and cell and parse_date(cell) is None and parse_money(cell) is None
    ]
    return " ".join(parts).strip()
