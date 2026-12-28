from __future__ import annotations

from rich.markup import escape
from rich.text import Text
from textual.widgets import DataTable, Static

from paisa.models import LedgerTransaction


def money(amount: float) -> str:
    return f"Rs {amount:,.2f}"


def right(value: str, style: str = "") -> Text:
    """A right-aligned table cell (also used for numeric column headers)."""
    return Text(value, style=style, justify="right")


def clip(value: str, width: int) -> str:
    """One table cell of user data: truncated, and never parsed as markup."""
    return escape(value if len(value) <= width else f"{value[: width - 1]}…")


def amount_cell(table: DataTable, transaction: LedgerTransaction) -> Text:
    # The sign carries the meaning; colour only reinforces credits.
    if transaction.type == "CREDIT":
        return right(f"+{transaction.amount:,.2f}", table.app.theme_variables["text-success"])
    return right(f"-{transaction.amount:,.2f}")


def set_status(status: Static, message: str, error: bool = False) -> None:
    status.update(f"Error: {message}" if error else message)
    status.set_class(error, "-error")
    status.display = bool(message)
