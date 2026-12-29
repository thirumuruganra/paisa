from __future__ import annotations

from datetime import date, timedelta

from textual.containers import VerticalScroll
from textual.widgets import Collapsible, Select, TextArea

from paisa.ai import ChatAnswer, QueryResult
from paisa.ai.ollama_client import OllamaUnavailableError
from paisa.categorization.matcher import CategorizationService
from paisa.config import Settings
from paisa.db.migrations import initialize_database
from paisa.db.queries import ensure_category, get_category_id, insert_imported_statement, list_transactions
from paisa.models import CategorizationDecision, CategorizationPrompt, ImportedFile, ImportFailure, ImportResult, TransactionInput
from paisa.tui.app import INK, LOGO, PAPER, PaisaTuiApp
from paisa.tui.widgets import CategorizationReviewModal

# The app filters on the real "this month", so analytics seeds are relative to today
# and stay correct on the 1st and on the 31st.
THIS_MONTH = date.today().replace(day=1)
LAST_MONTH = (THIS_MONTH - timedelta(days=1)).replace(day=1)


async def _seed_transactions(temp_db_path, month: date = date(2026, 5, 1)) -> None:
    await initialize_database(temp_db_path)
    food_id = await get_category_id(temp_db_path, "Food")
    income_id = await get_category_id(temp_db_path, "Income")

    await insert_imported_statement(
        temp_db_path,
        ImportedFile(file_hash="hash-1", filename="seed.pdf", bank="HDFC"),
        [
            TransactionInput(
                bank="HDFC",
                date=month,
                narration="UPI/P2M/ZOMATO",
                merchant_name="Zomato",
                amount=350.0,
                type="DEBIT",
                category_id=food_id,
            ),
            TransactionInput(
                bank="ICICI",
                date=month,
                narration="SALARY CREDIT",
                merchant_name="Employer",
                amount=50000.0,
                type="CREDIT",
                category_id=income_id,
            ),
        ],
    )


async def _seed_expense_analytics_transactions(temp_db_path) -> None:
    await initialize_database(temp_db_path)
    food_id = await get_category_id(temp_db_path, "Food")
    investment_id = await ensure_category(temp_db_path, "Investments")

    await insert_imported_statement(
        temp_db_path,
        ImportedFile(file_hash="analytics-hdfc", filename="analytics-hdfc.pdf", bank="HDFC"),
        [
            TransactionInput(
                bank="HDFC",
                date=LAST_MONTH,
                narration="UPI/P2M/CAFE",
                merchant_name="Cafe",
                amount=300.0,
                type="DEBIT",
                category_id=food_id,
            ),
            TransactionInput(
                bank="HDFC",
                date=LAST_MONTH,
                narration="SIP",
                merchant_name="Broker H",
                amount=2000.0,
                type="DEBIT",
                category_id=investment_id,
            ),
        ],
    )

    await insert_imported_statement(
        temp_db_path,
        ImportedFile(file_hash="analytics-icici", filename="analytics-icici.pdf", bank="ICICI"),
        [
            TransactionInput(
                bank="ICICI",
                date=THIS_MONTH,
                narration="UPI/P2M/ZOMATO",
                merchant_name="Zomato",
                amount=450.0,
                type="DEBIT",
                category_id=food_id,
            ),
            TransactionInput(
                bank="ICICI",
                date=THIS_MONTH,
                narration="SIP",
                merchant_name="Broker I",
                amount=1500.0,
                type="DEBIT",
                category_id=investment_id,
            ),
        ],
    )


async def test_app_boots_and_shortcuts_switch_views(temp_db_path, tmp_path):
    await initialize_database(temp_db_path)
    app = PaisaTuiApp(Settings(db_path=temp_db_path, statements_dir=tmp_path / "statements"))

    async with app.run_test() as pilot:
        await pilot.pause()
        assert app.active_view == "month"

        await pilot.press("2")
        await pilot.pause()
        assert app.active_view == "overview"
        assert app.query_one("Header") is not None
        assert list(app.query("#sidebar")) == []
        assert app.query_one("#overview-logo").display is True
        assert "888888ba" in str(app.query_one("#overview-logo").render())

        await pilot.press("4")
        await pilot.pause()
        assert app.active_view == "ledger"

        await pilot.press("5")
        await pilot.pause()
        assert app.active_view == "categories"

        await pilot.press("6")
        await pilot.pause()
        assert app.active_view == "ask-ai"


