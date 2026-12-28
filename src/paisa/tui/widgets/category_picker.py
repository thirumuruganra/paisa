from __future__ import annotations

from rich.text import Text
from textual.app import ComposeResult
from textual.containers import Vertical
from textual.screen import ModalScreen
from textual.widgets import Input, OptionList, Static

from paisa.models import LedgerTransaction


class CategoryPickerModal(ModalScreen[str | None]):
    """Pick a category from the list or type a new one. Returns its name."""

    BINDINGS = [
        ("escape", "cancel", "Close"),
        ("up", "move(-1)", "Previous"),
        ("down", "move(1)", "Next"),
    ]

    def __init__(self, transaction: LedgerTransaction, categories: list[str]) -> None:
        super().__init__()
        self.transaction = transaction
        self.categories = categories
        self._choices: list[str] = []

    def compose(self) -> ComposeResult:
        with Vertical(id="category-picker-modal", classes="modal"):
            sign = "+" if self.transaction.type == "CREDIT" else "-"
            yield Static(
                f"{self.transaction.merchant_name}  {sign}{self.transaction.amount:,.2f}",
                classes="section-title",
                markup=False,
            )
            yield Static(self.transaction.narration, classes="note", markup=False)
            yield Input(placeholder="Type to filter, or type a new category", id="category-picker-input", compact=True)
            yield OptionList(id="category-picker-options")
            yield Static("↑↓ choose · enter save · esc cancel", classes="hint")

    def on_mount(self) -> None:
        self._refresh_options("")
        options = self.query_one("#category-picker-options", OptionList)
        if self.transaction.category_name in self._choices:
            options.highlighted = self._choices.index(self.transaction.category_name)
        self.query_one("#category-picker-input", Input).focus()

    def action_move(self, step: int) -> None:
        options = self.query_one("#category-picker-options", OptionList)
        if options.option_count:
            options.highlighted = ((options.highlighted or 0) + step) % options.option_count

    def action_cancel(self) -> None:
        self.dismiss(None)

    def on_input_changed(self, event: Input.Changed) -> None:
        self._refresh_options(event.value)

    def on_input_submitted(self, event: Input.Submitted) -> None:
        highlighted = self.query_one("#category-picker-options", OptionList).highlighted
        if highlighted is not None:
            self.dismiss(self._choices[highlighted])

    def on_option_list_option_selected(self, event: OptionList.OptionSelected) -> None:
        self.dismiss(self._choices[event.option_index])

    def _refresh_options(self, typed: str) -> None:
        name = " ".join(typed.split())
        matches = [category for category in self.categories if name.lower() in category.lower()]
        # An exact name wins over longer names that merely contain it.
        matches.sort(key=lambda category: category.lower() != name.lower())
        is_new = bool(name) and name.lower() not in (category.lower() for category in self.categories)
        self._choices = [*matches, name] if is_new else matches

        options = self.query_one("#category-picker-options", OptionList)
        options.clear_options()
        options.add_options(Text(category) for category in matches)
        if is_new:
            options.add_option(Text(f"Add new category: {name}"))
        options.highlighted = 0 if self._choices else None
