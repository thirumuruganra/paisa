from __future__ import annotations

from datetime import date

from paisa.config import Settings
from paisa.db.migrations import initialize_database
from paisa.db.queries import get_category_id, get_merchant_rule, get_month_sheet, insert_imported_statement, list_months
from paisa.models import ImportedFile, TransactionInput
from paisa.tui.app import PaisaTuiApp
from paisa.tui.widgets import CategoryPickerModal


async def _seed(db_path, rows, bank="ICICI", file_hash="h1") -> None:
    """rows: (day, merchant, signed amount, printed balance, category name or None)"""
    await initialize_database(db_path)
    await insert_imported_statement(
        db_path,
        ImportedFile(file_hash=file_hash, filename=f"{file_hash}.pdf", bank=bank),
        [
            TransactionInput(
                bank=bank,
                date=day,
                narration=f"UPI/{merchant}",
                merchant_name=merchant,
                amount=abs(amount),
                type="DEBIT" if amount < 0 else "CREDIT",
                running_balance=balance,
                category_id=None if category is None else await get_category_id(db_path, category),
            )
            for day, merchant, amount, balance, category in rows
        ],
    )


# Opening balance 1,000. Lunch 300, a friend pays back 100, two rows still in Misc.
MAY = [
    (date(2026, 5, 1), "Cafe", -300.0, 700.0, "Food"),
    (date(2026, 5, 2), "Friend", 100.0, 800.0, "Food"),
    (date(2026, 5, 3), "Mystery Shop", -50.1, 749.9, None),
    (date(2026, 5, 4), "Cashback", 20.2, 770.1, None),
]


async def test_month_sheet_nets_refunds_and_reports_the_unreconciled_gap(temp_db_path):
    await _seed(temp_db_path, [(date(2026, 4, 30), "Old", -5.0, 1000.0, "Food"), *MAY])

    assert await list_months(temp_db_path) == ["2026-04", "2026-05"]
    sheet = await get_month_sheet(temp_db_path, "2026-05")

    assert (sheet.opening_balance, sheet.closing_balance) == (1000.0, 770.1)
    assert (sheet.total.spent, sheet.total.received, sheet.net_spent) == (350.1, 120.2, 229.9)
    assert [(c.name, c.spent, c.received, c.net) for c in sheet.categories] == [("Food", 300.0, 100.0, 200.0)]
    assert (sheet.uncategorized_count, sheet.uncategorized.net, sheet.gap) == (2, 29.9, 29.9)
    assert sheet.balances_match


async def test_month_sheet_flags_a_missing_row(temp_db_path):
    await _seed(temp_db_path, [MAY[0], MAY[3]])
    sheet = await get_month_sheet(temp_db_path, "2026-05")
    assert not sheet.balances_match
    assert sheet.gap != 0


async def test_month_sheet_adds_banks_and_survives_unprinted_balances(temp_db_path):
    await _seed(temp_db_path, [(d, m, a, None if m in ("Cafe", "Cashback") else b, c) for d, m, a, b, c in MAY])
    sheet = await get_month_sheet(temp_db_path, "2026-05")
    assert (sheet.opening_balance, sheet.closing_balance, sheet.balances_match) == (1000.0, 770.1, True)

    await _seed(temp_db_path, [(date(2026, 5, 9), "Rent", -10.0, 90.0, "Rent")], bank="HDFC", file_hash="h2")
    sheet = await get_month_sheet(temp_db_path, "2026-05")
    assert (sheet.opening_balance, sheet.closing_balance, sheet.balances_match) == (1100.0, 860.1, True)

    await _seed(temp_db_path, [(date(2026, 6, 1), "Cafe", -10.0, None, "Food")], file_hash="h3")
    sheet = await get_month_sheet(temp_db_path, "2026-06")
    assert (sheet.opening_balance, sheet.net_spent, sheet.gap) == (None, 10.0, 0.0)


async def test_month_screen_sorts_a_month_down_to_zero(temp_db_path, tmp_path):
    await _seed(temp_db_path, [(date(2026, 4, 30), "Old", -5.0, 1000.0, "Food"), *MAY])
    app = PaisaTuiApp(Settings(db_path=temp_db_path, statements_dir=tmp_path / "statements"))

    async with app.run_test(size=(100, 30)) as pilot:
        await pilot.pause()
        reconcile = app.query_one("#month-reconcile")
        table = app.query_one("#month-transactions")
        assert "May 2026" in str(app.query_one("#month-title").render())
        assert "29.90" in str(reconcile.render()) and not reconcile.has_class("-done")

        # A lower-case match picks the existing category instead of adding a twin.
        await pilot.press("u", "enter")
        await pilot.pause()
        assert isinstance(app.screen, CategoryPickerModal)
        await pilot.press(*"shopping", "enter")
        await app.workers.wait_for_complete()
        await pilot.pause()
        assert table.get_row_at(2)[2] == "Shopping"

        # The cursor is already on the next uncategorized row; a new name creates the category.
        assert table.cursor_row == 3
        await pilot.press("enter")
        await pilot.pause()
        await pilot.press(*"Interest", "enter")
        await app.workers.wait_for_complete()
        await pilot.pause()
        assert reconcile.has_class("-done")
        assert "Interest" in [str(row[0]) for row in map(app.query_one("#month-summary").get_row_at, range(5))]

        await pilot.press("p", "p")
        await pilot.pause()
        assert "April 2026" in str(app.query_one("#month-title").render())
        await pilot.press("n", "s")
        await pilot.pause()
        assert "May 2026" in str(app.query_one("#month-title").render())
        assert app.focused.id == "month-summary"

    assert (await get_merchant_rule(temp_db_path, "mystery shop"))[1] == "Shopping"


async def test_month_screen_picker_escape_and_empty_database(temp_db_path, tmp_path):
    await initialize_database(temp_db_path)
    app = PaisaTuiApp(Settings(db_path=temp_db_path, statements_dir=tmp_path / "statements"))
    async with app.run_test() as pilot:
        await pilot.pause()
        assert app.query_one("#month-empty").display is True
        assert app.query_one("#month-sheets").display is False
        await pilot.press("n", "p", "u", "s")  # nothing to act on, nothing to crash

        await _seed(temp_db_path, MAY)
        app.refresh_data()
        await app.workers.wait_for_complete()
        await pilot.pause()
        # The gap must be readable in a stock 80-column terminal, so nothing may clip it.
        reconcile = app.query_one("#month-reconcile")
        assert app.query_one("#month-checks").region.contains_region(reconcile.region)
        assert reconcile.region.height == 2
        await pilot.press("u", "enter")
        await pilot.pause()
        await pilot.press(*"zzz", "escape")
        await app.workers.wait_for_complete()
        assert (await get_month_sheet(temp_db_path, "2026-05")).uncategorized_count == 2