async def test_ai_recategorize_binding_only_available_on_ledger(temp_db_path, tmp_path):
    await _seed_transactions(temp_db_path)
    app = PaisaTuiApp(Settings(db_path=temp_db_path, statements_dir=tmp_path / "statements"))

    async with app.run_test() as pilot:
        await pilot.pause()
        assert "r" not in app.active_bindings

        await pilot.press("4")
        await pilot.pause()
        assert "r" in app.active_bindings

        await pilot.press("3")
        await pilot.pause()
        assert "r" not in app.active_bindings


async def test_overview_view_reports_scrollable_overflow_on_small_viewport(temp_db_path, tmp_path):
    await _seed_transactions(temp_db_path)
    app = PaisaTuiApp(Settings(db_path=temp_db_path, statements_dir=tmp_path / "statements"))

    async with app.run_test(size=(80, 20)) as pilot:
        await pilot.press("2")
        await pilot.pause()
        overview = app.query_one("#view-overview")
        assert overview.max_scroll_y > 0


async def test_overview_recent_transactions_are_visible_when_data_exists(temp_db_path, tmp_path):
    await _seed_transactions(temp_db_path)
    app = PaisaTuiApp(Settings(db_path=temp_db_path, statements_dir=tmp_path / "statements"))

    async with app.run_test(size=(100, 28)) as pilot:
        await pilot.press("2")
        await pilot.pause()
        await pilot.pause()

        table = app.query_one("#overview-recent")
        assert table.row_count == 2
        assert table.display is True
        assert table.size.height > 1
        assert app.query_one("#summary-balance").region.height <= 8
        assert app.query_one("#overview-welcome").display is False


async def test_ledger_rows_load_from_database(temp_db_path, tmp_path):
    await _seed_transactions(temp_db_path)
    app = PaisaTuiApp(Settings(db_path=temp_db_path, statements_dir=tmp_path / "statements"))

    async with app.run_test() as pilot:
        await pilot.press("4")
        await pilot.pause()
        table = app.query_one("#ledger-table")
        assert table.row_count == 2


async def test_ledger_search_filters_without_database_roundtrip(monkeypatch, temp_db_path, tmp_path):
    await _seed_transactions(temp_db_path)

    call_count = 0

    async def tracked_list_transactions(db_path):
        nonlocal call_count
        call_count += 1
        from paisa.db.queries import list_transactions as real_list_transactions

        return await real_list_transactions(db_path)

    monkeypatch.setattr("paisa.tui.screens.ledger.list_transactions", tracked_list_transactions)

    app = PaisaTuiApp(Settings(db_path=temp_db_path, statements_dir=tmp_path / "statements"))

    async with app.run_test() as pilot:
        await pilot.press("4")
        await pilot.pause()
        assert call_count == 1

        search = app.query_one("#ledger-search")
        search.value = "zomato"
        await pilot.pause()

        table = app.query_one("#ledger-table")
        assert table.row_count == 1
        assert call_count == 1


async def test_ledger_edit_persists_transaction_changes(temp_db_path, tmp_path):
    await _seed_transactions(temp_db_path)
    app = PaisaTuiApp(Settings(db_path=temp_db_path, statements_dir=tmp_path / "statements"))

    async with app.run_test() as pilot:
        await pilot.press("4")
        await pilot.pause()

        app.query_one("#ledger-search").value = "zomato"
        await pilot.pause()

        table = app.query_one("#ledger-table")
        table.focus()
        await pilot.press("enter")
        await pilot.pause()

        app.screen.query_one("#edit-merchant").value = "Zomato Gold"
        await pilot.press("enter")
        await pilot.pause()

    transactions = await list_transactions(temp_db_path)
    updated = next(transaction for transaction in transactions if transaction.type == "DEBIT")
    assert updated.merchant_name == "Zomato Gold"
    assert updated.category_name == "Food"


