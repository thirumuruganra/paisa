from __future__ import annotations

from pathlib import Path

from textual import events
from textual import work
from textual.app import ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, Vertical
from textual.widgets import Button, DataTable, Input, Static

from paisa.categorization import CategorizationService
from paisa.db.queries import ensure_category, list_categories, list_transactions, update_transaction_details
from paisa.models import CategorizationPrompt, CategorizationResolution, LedgerTransaction, TransactionInput
from paisa.tui.common import amount_cell, clip, right, set_status
from paisa.tui.widgets import CategorizationReviewModal, EditTransactionModal, EditTransactionResult


class LedgerView(Vertical, can_focus=True):
    BINDINGS = [
        Binding("slash", "focus_search", "Search", key_display="/"),
        Binding("r", "ai_recategorize_visible", "AI recategorize"),
    ]

    def __init__(self, db_path: Path, **kwargs) -> None:
        super().__init__(classes="screen-view", **kwargs)
        self.db_path = db_path
        self._transactions: list[LedgerTransaction] = []

    def compose(self) -> ComposeResult:
        with Horizontal(id="ledger-toolbar"):
            yield Input(placeholder="Search the ledger (/)", id="ledger-search", compact=True)
            yield Static(id="ledger-count")
            yield Button("Recategorize (r)", id="ledger-ai-recategorize", compact=True)
        yield Static(id="ledger-status", classes="status")
        yield DataTable(id="ledger-table")
        yield Static("No transactions imported yet.", id="ledger-empty", classes="note")

    def on_mount(self) -> None:
        table = self.query_one("#ledger-table", DataTable)
        table.cursor_type = "row"
        table.zebra_stripes = True
        table.add_columns("Date", "Merchant", "Category", right("Amount (Rs)"), "Bank", "Narration")
        set_status(self.query_one("#ledger-status", Static), "")
        self.load_transactions()

    @work(exclusive=True, group="load")
    async def load_transactions(self) -> None:
        transactions = await list_transactions(self.db_path)
        term = self.query_one("#ledger-search", Input).value
        shown = self._visible_transactions(term)
        row = self.query_one("#ledger-table", DataTable).cursor_row
        selected = shown[row].id if row < len(shown) else None  # survive theme and data refreshes
        self._transactions = transactions
        self._apply_filter(term, selected_transaction_id=selected)

    def refresh_view(self) -> None:
        self.load_transactions()

    def focus_default(self) -> None:
        table = self.query_one("#ledger-table", DataTable)
        (table if table.display else self).focus()

    def action_focus_search(self) -> None:
        self.query_one("#ledger-search", Input).focus()

    def on_input_changed(self, event: Input.Changed) -> None:
        if event.input.id == "ledger-search":
            self._apply_filter(event.value)

    def on_input_submitted(self, event: Input.Submitted) -> None:
        if event.input.id == "ledger-search":
            self.focus_default()

    def on_key(self, event: events.Key) -> None:
        search = self.query_one("#ledger-search", Input)
        if event.key == "escape" and search.has_focus:
            self.focus_default()
            event.stop()

    def on_button_pressed(self, event: Button.Pressed) -> None:
        if event.button.id == "ledger-ai-recategorize":
            self.action_ai_recategorize_visible()

    def action_ai_recategorize_visible(self) -> None:
        # Its own group, so a data refresh cannot cancel a half-done batch.
        if not self.query_one("#ledger-ai-recategorize", Button).disabled:
            self.run_worker(self._recategorize_visible_transactions(), group="recategorize")

    async def on_data_table_row_selected(self, event: DataTable.RowSelected) -> None:
        if event.data_table.id != "ledger-table":
            return
        await self._open_edit_modal(event.cursor_row)

    async def _open_edit_modal(self, row_index: int) -> None:
        visible_transactions = self._visible_transactions(self.query_one("#ledger-search", Input).value)
        if not visible_transactions or row_index >= len(visible_transactions):
            return

        transaction = visible_transactions[row_index]
        categories = await list_categories(self.db_path)
        await self.app.push_screen(
            EditTransactionModal(transaction, categories),
            callback=self._handle_edit_result,
        )

    def _handle_edit_result(self, result: EditTransactionResult | None) -> None:
        if result is None:
            return

        self.run_worker(self._apply_edit_result(result), exclusive=True)

    async def _apply_edit_result(self, result: EditTransactionResult) -> None:
        category_id = result.category_id
        if result.new_category_name:
            category_id = await ensure_category(self.db_path, result.new_category_name)

        if category_id is None:
            return

        original_transaction = next(
            (transaction for transaction in self._transactions if transaction.id == result.transaction_id),
            None,
        )

        await update_transaction_details(
            self.db_path,
            transaction_id=result.transaction_id,
            merchant_name=result.merchant_name,
            category_id=category_id,
        )
        if original_transaction is not None:
            await CategorizationService(self.db_path).remember_feedback(
                merchant_name=result.merchant_name,
                narration=original_transaction.narration,
                category_id=category_id,
                transaction_id=result.transaction_id,
            )
        search_term = self.query_one("#ledger-search", Input).value
        self._transactions = await list_transactions(self.db_path)
        self._apply_filter(search_term, selected_transaction_id=result.transaction_id)
        self.app.refresh_data(skip=self)

    async def _recategorize_visible_transactions(self) -> None:
        visible_transactions = self._visible_transactions(self.query_one("#ledger-search", Input).value)
        debit_transactions = [transaction for transaction in visible_transactions if transaction.type == "DEBIT"]
        status = self.query_one("#ledger-status", Static)
        if not debit_transactions:
            set_status(status, "No debits shown. Change the search, then press r.", error=True)
            return

        button = self.query_one("#ledger-ai-recategorize", Button)
        button.disabled = True
        categorizer = CategorizationService(self.db_path)
        total = len(debit_transactions)
        updated_count = 0
        failure = ""
        try:
            for number, transaction in enumerate(debit_transactions, start=1):
                set_status(status, f"Recategorizing {number} of {total}: {transaction.merchant_name}")
                decision = await categorizer.categorize_transaction(
                    self._as_transaction_input(transaction),
                    resolver=self._resolve_categorization_prompt,
                )
                if decision.category_name == transaction.category_name:
                    continue

                await update_transaction_details(
                    self.db_path,
                    transaction_id=transaction.id,
                    merchant_name=transaction.merchant_name,
                    category_id=decision.category_id,
                )
                updated_count += 1
        except Exception as exc:  # model or database: keep the app up and say where it stopped
            failure = f"Stopped at {number} of {total} ({updated_count} changed): {exc}"
        finally:
            button.disabled = False

        self._transactions = await list_transactions(self.db_path)
        self._apply_filter(self.query_one("#ledger-search", Input).value)
        self.app.refresh_data(skip=self)
        if failure:
            set_status(status, failure, error=True)
        elif updated_count == 0:
            set_status(status, f"Checked {total} debits. No category changes.")
        else:
            set_status(status, f"Recategorized {updated_count} of {total} debits. Check them; enter fixes a row.")

    async def _resolve_categorization_prompt(
        self,
        prompt: CategorizationPrompt,
    ) -> CategorizationResolution | None:
        return await self.app.push_screen_wait(CategorizationReviewModal(prompt))

    def _apply_filter(self, term: str, selected_transaction_id: str | None = None) -> None:
        visible = self._visible_transactions(term)

        table = self.query_one("#ledger-table", DataTable)
        table.clear(columns=False)
        selected_row_index = 0
        for transaction in visible:
            if selected_transaction_id is not None and transaction.id == selected_transaction_id:
                selected_row_index = len(table.rows)
            table.add_row(
                transaction.date.isoformat(),
                clip(transaction.merchant_name, 22),
                clip(transaction.category_name, 14),
                amount_cell(table, transaction),
                transaction.bank,
                clip(transaction.narration, 60),
            )

        total = len(self._transactions)
        count = f"{len(visible)} of {total}" if term.strip() else str(total)
        self.query_one("#ledger-count", Static).update(f"{count} transactions")

        empty = self.query_one("#ledger-empty", Static)
        empty.update(
            "No matches. Press / and change the search."
            if self._transactions
            else "No transactions imported yet. Press ctrl+k and run “Import statements”."
        )
        empty.display = not visible
        table.display = bool(visible)
        if visible:
            table.move_cursor(row=selected_row_index, column=0, animate=False, scroll=True)

    def _visible_transactions(self, term: str) -> list[LedgerTransaction]:
        normalized = term.strip().lower()
        if not normalized:
            return self._transactions
        return [
            transaction
            for transaction in self._transactions
            if normalized in transaction.merchant_name.lower()
            or normalized in transaction.narration.lower()
            or normalized in transaction.category_name.lower()
            or normalized in transaction.bank.lower()
        ]

    def _as_transaction_input(self, transaction: LedgerTransaction) -> TransactionInput:
        return TransactionInput(
            id=transaction.id,
            bank=transaction.bank,
            date=transaction.date,
            narration=transaction.narration,
            merchant_name=transaction.merchant_name,
            amount=transaction.amount,
            type=transaction.type,
        )
