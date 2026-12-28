from __future__ import annotations

from pathlib import Path

from textual import work
from textual.app import ComposeResult
from textual.containers import Horizontal, Vertical
from textual.widgets import Button, DataTable, Input, Static

from paisa.db.queries import delete_category, ensure_category, list_category_summaries, rename_category
from paisa.models import CategorySummary
from paisa.tui.common import clip, right, set_status


class CategoriesView(Vertical):
    def __init__(self, db_path: Path, **kwargs) -> None:
        super().__init__(classes="screen-view", **kwargs)
        self.db_path = db_path
        self._categories: list[CategorySummary] = []

    def compose(self) -> ComposeResult:
        yield DataTable(id="categories-table")
        yield Static("No categories yet. Type a name below and press enter.", id="categories-empty", classes="note")
        yield Static(id="categories-status", classes="status")
        with Horizontal(id="categories-toolbar"):
            yield Input(placeholder="Category name", id="categories-name", compact=True)
            yield Button("Add", id="categories-add", variant="primary", compact=True)
            yield Button("Rename", id="categories-rename", compact=True)
            yield Button("Delete", id="categories-delete", compact=True)
            yield Button("Refresh", id="categories-refresh", compact=True)
        yield Static(
            "Rename and Delete act on the highlighted row. Only unused categories can be deleted; "
            "Misc is locked because imports fall back to it.",
            classes="hint",
        )

    def on_mount(self) -> None:
        table = self.query_one("#categories-table", DataTable)
        table.cursor_type = "row"
        table.zebra_stripes = True
        table.add_column("Category", width=24)
        for label in ("Transactions", "Rules", "Examples"):
            table.add_column(right(label))
        set_status(self.query_one("#categories-status", Static), "")
        self.load_categories()

    def focus_default(self) -> None:
        table = self.query_one("#categories-table", DataTable)
        (table if table.display else self.query_one("#categories-name", Input)).focus()

    def refresh_view(self) -> None:
        self.load_categories()

    @work(exclusive=True)
    async def load_categories(self) -> None:
        self._categories = await list_category_summaries(self.db_path)
        self._render_categories()

    def on_input_submitted(self, event: Input.Submitted) -> None:
        if event.input.id == "categories-name":
            self._handle_add()

    def on_button_pressed(self, event: Button.Pressed) -> None:
        if event.button.id == "categories-add":
            self._handle_add()
        elif event.button.id == "categories-rename":
            self.run_worker(self._rename_selected(), exclusive=True)
        elif event.button.id == "categories-delete":
            self.run_worker(self._delete_selected(), exclusive=True)
        elif event.button.id == "categories-refresh":
            self.load_categories()

    def _handle_add(self) -> None:
        self.run_worker(self._add_category(), exclusive=True)

    async def _add_category(self) -> None:
        name = self.query_one("#categories-name", Input).value.strip()
        if not name:
            self._set_status("Type a category name first.", error=True)
            return

        await ensure_category(self.db_path, name)
        self.query_one("#categories-name", Input).value = ""
        self._set_status(f"Added {name}.")
        await self._reload_after_change()

    async def _rename_selected(self) -> None:
        selected = self._selected_category()
        if selected is None:
            self._set_status("No category to rename.", error=True)
            return

        new_name = self.query_one("#categories-name", Input).value.strip()
        if not new_name:
            self._set_status("Type the new name below, then press Rename.", error=True)
            return

        try:
            await rename_category(self.db_path, selected.category_id, new_name)
        except (LookupError, ValueError) as exc:
            self._set_status(str(exc), error=True)
            return

        self.query_one("#categories-name", Input).value = ""
        self._set_status(f"Renamed {selected.category_name} to {new_name}.")
        await self._reload_after_change()

    async def _delete_selected(self) -> None:
        selected = self._selected_category()
        if selected is None:
            self._set_status("No category to delete.", error=True)
            return

        try:
            await delete_category(self.db_path, selected.category_id)
        except (LookupError, ValueError) as exc:
            self._set_status(str(exc), error=True)
            return

        self._set_status(f"Deleted {selected.category_name}.")
        await self._reload_after_change()

    async def _reload_after_change(self) -> None:
        self._categories = await list_category_summaries(self.db_path)
        self._render_categories()
        self.app.refresh_data(skip=self)

    def _render_categories(self) -> None:
        table = self.query_one("#categories-table", DataTable)
        table.clear(columns=False)
        for category in self._categories:
            table.add_row(
                clip(category.category_name, 24),
                right(str(category.transaction_count)),
                right(str(category.rule_count)),
                right(str(category.example_count)),
            )

        has_rows = bool(self._categories)
        table.display = has_rows
        self.query_one("#categories-empty", Static).display = not has_rows

    def _selected_category(self) -> CategorySummary | None:
        if not self._categories:
            return None

        table = self.query_one("#categories-table", DataTable)
        row_index = table.cursor_row
        if row_index is None or row_index < 0:
            row_index = 0
        if row_index >= len(self._categories):
            row_index = len(self._categories) - 1
        return self._categories[row_index]

    def _set_status(self, message: str, error: bool = False) -> None:
        set_status(self.query_one("#categories-status", Static), message, error)