async def test_ledger_edit_escape_discards_changes(temp_db_path, tmp_path):
    await _seed_transactions(temp_db_path)
    app = PaisaTuiApp(Settings(db_path=temp_db_path, statements_dir=tmp_path / "statements"))

    async with app.run_test() as pilot:
        await pilot.press("4")
        await pilot.pause()

        app.query_one("#ledger-search").value = "zomato"
        await pilot.pause()

        table = app.query_one("#ledger-table")
        table.focus()
        await pilot.press("enter")
        await pilot.pause()

        app.screen.query_one("#edit-merchant").value = "Discard Me"
        await pilot.press("escape")
        await pilot.pause()

    transactions = await list_transactions(temp_db_path)
    updated = next(transaction for transaction in transactions if transaction.type == "DEBIT")
    assert updated.merchant_name == "Zomato"


async def test_ledger_search_escape_blurs_search_input(temp_db_path, tmp_path):
    await _seed_transactions(temp_db_path)
    app = PaisaTuiApp(Settings(db_path=temp_db_path, statements_dir=tmp_path / "statements"))

    async with app.run_test() as pilot:
        await pilot.press("4")
        await pilot.pause()

        search = app.query_one("#ledger-search")
        table = app.query_one("#ledger-table")
        search.focus()
        await pilot.pause()

        assert search.has_focus is True
        await pilot.press("escape")
        await pilot.pause()

        assert search.has_focus is False
        assert table.has_focus is True


async def test_ask_ai_handles_ollama_unavailable_gracefully(temp_db_path, tmp_path):
    await initialize_database(temp_db_path)

    class OfflineChatService:
        async def answer_question(self, question: str):
            raise OllamaUnavailableError("Ollama unavailable at http://127.0.0.1:11434. Start Ollama locally and retry.")

    app = PaisaTuiApp(
        Settings(db_path=temp_db_path, statements_dir=tmp_path / "statements"),
        chat_service=OfflineChatService(),
    )

    async with app.run_test() as pilot:
        await pilot.press("6")
        await pilot.pause()

        input_area = app.query_one("#ask-ai-input")
        input_area.load_text("What did I spend this month?")
        await pilot.press("ctrl+enter")
        await pilot.pause()
        await pilot.pause()

        errors = list(app.query(".ask-ai-error"))
        assert len(errors) == 1
        assert "Ollama unavailable" in str(errors[0].render())
        assert "ctrl+j retries" in str(app.query_one("#ask-ai-status").render())


async def test_ask_ai_ctrl_j_sends_message_when_terminal_cannot_distinguish_ctrl_enter(temp_db_path, tmp_path):
    await initialize_database(temp_db_path)

    class OfflineChatService:
        async def answer_question(self, question: str):
            raise OllamaUnavailableError("Ollama unavailable at http://127.0.0.1:11434. Start Ollama locally and retry.")

    app = PaisaTuiApp(
        Settings(db_path=temp_db_path, statements_dir=tmp_path / "statements"),
        chat_service=OfflineChatService(),
    )

    async with app.run_test() as pilot:
        await pilot.press("6")
        await pilot.pause()

        input_area = app.query_one("#ask-ai-input")
        input_area.load_text("Show latest spend")
        await pilot.press("ctrl+j")
        await pilot.pause()
        await pilot.pause()

        errors = list(app.query(".ask-ai-error"))
        assert len(errors) == 1
        assert "Ollama unavailable" in str(errors[0].render())
        assert "ctrl+j retries" in str(app.query_one("#ask-ai-status").render())


async def test_ask_ai_escape_blurs_textarea(temp_db_path, tmp_path):
    await initialize_database(temp_db_path)
    app = PaisaTuiApp(Settings(db_path=temp_db_path, statements_dir=tmp_path / "statements"))

    async with app.run_test() as pilot:
        await pilot.press("6")
        await pilot.pause()

        input_area = app.query_one("#ask-ai-input")
        send_button = app.query_one("#ask-ai-send")
        input_area.focus()
        await pilot.pause()

        assert input_area.has_focus is True
        await pilot.press("escape")
        await pilot.pause()

        assert input_area.has_focus is False
        assert send_button.has_focus is True


