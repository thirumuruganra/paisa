from __future__ import annotations

from datetime import datetime
from pathlib import Path

from rich.text import Text
from textual import work
from textual.app import ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, VerticalScroll
from textual.widgets import DataTable, Select, Static

from paisa.db.queries import get_expense_snapshot
from paisa.models import ExpenseBankFilter, ExpenseGrouping, ExpenseSnapshot, ExpenseTimeframe
from paisa.tui.common import clip, money, right


TIMEFRAME_OPTIONS: list[tuple[str, ExpenseTimeframe]] = [
    ("This month", "this_month"),
    ("Last 3 months", "last_3_months"),
    ("This year", "this_year"),
    ("All time", "all_time"),
]

GROUPING_OPTIONS: list[tuple[str, ExpenseGrouping]] = [
    ("By category", "category"),
    ("By bank", "bank"),
]

BANK_OPTIONS: list[tuple[str, ExpenseBankFilter]] = [
    ("All banks", "all"),
    ("HDFC", "HDFC"),
    ("ICICI", "ICICI"),
]

FILTERS = {"timeframe": TIMEFRAME_OPTIONS, "bank": BANK_OPTIONS, "grouping": GROUPING_OPTIONS}
BAR_WIDTH = 24


def _format_month_label(value: str) -> str:
    return datetime.strptime(value, "%Y-%m").strftime("%b %Y")


class ExpensesView(VerticalScroll):
    BINDINGS = [
        Binding("m", "cycle('timeframe')", "Period"),
        Binding("b", "cycle('bank')", "Bank"),
        Binding("g", "cycle('grouping')", "Group"),
    ]

    def __init__(self, db_path: Path, **kwargs) -> None:
        super().__init__(classes="screen-view", **kwargs)
        self.db_path = db_path

    def compose(self) -> ComposeResult:
        with Horizontal(id="expenses-filters"):
            for name, options in FILTERS.items():
                yield Select(options, value=options[0][1], allow_blank=False, compact=True, id=f"expenses-{name}")
        yield Static(id="expenses-status")
        yield DataTable(id="expenses-category-chart", show_cursor=False)
        yield Static(id="expenses-empty", classes="note")
        yield Static("Investments by month", classes="section-title")
        yield DataTable(id="expenses-investments-chart", show_cursor=False)
        yield Static(id="expenses-investments-empty", classes="note")

    def on_mount(self) -> None:
        for table in self.query(DataTable):
            table.can_focus = False
        self.load_expense_state()

    @work(exclusive=True)
    async def load_expense_state(self) -> None:
        snapshot = await get_expense_snapshot(
            self.db_path,
            timeframe=self._selected("timeframe"),
            bank=self._selected("bank"),
            grouping=self._selected("grouping"),
        )
        self._update_expense_state(snapshot)

    def refresh_view(self) -> None:
        self.load_expense_state()

    def focus_default(self) -> None:
        self.focus(scroll_visible=False)

    def action_cycle(self, name: str) -> None:
        select = self.query_one(f"#expenses-{name}", Select)
        values = [value for _, value in FILTERS[name]]
        select.value = values[(values.index(select.value) + 1) % len(values)]

    def on_select_changed(self, event: Select.Changed) -> None:
        self.load_expense_state()

    def _selected(self, name: str) -> str:
        return str(self.query_one(f"#expenses-{name}", Select).value)

    def _update_expense_state(self, snapshot: ExpenseSnapshot) -> None:
        status = self.query_one("#expenses-status", Static)
        empty = self.query_one("#expenses-empty", Static)

        if snapshot.debit_transaction_count == 0:
            status.update(f"{money(0)} spent: no non-investment expense transactions in this filter.")
            empty.update("No expense transactions yet here. Press m (period) or b (bank).")
        else:
            debits, categories = snapshot.debit_transaction_count, snapshot.category_count
            status.update(
                f"{money(snapshot.total_spend)} spent · {debits} debit{'' if debits == 1 else 's'} · "
                f"{categories} categor{'y' if categories == 1 else 'ies'} · investments excluded"
            )
            empty.update("No grouped totals for this filter.")

        rows = [(item.label, item.total_amount) for item in snapshot.breakdown]
        heading = "Category" if self._selected("grouping") == "category" else "Bank"
        self._fill_table("#expenses-category-chart", heading, rows, snapshot.total_spend)
        empty.display = not rows

        months = [(_format_month_label(item.month), item.total_amount) for item in snapshot.monthly_investments]
        self._fill_table("#expenses-investments-chart", "Month", months)
        investments_empty = self.query_one("#expenses-investments-empty", Static)
        investments_empty.update("No investment debits for this period and bank.")
        investments_empty.display = not months

    def _fill_table(self, selector: str, heading: str, rows: list[tuple[str, float]], total: float = 0) -> None:
        """Label, amount, share of total (if given) and a bar scaled to the largest row."""
        table = self.query_one(selector, DataTable)
        table.display = bool(rows)
        table.clear(columns=True)
        if not rows:
            return

        table.add_column(heading, width=18)
        table.add_column(right("Amount (Rs)"), width=14)
        if total:
            table.add_column(right("Share"), width=6)
        table.add_column("", width=BAR_WIDTH)
        largest = max(amount for _, amount in rows)
        colour = self.app.theme_variables["primary"]
        for label, amount in rows:
            share = [right(f"{amount / total:.0%}")] if total else []
            bar = "▇" * max(1, round(amount / largest * BAR_WIDTH)) if amount > 0 else ""
            table.add_row(clip(label, 18), right(f"{amount:,.2f}"), *share, Text(bar, style=colour))
