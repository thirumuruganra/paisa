from __future__ import annotations

from datetime import date
from pathlib import Path

from textual import work
from textual.app import ComposeResult
from textual.color import Color
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.widgets import DataTable, Digits, Static
from textual_plotext import PlotextPlot

from paisa.db.queries import get_dashboard_snapshot
from paisa.models import DailyBalancePoint, DashboardSnapshot
from paisa.tui.common import amount_cell, clip, right


class OverviewView(VerticalScroll):
    def __init__(self, db_path: Path, logo_text: str, **kwargs) -> None:
        super().__init__(classes="screen-view", **kwargs)
        self.db_path = db_path
        self.logo_text = logo_text

    def compose(self) -> ComposeResult:
        with Vertical(id="overview-data"):
            with Horizontal(id="overview-summary"):
                with Vertical(id="summary-balance"):
                    yield Static("Balance, Rs", classes="field-label")
                    yield Digits("0.00", id="summary-balance-value")
                with Vertical(id="overview-month"):
                    yield Static(date.today().strftime("%B %Y"), classes="field-label")
                    yield Static(id="summary-income")
                    yield Static(id="summary-expenses")
                    yield Static(id="summary-net")
            yield Static("Balance, last 30 days", classes="section-title")
            yield PlotextPlot(id="overview-balance-chart")
            yield Static("The balance chart needs transaction history.", id="overview-chart-empty", classes="note")
            yield Static("Recent transactions", classes="section-title")
            yield DataTable(id="overview-recent")
        with Vertical(id="overview-welcome"):
            yield Static(self.logo_text, id="overview-logo", markup=False)
            yield Static(
                "No transactions yet. Import PDFs: put bank statements in statements/, "
                "press ctrl+k and run “Import statements”.",
                id="overview-empty",
                classes="note",
            )

    def on_mount(self) -> None:
        table = self.query_one("#overview-recent", DataTable)
        table.cursor_type = "row"
        table.add_columns("Date", "Merchant", "Category", right("Amount (Rs)"))
        self.query_one("#overview-welcome").display = False
        self.load_dashboard()

    @work(exclusive=True)
    async def load_dashboard(self) -> None:
        snapshot = await get_dashboard_snapshot(self.db_path)
        self._update_dashboard(snapshot)

    def refresh_view(self) -> None:
        self.load_dashboard()

    def focus_default(self) -> None:
        # The page itself, so arrows scroll and the balance stays in view.
        self.focus(scroll_visible=False)

    def _update_dashboard(self, snapshot: DashboardSnapshot) -> None:
        has_data = bool(snapshot.recent_transactions)
        self.query_one("#overview-data").display = has_data
        self.query_one("#overview-welcome").display = not has_data

        self.query_one("#summary-balance-value", Digits).update(f"{snapshot.current_balance:,.2f}")
        net = snapshot.income_this_month - snapshot.expenses_this_month
        for selector, label, value in (
            ("#summary-income", "Income", f"+{snapshot.income_this_month:,.2f}"),
            ("#summary-expenses", "Expenses", f"-{snapshot.expenses_this_month:,.2f}"),
            ("#summary-net", "Net", f"{net:+,.2f}"),
        ):
            self.query_one(selector, Static).update(f"{label:<9}{value:>15}")

        table = self.query_one("#overview-recent", DataTable)
        table.clear(columns=False)
        for transaction in snapshot.recent_transactions:
            table.add_row(
                transaction.date.isoformat(),
                clip(transaction.merchant_name, 28),
                clip(transaction.category_name, 16),
                amount_cell(table, transaction),
            )

        self._render_balance_chart(snapshot.rolling_balance)

    def _render_balance_chart(self, points: list[DailyBalancePoint]) -> None:
        chart = self.query_one("#overview-balance-chart", PlotextPlot)
        chart.display = bool(points)
        self.query_one("#overview-chart-empty").display = not points
        if not points:
            return

        positions = list(range(len(points)))
        values = [point.balance for point in points]
        ticks = sorted(set(positions[:: max(1, len(points) // 4)]))
        if ticks[-1] != positions[-1]:
            ticks[-1] = positions[-1]
        low, high = min(values), max(values)
        levels = sorted({low, (low + high) / 2, high})

        chart.plt.clear_figure()
        chart.plt.clear_data()
        chart.plt.plot(positions, values, marker="braille", color=Color.parse(self.app.theme_variables["primary"]).rgb)
        chart.plt.xticks(ticks, [points[i].day.strftime("%d %b") for i in ticks])
        chart.plt.yticks(levels, [f"{level:,.0f}" for level in levels])
        chart.plt.frame(False)
        chart.refresh()