async def test_ask_ai_shows_long_results_as_a_table(temp_db_path, tmp_path):
    await initialize_database(temp_db_path)
    rows = [("[b]Zomato", 1234.5, 2, None)] * 6

    class TableChatService:
        async def answer_question(self, question: str):
            return ChatAnswer("SELECT 1", "6 rows.", QueryResult(["merchant", "SUM([amount])", "n", "note"], rows, False))

    app = PaisaTuiApp(
        Settings(db_path=temp_db_path, statements_dir=tmp_path / "statements"),
        chat_service=TableChatService(),
    )

    async with app.run_test() as pilot:
        await pilot.press("6")
        await pilot.pause()
        app.query_one("#ask-ai-input").load_text("list")
        await pilot.press("ctrl+j")
        await pilot.pause()
        await pilot.pause()

        table = app.query_one(".ask-ai-table")
        assert table.row_count == 6
        assert [str(column.label) for column in table.ordered_columns][1] == "SUM([amount])"
        assert str(table.get_row_at(0)[1]) == "1,234.50"
        assert table.size.height >= 7
        assert "[b]Zomato" in "".join(segment.text for segment in table.render_line(1))


async def test_ask_ai_conversation_scrolls_above_anchored_input(temp_db_path, tmp_path):
    await initialize_database(temp_db_path)

    class LongChatService:
        async def answer_question(self, question: str):
            return ChatAnswer(sql="SELECT 1", answer="line\n" * 40, result=QueryResult(["n"], [(1,)], False))

    app = PaisaTuiApp(
        Settings(db_path=temp_db_path, statements_dir=tmp_path / "statements"),
        chat_service=LongChatService(),
    )

    async with app.run_test(size=(80, 24)) as pilot:
        await pilot.press("6")
        await pilot.pause()
        composer = app.query_one("#ask-ai-input", TextArea)
        before = composer.region.y
        composer.load_text("long one")
        await pilot.press("ctrl+j")
        await pilot.pause()
        await pilot.pause()

        messages = app.query_one("#ask-ai-messages", VerticalScroll)
        assert messages.max_scroll_y > 0
        assert messages.region.bottom <= composer.region.y == before
        assert composer.has_focus
        sql = app.query_one(".ask-ai-sql", Collapsible)
        assert sql.collapsed
        assert str(sql.title) == "SQL (1 row)"


async def test_command_palette_actions_route_correctly(temp_db_path, tmp_path):
    await _seed_transactions(temp_db_path)
    app = PaisaTuiApp(Settings(db_path=temp_db_path, statements_dir=tmp_path / "statements"))

    async with app.run_test() as pilot:
        await pilot.press("ctrl+k")
        await pilot.pause()

        palette_input = app.screen.query_one("#command-palette-input")
        palette_input.value = "ask ai"
        await pilot.pause()
        await pilot.press("enter")
        await pilot.pause()

        assert app.active_view == "ask-ai"

        await pilot.press("ctrl+k")
        await pilot.pause()

        palette_input = app.screen.query_one("#command-palette-input")
        palette_input.value = "zomato"
        await pilot.pause()
        await pilot.press("enter")
        await pilot.pause()

        assert app.active_view == "ledger"
        assert app.query_one("#ledger-search").value == "zomato"


async def test_ledger_edit_can_create_category_inline(temp_db_path, tmp_path):
    await _seed_transactions(temp_db_path)
    app = PaisaTuiApp(Settings(db_path=temp_db_path, statements_dir=tmp_path / "statements"))

    async with app.run_test() as pilot:
        await pilot.press("4")
        await pilot.pause()

        app.query_one("#ledger-search").value = "zomato"
        await pilot.pause()

        table = app.query_one("#ledger-table")
        table.focus()
        await pilot.press("enter")
        await pilot.pause()

        app.screen.query_one("#edit-new-category").value = "Dining Out"
        await pilot.click("#edit-save")
        await pilot.pause()

    transactions = await list_transactions(temp_db_path)
    updated = next(transaction for transaction in transactions if transaction.type == "DEBIT")
    assert updated.category_name == "Dining Out"
    assert await get_category_id(temp_db_path, "Dining Out") > 0

    decision = await CategorizationService(temp_db_path, similarity_threshold=0.9).categorize_transaction(
        TransactionInput(
            bank="HDFC",
            date=date(2026, 5, 3),
            narration="UPI/P2M/ZOMATO GOLD",
            merchant_name="Zomato Gold",
            amount=420.0,
            type="DEBIT",
        )
    )
    assert decision.category_name == "Dining Out"


