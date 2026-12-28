from __future__ import annotations

from datetime import datetime
from pathlib import Path

from rich.text import Text
from textual import events, work
from textual.app import ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, Vertical
from textual.widgets import ContentSwitcher, DataTable, Static

from paisa.categorization import CategorizationService
from paisa.db.queries import (
    UNCATEGORIZED,
    ensure_category,
    get_month_sheet,
    list_categories,
    list_months,
    update_transaction_details,
)
from paisa.importers.pipeline import import_pasted_statement
from paisa.models import LedgerTransaction, MonthSheet, ParsedStatement
from paisa.tui.common import clip, right
from paisa.tui.widgets import CategoryPickerModal, PasteStatementModal


class MonthView(Vertical, can_focus=True):
    """One month at a time: give every transaction a category until the gap is 0."""

    BINDINGS = [
        Binding("v", "paste_statement", "Paste"),
        Binding("p", "step_month(-1)", "Prev"),
        Binding("n", "step_month(1)", "Next"),
        Binding("s", "switch_sheet", "Sheet"),
        Binding("u", "next_uncategorized", "Uncategorized"),
    ]

    def __init__(self, db_path: Path, **kwargs) -> None:
        super().__init__(classes="screen-view", **kwargs)
        self.db_path = db_path
        self._months: list[str] = []
        self._month: str | None = None  # None follows the newest month
        self._sheet: MonthSheet | None = None

    def compose(self) -> ComposeResult:
        yield Static(id="month-title")
        with Horizontal(id="month-checks"):
            yield Static(id="month-spend")
            yield Static(id="month-balances")
            yield Static(id="month-reconcile")
        with ContentSwitcher(id="month-sheets", initial="month-summary"):
            yield DataTable(id="month-summary", show_cursor=False)
            yield DataTable(id="month-transactions", cursor_type="row", zebra_stripes=True)
        yield Static(
            "No transactions yet. Copy the rows from your ICICI or HDFC .xls statement and paste them here, "
            "or put PDFs in statements/, press ctrl+k and run “Import statements”.",
            id="month-empty",
            classes="note",
        )

    def on_mount(self) -> None:
        self.query_one("#month-summary", DataTable).add_columns(
            "Category", right("Spent"), right("Received"), right("Net spent")
        )
        self.query_one("#month-transactions", DataTable).add_columns(
            "Date", "Merchant", "Category", right("Withdrawal"), right("Deposit"), right("Balance")
        )
        # Hidden until loaded: a table that vanishes takes the focus, and with it paste and the keys.
        self._show_data(False)
        self.query_one("#month-empty").display = False
        self.load_month()

    @work(exclusive=True, group="load")
    async def load_month(self) -> None:
        await self._load()

    async def _load(self) -> None:
        self._months = await list_months(self.db_path)
        if self._months:
            month = self._month if self._month in self._months else self._months[-1]
            self._sheet = await get_month_sheet(self.db_path, month)
            self._render_sheet(month, self._sheet)
        else:
            self._sheet = None
        self._show_data(self._sheet is not None)
        if self.has_focus:  # held only while there was no table to focus
            self.focus_default()

    def _show_data(self, has_data: bool) -> None:
        for selector in ("#month-title", "#month-checks", "#month-sheets"):
            self.query_one(selector).display = has_data
        self.query_one("#month-empty").display = not has_data

    def refresh_view(self) -> None:
        self.load_month()

    def focus_default(self) -> None:
        sheets = self.query_one("#month-sheets", ContentSwitcher)
        current = sheets.visible_content
        (current if sheets.display and current is not None else self).focus()

    def action_step_month(self, step: int) -> None:
        if not self._months:
            return
        current = self._months.index(self._month) if self._month in self._months else len(self._months) - 1
        target = current + step
        if 0 <= target < len(self._months):
            self._month = self._months[target]
            self.query_one("#month-transactions", DataTable).move_cursor(row=0)
            self.load_month()

    def action_switch_sheet(self) -> None:
        current = self.query_one("#month-sheets", ContentSwitcher).current
        self._show_sheet("month-summary" if current == "month-transactions" else "month-transactions")

    def action_next_uncategorized(self) -> None:
        if self._sheet is None:
            return
        rows = [i for i, t in enumerate(self._sheet.transactions) if t.category_name == UNCATEGORIZED]
        if not rows:
            self.app.notify("Every transaction this month has a category.")
            return
        table = self.query_one("#month-transactions", DataTable)
        # From the summary, start at the first one; otherwise go down and wrap around.
        start = table.cursor_row if table.has_focus else -1
        self._show_sheet("month-transactions")
        table.move_cursor(row=next((row for row in rows if row > start), rows[0]))

    def on_paste(self, event: events.Paste) -> None:
        event.stop()
        self.action_paste_statement(event.text)

    def action_paste_statement(self, text: str = "") -> None:
        self.app.push_screen(PasteStatementModal(text), self._import_pasted)

    def _import_pasted(self, statement: ParsedStatement | None) -> None:
        if statement is not None:
            self.import_pasted(statement)

    @work(exclusive=True, group="paste")
    async def import_pasted(self, statement: ParsedStatement) -> None:
        total = len(statement.transactions)
        self.app.notify(f"Sorting {total} {statement.bank} transactions into categories…")
        try:
            saved = await import_pasted_statement(self.db_path, statement)
        except Exception as exc:  # nothing was saved; keep the app up and say why
            self.app.notify(str(exc), title="Paste failed", severity="error", timeout=30, markup=False)
            return
        self._month = f"{max(row.date for row in statement.transactions):%Y-%m}"
        await self._load()
        self.app.refresh_data(skip=self)
        self.app.notify(f"{saved} saved, {total - saved} already there.", title="Paste finished")

    async def on_data_table_row_selected(self, event: DataTable.RowSelected) -> None:
        if event.data_table.id != "month-transactions" or self._sheet is None:
            return
        transaction = self._sheet.transactions[event.cursor_row]
        names = [name for _, name in await list_categories(self.db_path)]

        def save(category_name: str | None) -> None:
            if category_name is not None and category_name != transaction.category_name:
                self.run_worker(self._set_category(transaction, category_name), group="edit")

        self.app.push_screen(CategoryPickerModal(transaction, names), save)

    async def _set_category(self, transaction: LedgerTransaction, category_name: str) -> None:
        category_id = await ensure_category(self.db_path, category_name)
        await update_transaction_details(self.db_path, transaction.id, transaction.merchant_name, category_id)
        await CategorizationService(self.db_path).remember_feedback(
            merchant_name=transaction.merchant_name,
            narration=transaction.narration,
            category_id=category_id,
            transaction_id=transaction.id,
        )
        await self._load()
        if transaction.category_name == UNCATEGORIZED:
            self.action_next_uncategorized()
        self.app.refresh_data(skip=self)

    def _show_sheet(self, sheet_id: str) -> None:
        self.query_one("#month-sheets", ContentSwitcher).current = sheet_id
        self.focus_default()

    def _render_sheet(self, month: str, sheet: MonthSheet) -> None:
        self.query_one("#month-title", Static).update(
            f"{datetime.strptime(month, '%Y-%m'):%B %Y} · month {self._months.index(month) + 1} of {len(self._months)}"
        )

        def lines(selector: str, *rows: tuple[str, str]) -> None:
            self.query_one(selector, Static).update("\n".join(f"{label}{value:>{23 - len(label)}}" for label, value in rows))

        def balance(value: float | None) -> str:
            return "not printed" if value is None else f"{value:,.2f}"

        lines(
            "#month-spend",
            ("Total spend", f"{sheet.total.spent:,.2f}"),
            ("Received", f"{sheet.total.received:,.2f}"),
            ("Net spent", f"{sheet.net_spent:,.2f}"),
        )
        lines(
            "#month-balances",
            ("Opening", balance(sheet.opening_balance)),
            ("Closing", balance(sheet.closing_balance)),
            ("Balance check", self._balance_check(sheet)),
        )
        lines(
            "#month-reconcile",
            ("Gap", f"{sheet.gap:,.2f}"),
            ("Uncategorized", str(sheet.uncategorized_count)),
        )
        done = sheet.gap == 0 and sheet.uncategorized_count == 0
        self.query_one("#month-reconcile").set_class(done, "-done")

        summary = self.query_one("#month-summary", DataTable)
        summary.clear()
        warning = self.app.theme_variables["text-error"]
        for category, label, style in (
            (sheet.total, "TOTAL", "bold"),
            (sheet.uncategorized, "Uncategorized", warning if sheet.uncategorized_count else ""),
            *((category, category.name, "") for category in sheet.categories),
        ):
            summary.add_row(
                Text(label, style=style),
                *(right(f"{amount:,.2f}", style) for amount in (category.spent, category.received, category.net)),
            )

        table = self.query_one("#month-transactions", DataTable)
        row = table.cursor_row
        table.clear()
        for transaction in sheet.transactions:
            amount = right(f"{transaction.amount:,.2f}")
            is_debit = transaction.type == "DEBIT"
            table.add_row(
                transaction.date.strftime("%d %b"),
                clip(transaction.merchant_name, 18),
                Text("uncategorized", style=warning)
                if transaction.category_name == UNCATEGORIZED
                else clip(transaction.category_name, 16),
                amount if is_debit else "",
                "" if is_debit else amount,
                "" if transaction.running_balance is None else right(f"{transaction.running_balance:,.2f}"),
            )
        table.move_cursor(row=row)

    def _balance_check(self, sheet: MonthSheet) -> str:
        if sheet.opening_balance is None:
            return "unknown"
        return "OK" if sheet.balances_match else "mismatch"
