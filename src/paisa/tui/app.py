from __future__ import annotations

from pathlib import Path

from textual import work
from textual.app import App, ComposeResult
from textual.binding import Binding
from textual.content import Content
from textual.theme import Theme
from textual.widget import Widget
from textual.widgets import ContentSwitcher, Footer, Header, Tab, Tabs

from paisa.ai import ChatService
from paisa.config import Settings
from paisa.importers.pipeline import import_statements
from paisa.tui.screens import AskAiView, CategoriesView, ExpensesView, LedgerView, MonthView, OverviewView
from paisa.tui.widgets import CommandPaletteModal, PaletteCommand


LOGO = """ 888888ba   .d888888  dP .d88888b   .d888888  
 88    `8b d8'    88  88 88.    "' d8'    88  
a88aaaa8P' 88aaaaa88a 88 `Y88888b. 88aaaaa88a 
 88        88     88  88       `8b 88     88  
 88        88     88  88 d8'   .8P 88     88  
 dP        88     88  dP  Y88888P  88     88  
"""

VIEWS = ("month", "overview", "expenses", "ledger", "categories", "ask-ai")
VIEW_TITLES = ("Month", "Overview", "Expenses", "Ledger", "Categories", "Ask AI")
MAX_FAILURES_SHOWN = 6


def _calm_theme(
    name: str, *, dark: bool, background: str, surface: str, panel: str, foreground: str,
    muted: str, accent: str, success: str, error: str,
) -> Theme:
    """A ledger palette: tinted neutrals and one warm accent."""
    return Theme(
        name=name, dark=dark, primary=accent, secondary=muted, accent=accent, warning=accent,
        success=success, error=error, foreground=foreground, background=background,
        surface=surface, panel=panel,
        variables={
            "text-muted": muted,
            "text-primary": accent,
            "text-accent": accent,
            "text-success": success,
            "text-error": error,
            "border-blurred": panel,
            "block-cursor-background": accent,
            "block-cursor-foreground": background,
            "block-cursor-blurred-background": panel,
            "block-cursor-blurred-foreground": foreground,
            "footer-background": surface,
            "footer-key-foreground": accent,
            "footer-description-foreground": foreground,
        },
    )


INK = _calm_theme(
    "paisa-ink", dark=True, background="#14161b", surface="#1d2027", panel="#2a2e37",
    foreground="#e6e1d5", muted="#a8a397", accent="#dda662", success="#9fc08c", error="#e8948a",
)
PAPER = _calm_theme(
    "paisa-paper", dark=False, background="#f6f2e9", surface="#ece6d8", panel="#ded6c4",
    foreground="#23252b", muted="#55524a", accent="#854310", success="#335c2c", error="#97302a",
)