async def test_ledger_edit_keeps_selected_row_after_category_change(temp_db_path, tmp_path):
    await initialize_database(temp_db_path)
    misc_id = await get_category_id(temp_db_path, "Misc")
    travel_id = await get_category_id(temp_db_path, "Travel")

    await insert_imported_statement(
        temp_db_path,
        ImportedFile(file_hash="hash-keep-row", filename="keep-row.pdf", bank="HDFC"),
        [
            TransactionInput(
                bank="HDFC",
                date=date(2026, 5, 5),
                narration="UPI/P2M/ALPHA STORE",
                merchant_name="Alpha Store",
                amount=120.0,
                type="DEBIT",
                category_id=misc_id,
            ),
            TransactionInput(
                bank="HDFC",
                date=date(2026, 5, 4),
                narration="UPI/P2M/CAFE CENTRAL",
                merchant_name="Cafe Central",
                amount=240.0,
                type="DEBIT",
                category_id=misc_id,
            ),
            TransactionInput(
                bank="HDFC",
                date=date(2026, 5, 3),
                narration="UPI/P2M/GAMMA MART",
                merchant_name="Gamma Mart",
                amount=360.0,
                type="DEBIT",
                category_id=misc_id,
            ),
        ],
    )

    app = PaisaTuiApp(Settings(db_path=temp_db_path, statements_dir=tmp_path / "statements"))

    async with app.run_test() as pilot:
        await pilot.press("4")
        await pilot.pause()

        table = app.query_one("#ledger-table")
        table.focus()
        table.move_cursor(row=1)
        await pilot.pause()

        await pilot.press("enter")
        await pilot.pause()

        app.screen.query_one("#edit-category-select").value = travel_id
        await pilot.click("#edit-save")
        await pilot.pause()

        assert table.cursor_row == 1
        assert table.get_row_at(1)[1] == "Cafe Central"


async def test_categories_screen_can_add_category(temp_db_path, tmp_path):
    await initialize_database(temp_db_path)
    app = PaisaTuiApp(Settings(db_path=temp_db_path, statements_dir=tmp_path / "statements"))

    async with app.run_test() as pilot:
        await pilot.press("5")
        await pilot.pause()

        app.query_one("#categories-name").value = "Learning"
        await pilot.click("#categories-add")
        await pilot.pause()

        assert app.query_one("#categories-table").row_count >= 1

    assert await get_category_id(temp_db_path, "Learning") > 0


async def test_ledger_ai_recategorizes_visible_misc_debits(monkeypatch, temp_db_path, tmp_path):
    await initialize_database(temp_db_path)
    misc_id = await get_category_id(temp_db_path, "Misc")
    food_id = await get_category_id(temp_db_path, "Food")

    await insert_imported_statement(
        temp_db_path,
        ImportedFile(file_hash="hash-2", filename="misc.pdf", bank="HDFC"),
        [
            TransactionInput(
                bank="HDFC",
                date=date(2026, 5, 3),
                narration="UPI/P2M/ZOMATO GOLD",
                merchant_name="Zomato Gold",
                amount=420.0,
                type="DEBIT",
                category_id=misc_id,
            ),
            TransactionInput(
                bank="ICICI",
                date=date(2026, 5, 4),
                narration="SALARY CREDIT",
                merchant_name="Employer",
                amount=50000.0,
                type="CREDIT",
                category_id=await get_category_id(temp_db_path, "Income"),
            ),
        ],
    )

    async def fake_categorize_transaction(self, transaction, resolver=None):
        return CategorizationDecision(
            category_id=food_id,
            category_name="Food",
            confidence=0.95,
            source="merchant-example",
        )

    monkeypatch.setattr(
        "paisa.tui.screens.ledger.CategorizationService.categorize_transaction",
        fake_categorize_transaction,
    )

    app = PaisaTuiApp(Settings(db_path=temp_db_path, statements_dir=tmp_path / "statements"))

    async with app.run_test() as pilot:
        await pilot.press("4")
        await pilot.pause()

        app.query_one("#ledger-search").value = "misc"
        await pilot.pause()

        app.query_one("#view-ledger").action_ai_recategorize_visible()
        await pilot.pause()

    transactions = await list_transactions(temp_db_path)
    updated = next(transaction for transaction in transactions if transaction.merchant_name == "Zomato Gold")
    assert updated.category_name == "Food"


async def test_empty_states_show_polished_copy(temp_db_path, tmp_path):
    await initialize_database(temp_db_path)
    app = PaisaTuiApp(Settings(db_path=temp_db_path, statements_dir=tmp_path / "statements"))

    async with app.run_test() as pilot:
        await pilot.pause()
        assert "Import PDFs" in str(app.query_one("#overview-empty").render())

        await pilot.press("3")
        await pilot.pause()
        assert "No expense transactions yet" in str(app.query_one("#expenses-empty").render())
        assert app.query_one("#expenses-category-chart").display is False


