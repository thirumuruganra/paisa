from __future__ import annotations

from textual import events
from textual.app import ComposeResult
from textual.containers import Horizontal, Vertical
from textual.screen import ModalScreen
from textual.widgets import Button, Static

from paisa.models import ParsedStatement
from paisa.parsers.pasted import find_balance_break, parse_pasted_rows
from paisa.tui.common import set_status


class PasteStatementModal(ModalScreen[ParsedStatement | None]):
    """Shows what pasted statement rows contain before they are saved."""

    BINDINGS = [("escape", "cancel", "Close")]

    def __init__(self, text: str = "") -> None:
        super().__init__()
        self._text = text
        self._statement: ParsedStatement | None = None

    def compose(self) -> ComposeResult:
        with Vertical(id="paste-modal", classes="modal"):
            yield Static("Paste a bank statement", classes="section-title")
            yield Static(
                "In the ICICI or HDFC .xls file, copy the rows from the first column to the last Balance cell. "
                "Then paste here with ctrl+v (ctrl+shift+v in some terminals).",
                classes="hint",
            )
            yield Static(id="paste-preview", markup=False)
            yield Static(id="paste-status", classes="status", markup=False)
            with Horizontal(id="paste-actions"):
                yield Button("Cancel", id="paste-cancel", compact=True)
                yield Button("Import", id="paste-import", variant="primary", compact=True)
            yield Static("enter import · esc cancel · paste again to replace", classes="hint")

    def on_mount(self) -> None:
        self._read(self._text)

    def on_paste(self, event: events.Paste) -> None:
        event.stop()
        self._read(event.text)

    def on_button_pressed(self, event: Button.Pressed) -> None:
        self.dismiss(self._statement if event.button.id == "paste-import" else None)

    def action_cancel(self) -> None:
        self.dismiss(None)

    def _read(self, text: str) -> None:
        self._statement = None
        preview = message = ""
        error = False
        if text.strip():
            try:
                self._statement = parse_pasted_rows(text)
            except ValueError as exc:
                message, error = str(exc), True
            else:
                preview = _describe(self._statement)
                broken = find_balance_break(self._statement.transactions)
                message = "Balances add up. Rows you already have will be skipped."
                if broken is not None:
                    message = (
                        f"Balance does not follow at {broken.date:%d %b %Y}, {broken.narration[:40]}. "
                        "A row may be missing. You can still import."
                    )
                    error = True
        self.query_one("#paste-preview", Static).update(preview)
        self.query_one("#paste-preview").display = bool(preview)
        set_status(self.query_one("#paste-status", Static), message, error)
        button = self.query_one("#paste-import", Button)
        button.disabled = self._statement is None
        (self.query_one("#paste-cancel") if button.disabled else button).focus()


def _describe(statement: ParsedStatement) -> str:
    rows = statement.transactions
    days = [row.date for row in rows]
    withdrawals = sum(row.amount for row in rows if row.type == "DEBIT")
    deposits = sum(row.amount for row in rows if row.type == "CREDIT")
    return (
        f"{statement.bank} · {len(rows)} transaction{'' if len(rows) == 1 else 's'} · "
        f"{min(days):%d %b %Y} to {max(days):%d %b %Y}\n"
        f"Withdrawals {withdrawals:,.2f} · Deposits {deposits:,.2f}"
    )
