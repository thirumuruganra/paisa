from __future__ import annotations

import re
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


TRANSACTION_LINE_RE = re.compile(
    r"^(?P<date>\d{2}-\d{2}-\d{4})\s*(?P<body>.*?)\s+(?P<amount>\d[\d,]*\.\d{2})\s+(?P<balance>\d[\d,]*\.\d{2})$"
)
OPENING_BALANCE_RE = re.compile(r"^(?P<date>\d{2}-\d{2}-\d{4})\s+B/F\s+(?P<balance>\d[\d,]*\.\d{2})$")


def is_icici_statement(text: str) -> bool:
    return "ICICI" in text.upper()


def parse_icici_statement(text: str, tables: list[list[list[Any]]]) -> list[TransactionInput]:
    transactions = _parse_icici_tables(tables)
    if transactions:
        return transactions

    transactions = parse_icici_text(text)
    if not transactions:
        raise ValueError("No ICICI transactions found")
    return transactions


def parse_icici_text(text: str) -> list[TransactionInput]:
    transactions: list[TransactionInput] = []
    pending_narration: list[str] = []
    in_transaction_section = False
    previous_balance: float | None = None
    can_append_continuation = False

    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        if line.startswith("Account Related Other Information"):
            break
        if line.startswith("Statement of Transactions in Savings Account"):
            in_transaction_section = False
            pending_narration.clear()
            can_append_continuation = False
            continue
        if line.upper() == "DATE MODE PARTICULARS DEPOSITS WITHDRAWALS BALANCE":
            in_transaction_section = True
            pending_narration.clear()
            can_append_continuation = False
            continue
        if not in_transaction_section:
            continue
        if line.startswith("Page ") or line.startswith("Total:"):
            pending_narration.clear()
            can_append_continuation = False
            continue

        opening_match = OPENING_BALANCE_RE.match(line)
        if opening_match:
            previous_balance = parse_money(opening_match.group("balance"))
            pending_narration.clear()
            can_append_continuation = False
            continue

        transaction_match = TRANSACTION_LINE_RE.match(line)
        if transaction_match:
            transaction_date = parse_date(transaction_match.group("date"))
            if transaction_date is None:
                pending_narration.append(line)
                can_append_continuation = False
                continue

            amount = parse_money(transaction_match.group("amount"))
            balance = parse_money(transaction_match.group("balance"))
            if amount is None or balance is None:
                pending_narration.append(line)
                can_append_continuation = False
                continue

            body = transaction_match.group("body").strip()
            narration_parts = [*pending_narration]
            if body and body.upper() != "B/F":
                narration_parts.append(body)
            narration = " ".join(narration_parts).strip()
            pending_narration.clear()

            transaction_type = _infer_transaction_type(previous_balance, amount, balance)
            previous_balance = balance
            can_append_continuation = not body and bool(transactions or narration)

            if not narration or transaction_type is None:
                continue

            transactions.append(
                TransactionInput(
                    bank="ICICI",
                    date=transaction_date,
                    narration=narration,
                    merchant_name=clean_merchant_name(narration),
                    amount=amount,
                    type=transaction_type,
                    running_balance=balance,
                )
            )
            continue

        if can_append_continuation and transactions and _looks_like_continuation(line):
            transactions[-1] = append_narration(transactions[-1], line)
            can_append_continuation = False
            continue

        pending_narration.append(line)
        can_append_continuation = False

    return transactions


def _parse_icici_tables(tables: list[list[list[Any]]]) -> list[TransactionInput]:
    transactions: list[TransactionInput] = []
    header: list[str] | None = None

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
            narration_index = find_column(header, "remarks", "description", "particulars", "narration")
            debit_index = find_column(header, "withdrawal", "debit")
            credit_index = find_column(header, "deposit", "credit")
            balance_index = find_column(header, "balance")

            transaction_date = parse_date(row[date_index]) if date_index is not None else None
            if transaction_date is None:
                continue

            narration = row[narration_index] if narration_index is not None else best_text_cell(row)
            debit = parse_money(row[debit_index]) if debit_index is not None else None
            credit = parse_money(row[credit_index]) if credit_index is not None else None
            running_balance = parse_money(row[balance_index]) if balance_index is not None else None
            amount = debit or credit
            if amount is None:
                continue

            transaction_type: TransactionType = "DEBIT" if debit else "CREDIT"
            transactions.append(
                TransactionInput(
                    bank="ICICI",
                    date=transaction_date,
                    narration=narration,
                    merchant_name=clean_merchant_name(narration),
                    amount=amount,
                    type=transaction_type,
                    running_balance=running_balance,
                )
            )

    return transactions


def _looks_like_header(row: list[str]) -> bool:
    joined = " ".join(row).lower()
    return "date" in joined and any(
        word in joined for word in ["remarks", "description", "particulars", "narration"]
    )


def _infer_transaction_type(
    previous_balance: float | None, amount: float, balance: float
) -> TransactionType | None:
    if previous_balance is None:
        return None
    if abs((previous_balance + amount) - balance) < 0.01:
        return "CREDIT"
    if abs((previous_balance - amount) - balance) < 0.01:
        return "DEBIT"
    return None


def _looks_like_continuation(line: str) -> bool:
    if parse_date(line) is not None:
        return False
    if _looks_like_transaction_narration(line):
        return False
    return "/" not in line[:8] and len(line) > 3


def _looks_like_transaction_narration(line: str) -> bool:
    upper_line = line.upper()
    return upper_line.startswith(("UPI/", "NEFT", "IMPS", "RTGS", "ACH", "NWD", "POS"))