async def test_phase_three_charts_render_when_transactions_exist(temp_db_path, tmp_path):
    await _seed_transactions(temp_db_path, month=THIS_MONTH)
    app = PaisaTuiApp(Settings(db_path=temp_db_path, statements_dir=tmp_path / "statements"))

    async with app.run_test() as pilot:
        await pilot.pause()

        overview_chart = app.query_one("#overview-balance-chart")
        assert overview_chart.display is True
        assert app.query_one("#overview-chart-empty").display is False

        await pilot.press("3")
        await pilot.pause()

        expenses_chart = app.query_one("#expenses-category-chart")
        assert expenses_chart.display is True
        assert app.query_one("#expenses-empty").display is False
        assert app.query_one("#expenses-status").region.width > 72
        assert app.query_one("#expenses-status").styles.text_wrap == "nowrap"
        assert app.query_one("#expenses-status").styles.text_overflow == "ellipsis"
        assert "Rs 350.00 spent · 1 debit · 1 category" in str(app.query_one("#expenses-status").render())
        assert expenses_chart.get_row_at(0)[0] == "Food"
        assert str(expenses_chart.get_row_at(0)[2]) == "100%"


async def test_expenses_filters_refresh_status_and_investments(temp_db_path, tmp_path):
    await _seed_expense_analytics_transactions(temp_db_path)
    app = PaisaTuiApp(Settings(db_path=temp_db_path, statements_dir=tmp_path / "statements"))

    async with app.run_test() as pilot:
        await pilot.press("3")
        await pilot.pause()

        def selected(name):
            return app.query_one(f"#expenses-{name}", Select).value

        def status():
            return str(app.query_one("#expenses-status").render())

        assert (selected("timeframe"), selected("bank"), selected("grouping")) == ("this_month", "all", "category")
        assert "Rs 450.00 spent · 1 debit" in status()
        assert app.query_one("#expenses-category-chart").display is True
        assert app.query_one("#expenses-investments-chart").display is True

        await pilot.press("b")
        await pilot.pause()

        assert selected("bank") == "HDFC"
        assert app.query_one("#expenses-category-chart").display is False
        assert app.query_one("#expenses-empty").display is True
        assert "no non-investment expense transactions" in status().lower()
        assert app.query_one("#expenses-investments-chart").display is False
        assert app.query_one("#expenses-investments-empty").display is True

        await pilot.press("m")
        await pilot.pause()

        assert selected("timeframe") == "last_3_months"
        assert app.query_one("#expenses-category-chart").display is True
        assert app.query_one("#expenses-empty").display is False
        assert app.query_one("#expenses-investments-chart").display is True
        assert app.query_one("#expenses-investments-empty").display is False
        assert "Rs 300.00 spent" in status()

        await pilot.press("g")
        await pilot.pause()

        assert selected("grouping") == "bank"
        assert app.query_one("#expenses-category-chart").get_row_at(0)[0] == "HDFC"
        assert app.query_one("#expenses-empty").display is False


async def test_theme_key_toggles_between_ink_and_paper(temp_db_path, tmp_path):
    await _seed_transactions(temp_db_path)
    app = PaisaTuiApp(Settings(db_path=temp_db_path, statements_dir=tmp_path / "statements"))

    async with app.run_test() as pilot:
        await pilot.pause()
        assert app.theme == INK.name
        await pilot.press("t")
        await pilot.pause()
        assert app.theme == PAPER.name
        table = app.query_one("#overview-recent")
        credit = next(row[3] for row in map(table.get_row_at, range(table.row_count)) if str(row[3]).startswith("+"))
        assert str(credit.style).lower() == PAPER.success.lower()
        await pilot.press("t")
        await pilot.pause()
        assert app.theme == INK.name


async def test_command_palette_shows_line_breaks_and_reaches_categories(temp_db_path, tmp_path):
    await initialize_database(temp_db_path)
    app = PaisaTuiApp(Settings(db_path=temp_db_path, statements_dir=tmp_path / "statements"))

    async with app.run_test() as pilot:
        await pilot.press("ctrl+k")
        await pilot.pause()
        prompt = app.screen.query_one("#command-palette-options").get_option_at_index(0).prompt
        assert "\n" in str(prompt) and "\\n" not in str(prompt)

        app.screen.query_one("#command-palette-input").value = "jump to"
        await pilot.press("down", "down", "down", "down", "enter")
        await pilot.pause()

        assert app.active_view == "categories"
        assert app.query_one("#categories-table").has_focus