class PaisaTuiApp(App[None]):
    CSS_PATH = "app.tcss"
    VERTICAL_BREAKPOINTS = [(0, "-short"), (30, "-medium"), (40, "-tall")]
    ENABLE_COMMAND_PALETTE = False  # ours is ctrl+k; two palettes confused the footer
    BINDINGS = [
        *(
            Binding(str(number), f"show('{view}')", title, show=False)
            for number, (view, title) in enumerate(zip(VIEWS, VIEW_TITLES), start=1)
        ),
        Binding("q", "quit", "Quit"),
        Binding("t", "toggle_theme", "Theme"),
        Binding("ctrl+k", "command_palette", "Palette", priority=True),
    ]

    def __init__(self, settings: Settings, chat_service: ChatService | None = None) -> None:
        super().__init__()
        self.settings = settings
        self.active_view = "month"
        self.chat_service = chat_service
        self.register_theme(INK)
        self.register_theme(PAPER)
        self.theme = INK.name

    def format_title(self, title: str, sub_title: str) -> Content:
        # The stock header dims the path below 4.5:1 on the paper theme.
        return Content.assemble(title, " — ", sub_title)

    def compose(self) -> ComposeResult:
        yield Header(show_clock=True, icon="")
        yield Tabs(
            *(
                Tab(f"{number} {title}", id=f"tab-{view}")
                for number, (view, title) in enumerate(zip(VIEWS, VIEW_TITLES), start=1)
            )
        )
        with ContentSwitcher(id="view-switcher", initial="view-month"):
            yield MonthView(self.settings.db_path, id="view-month")
            yield OverviewView(self.settings.db_path, LOGO, id="view-overview")
            yield ExpensesView(self.settings.db_path, id="view-expenses")
            yield LedgerView(self.settings.db_path, id="view-ledger")
            yield CategoriesView(self.settings.db_path, id="view-categories")
            yield AskAiView(self.settings.db_path, chat_service=self.chat_service, id="view-ask-ai")
        yield Footer()

    def on_mount(self) -> None:
        self.title = "Paisa"
        self.sub_title = self._display_path()
        self.query_one(Tabs).can_focus = False
        self._show_view("month")

    def on_tabs_tab_activated(self, event: Tabs.TabActivated) -> None:
        view = (event.tab.id or "").removeprefix("tab-")
        # Mouse clicks only: keyboard switches have already set active_view.
        if event.tab.id == event.tabs.active and view != self.active_view:
            self._show_view(view)

    def action_show(self, view_name: str) -> None:
        self._show_view(view_name)

    def action_toggle_theme(self) -> None:
        self.theme = PAPER.name if self.theme == INK.name else INK.name
        self.refresh_data()  # table cells and the chart hold concrete colours

    def action_command_palette(self) -> None:
        self.push_screen(CommandPaletteModal(self._palette_commands()), self._handle_palette_command)

    def refresh_data(self, skip: Widget | None = None) -> None:
        for view_name in VIEWS:
            view = self.query_one(f"#view-{view_name}")
            if view is not skip:
                view.refresh_view()

    @work(exclusive=True, group="import")
    async def run_manual_import(self) -> None:
        self.sub_title = "Importing statements…"
        self.notify(f"Reading PDFs in {self.settings.statements_dir}", title="Importing statements", markup=False)
        try:
            result = await import_statements(
                db_path=self.settings.db_path,
                statements_dir=self.settings.statements_dir,
                password_provider=None,
            )
        except Exception as exc:
            self.notify(str(exc), title="Import failed", severity="error", timeout=30, markup=False)
            return
        finally:
            self.sub_title = self._display_path()
        self.refresh_data()

        summary = (
            f"{result.imported_files} file(s), {result.imported_transactions} transaction(s), "
            f"{result.skipped_duplicates} already imported."
        )
        if not result.failures:
            self.notify(summary, title="Import finished", markup=False)
            return

        lines = [f"{failure.filename}: {failure.reason}" for failure in result.failures[:MAX_FAILURES_SHOWN]]
        hidden = len(result.failures) - len(lines)
        if hidden:
            lines.append(f"…and {hidden} more.")
        self.notify(
            "\n".join([summary, *lines, "Run `paisa import` in a terminal to see all and enter passwords."]),
            title=f"Import: {len(result.failures)} file(s) failed",
            severity="error",
            timeout=30,
            markup=False,
        )

    def _display_path(self) -> str:
        path, home = self.settings.db_path, Path.home()
        return f"~/{path.relative_to(home)}" if path.is_relative_to(home) else str(path)

    def _show_view(self, view_name: str) -> None:
        self.active_view = view_name
        self.query_one(ContentSwitcher).current = f"view-{view_name}"
        self.query_one(Tabs).active = f"tab-{view_name}"
        self.query_one(f"#view-{view_name}").focus_default()

    def _palette_commands(self) -> list[PaletteCommand]:
        descriptions = (
            "Sort one month until it adds up",
            "Balance, this month, recent activity",
            "Where the money goes",
            "Find and fix transactions",
            "Add, rename or delete categories",
            "Question your data, locally",
        )
        return [
            *(
                PaletteCommand(f"jump-{view}", f"Jump to {title}", description)
                for view, title, description in zip(VIEWS, VIEW_TITLES, descriptions)
            ),
            PaletteCommand("manual-import", "Import statements", "Read new PDFs from statements/"),
            PaletteCommand("paste-statement", "Paste statement", "Copy rows from the bank's .xls file"),
            PaletteCommand("refresh-dashboard", "Refresh data", "Reload every view from the database"),
        ]

    def _handle_palette_command(self, command: PaletteCommand | None) -> None:
        if command is None:
            return

        if command.id.startswith("jump-"):
            self._show_view(command.id.removeprefix("jump-"))
        elif command.id == "manual-import":
            self.run_manual_import()
        elif command.id == "paste-statement":
            self._show_view("month")
            self.query_one(MonthView).action_paste_statement()
        elif command.id == "refresh-dashboard":
            self.refresh_data()
            self.notify("Reloaded from the database.")
        elif command.id == "search-merchants":
            self._search_merchants(command.query or "")

    def _search_merchants(self, query: str) -> None:
        self._show_view("ledger")
        search = self.query_one("#ledger-search")
        search.value = query
        search.focus()
