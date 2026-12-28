"""Statement rows copied from the bank's .xls file: cells split by tabs, one transaction per line.

ICICI: S No. | Value Date | Transaction Date | Cheque Number | Transaction Remarks | Withdrawal | Deposit | Balance
HDFC:  Date | Narration | Chq./Ref.No. | Value Dt | Withdrawal Amt. | Deposit Amt. | Closing Balance
"""
from __future__ import annotations

import csv

from paisa.models import Bank, ParsedStatement, TransactionInput
from paisa.parsers.common import parse_date
from paisa.parsers.merchant_cleaner import clean_merchant_name


HEADER_WORDS = ("narration", "transaction remarks")


def parse_pasted_rows(text: str) -> ParsedStatement:
    """Read pasted rows, oldest first. Raises ValueError rather than dropping a row it cannot read."""
    lines = text.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    transactions: list[TransactionInput] = []
    # csv, because Excel quotes a cell that contains a line break.
    for number, raw_row in enumerate(csv.reader((f"{line}\n" for line in lines), delimiter="\t"), start=1):
        row = _trim([" ".join(cell.split()) for cell in raw_row])
        if not _is_transaction_row(row):
            continue
        try:
            transaction = _parse_row(row)
        except ValueError as exc:
            raise ValueError(f"Row {number}: {exc}") from exc
        if transaction is not None:
            transactions.append(transaction)

    if not transactions:
        raise ValueError("No ICICI or HDFC rows found. Copy the cells from the .xls file, first column to Balance.")
    if len({transaction.bank for transaction in transactions}) > 1:
        raise ValueError("These rows mix ICICI and HDFC. Paste one bank at a time.")
    if find_balance_break(transactions) and not find_balance_break(transactions[::-1]):
        transactions.reverse()  # the statement was listed newest first
    return ParsedStatement(bank=transactions[0].bank, transactions=transactions)


def find_balance_break(transactions: list[TransactionInput]) -> TransactionInput | None:
    """The first row whose balance does not follow from the row before it."""
    for before, row in zip(transactions, transactions[1:]):
        change = row.amount if row.type == "CREDIT" else -row.amount
        if abs((before.running_balance or 0.0) + change - (row.running_balance or 0.0)) >= 0.01:
            return row
    return None


def _trim(row: list[str]) -> list[str]:
    """Drop empty cells at both ends: ICICI files start with an empty column."""
    while row and not row[0]:
        row = row[1:]
    while row and not row[-1]:
        row = row[:-1]
    return row


def _is_transaction_row(row: list[str]) -> bool:
    """False for headers, HDFC's rows of asterisks, and the text above and below the table."""
    joined = " ".join(row).lower()
    if not joined.strip("* ") or any(word in joined for word in HEADER_WORDS):
        return False
    starts_with_date = any(parse_date(cell) for cell in (row[:2] if row[0].isdigit() else row[:1]))
    return starts_with_date or len(row) in (7, 8)


def _parse_row(row: list[str]) -> TransactionInput | None:
    bank: Bank
    if len(row) == 8 and (day := parse_date(row[2])):
        bank, narration = "ICICI", row[4]
    elif len(row) == 7 and parse_date(row[3]) and (day := parse_date(row[0])):
        bank, narration = "HDFC", row[1]
    else:
        raise ValueError("does not match the ICICI or HDFC columns. Copy every column, first to Balance.")

    withdrawal, deposit, balance = (_amount(cell) for cell in row[-3:])
    if withdrawal and deposit:
        raise ValueError("has both a withdrawal and a deposit.")
    if not withdrawal and not deposit:
        return None  # no money moved
    if withdrawal < 0 or deposit < 0:
        raise ValueError("has a negative amount.")
    return TransactionInput(
        bank=bank,
        date=day,
        narration=narration,
        merchant_name=clean_merchant_name(narration),
        amount=withdrawal or deposit,
        type="DEBIT" if withdrawal else "CREDIT",
        running_balance=balance,
    )


def _amount(cell: str) -> float:
    if cell in ("", "-"):
        return 0.0
    try:
        return float(cell.replace(",", ""))
    except ValueError:
        hint = " Widen that column in Excel and copy again." if set(cell) == {"#"} else ""
        raise ValueError(f"“{cell}” is not an amount.{hint}") from None