async def test_focus_follows_the_active_view(temp_db_path, tmp_path):
    await _seed_transactions(temp_db_path)
    app = PaisaTuiApp(Settings(db_path=temp_db_path, statements_dir=tmp_path / "statements"))

    async with app.run_test() as pilot:
        await pilot.pause()
        assert app.focused.id == "month-summary"
        for key, focused in (
            ("2", "view-overview"),
            ("3", "view-expenses"),
            ("4", "ledger-table"),
            ("5", "categories-table"),
            ("6", "ask-ai-input"),
        ):
            await pilot.press(key)
            await pilot.pause()
            assert app.focused.id == focused
            if key == "6":
                await pilot.press("1", "escape")
                assert app.query_one("#ask-ai-input", TextArea).text == "1"

        await pilot.press("4", "slash", "4", "t")
        await pilot.pause()
        assert app.active_view == "ledger"
        assert app.query_one("#ledger-search").value == "4t"

        await pilot.click("#tab-categories")
        await pilot.pause()
        assert app.active_view == "categories"
        assert app.focused.id == "categories-table"

        await pilot.press("4")
        app.query_one("#ledger-search").value = ""
        await pilot.pause()
        table = app.query_one("#ledger-table")
        table.move_cursor(row=1)
        await pilot.press("t")
        await pilot.pause()
        await pilot.pause()
        assert table.cursor_row == 1


async def test_status_errors_use_theme_classes_not_fixed_colours(temp_db_path, tmp_path):
    await initialize_database(temp_db_path)
    app = PaisaTuiApp(Settings(db_path=temp_db_path, statements_dir=tmp_path / "statements"))

    async with app.run_test() as pilot:
        await pilot.press("5")
        await pilot.pause()
        await pilot.click("#categories-add")
        await pilot.pause()

        status = app.query_one("#categories-status")
        assert status.has_class("-error")
        assert not status.styles.inline.has_rule("color")


async def test_manual_import_shows_progress_and_names_failed_files(monkeypatch, temp_db_path, tmp_path):
    await initialize_database(temp_db_path)
    app = PaisaTuiApp(Settings(db_path=temp_db_path, statements_dir=tmp_path / "statements"))
    seen = []

    async def fake_import(**kwargs):
        seen.append(app.sub_title)
        return ImportResult(failures=[ImportFailure("nov[1].pdf", "PDF password is required or invalid")])

    monkeypatch.setattr("paisa.tui.app.import_statements", fake_import)

    async with app.run_test() as pilot:
        await app.run_manual_import().wait()
        await pilot.pause()

        assert seen == ["Importing statements…"]
        assert app.sub_title != "Importing statements…"
        messages = [notification.message for notification in app._notifications]
        assert any("nov[1].pdf: PDF password is required or invalid" in message for message in messages)


async def test_review_modal_confirm_without_choice_asks_for_one(temp_db_path, tmp_path):
    await initialize_database(temp_db_path)
    app = PaisaTuiApp(Settings(db_path=temp_db_path, statements_dir=tmp_path / "statements"))
    prompt = CategorizationPrompt("id", "Shop", "UPI/SHOP", 0.2, None, None, [(1, "Food")])

    async with app.run_test() as pilot:
        app.push_screen(CategorizationReviewModal(prompt))
        await pilot.pause()
        await pilot.click("#categorization-review-confirm")
        await pilot.pause()

        assert isinstance(app.screen, CategorizationReviewModal)
        assert "Pick a category" in str(app.screen.query_one("#categorization-review-error").render())


def test_logo_contains_ascii_art():
    assert "888888ba" in LOGO


async def test_header_clock_is_the_stock_local_time_clock(temp_db_path, tmp_path):
    await initialize_database(temp_db_path)
    app = PaisaTuiApp(Settings(db_path=temp_db_path, statements_dir=tmp_path / "statements"))

    async with app.run_test() as pilot:
        await pilot.pause()
        assert "render" not in vars(app.query_one("HeaderClock"))
