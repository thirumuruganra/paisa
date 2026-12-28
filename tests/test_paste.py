from __future__ import annotations

from datetime import date

import pytest
from textual import events

from paisa.categorization import CategorizationService
from paisa.config import Settings
from paisa.db.migrations import initialize_database
from paisa.db.queries import get_category_id, get_month_sheet, list_transactions
from paisa.importers.pipeline import import_pasted_statement
from paisa.parsers.merchant_cleaner import clean_merchant_name
from paisa.parsers.pasted import find_balance_break, parse_pasted_rows
from paisa.tui.app import PaisaTuiApp
from paisa.tui.widgets import PasteStatementModal

HDFC_HEADER = "Date\tNarration\tChq./Ref.No.\tValue Dt\tWithdrawal Amt.\tDeposit Amt.\tClosing Balance"
HDFC_ROW = (
    "02/05/26\tUPI-ASHA RAO-ASHARAO@OKAXIS-UTIB0000001-111122223333-LUNCH"
    "\t0000111122223333\t02/05/26\t\t130\t2130.5"
)
HDFC_NEXT = "03/05/26\tUPI-SWIGGY-SWIGGY@YBL-YESB0000001-123456789012-ORDER\t000123\t03/05/26\t1,130.5\t\t1,000.00"
ICICI_ROWS = [
    "1\t01/05/2026\t02/05/2026\t\tUPI/ZOMATO/order\t300.00\t0.00\t700.00",
    "2\t03/05/2026\t03/05/2026\t\tUPI/FRIEND/lunch\t0.00\t100.00\t800.00",
    "3\t04/05/2026\t04/05/2026\t\tNEFT RENT\t1,000.50\t\t-200.50",
]


def _facts(text):
    return [(t.bank, t.date, t.type, t.amount, t.running_balance) for t in parse_pasted_rows(text).transactions]


def test_hdfc_rows_with_headers_and_asterisks():
    stars = "\t".join(["********"] * 7)
    footer = "STATEMENT SUMMARY :-\nOpening Balance\tDr Count\tCr Count\n2000.5\t1\t1"
    assert _facts("\r".join([stars, HDFC_HEADER, stars, HDFC_ROW, HDFC_NEXT, stars, footer])) == [
        ("HDFC", date(2026, 5, 2), "CREDIT", 130.0, 2130.5),
        ("HDFC", date(2026, 5, 3), "DEBIT", 1130.5, 1000.0),
    ]


def test_icici_rows_use_the_transaction_date_and_allow_overdraft():
    expected = [
        ("ICICI", date(2026, 5, 2), "DEBIT", 300.0, 700.0),
        ("ICICI", date(2026, 5, 3), "CREDIT", 100.0, 800.0),
        ("ICICI", date(2026, 5, 4), "DEBIT", 1000.5, -200.5),
    ]
    assert _facts("\r\n".join(ICICI_ROWS)) == expected
    assert _facts("\n".join(f"\t{row}" for row in ICICI_ROWS)) == expected  # empty column A copied too
    assert _facts("\n".join(reversed(ICICI_ROWS))) == expected  # newest first
    assert find_balance_break(parse_pasted_rows("\n".join(ICICI_ROWS)).transactions) is None
    missing = parse_pasted_rows("\n".join([ICICI_ROWS[0], ICICI_ROWS[2]])).transactions
    assert find_balance_break(missing) == missing[1]


def test_quoted_cell_with_a_line_break_stays_one_row():
    row = '1\t02/05/2026\t02/05/2026\t\t"UPI/SHOP\nnote"\t10.00\t0.00\t90.00'
    assert parse_pasted_rows(row).transactions[0].narration == "UPI/SHOP note"


@pytest.mark.parametrize(
    ("text", "message"),
    [
        ("hello", "No ICICI or HDFC rows"),
        (HDFC_ROW + "\n" + HDFC_NEXT.replace("1,130.5", "########"), "Row 2: .*Widen that column"),
        (HDFC_ROW.rsplit("\t", 1)[0], "Row 1: does not match"),  # Balance column not copied
        (ICICI_ROWS[0].split("\t", 1)[1], "Row 1: does not match"),  # S No. column not copied
        (HDFC_NEXT.replace("03/05/26\tUPI", "########\tUPI"), "Row 1: does not match"),
        (ICICI_ROWS[0].replace("\t0.00\t", "\t5\t"), "both a withdrawal and a deposit"),
        (HDFC_ROW + "\n" + ICICI_ROWS[0], "one bank at a time"),
    ],
)
def test_unreadable_rows_are_refused_not_dropped(text, message):
    with pytest.raises(ValueError, match=message):
        parse_pasted_rows(text)


@pytest.mark.parametrize(
    ("narration", "merchant"),
    [
        (HDFC_ROW.split("\t")[1], "Asha Rao"),
        ("UPI-D-MART-DMART@YBL-YESB0000001-123456789012-PAY", "D Mart"),
        ("UPI-CORNER SHOP-PAYTM-77@PTYS-YESB0000001-123456789012-UPI", "Corner Shop"),
        ("UPI-NO ID GIVEN", "No Id Given"),
    ],
)
def test_hdfc_upi_narration_keeps_only_the_name(narration, merchant):
    assert clean_merchant_name(narration) == merchant


async def test_hdfc_bank_codes_do_not_spread_one_category(temp_db_path):
    await initialize_database(temp_db_path)
    rows = [
        f"02/05/26\tUPI-{name}-{name.split()[0]}@YBL-YESB0000001-12345678901{i}-PAY\t1\t02/05/26\t10\t\t{100 - i * 10}"
        for i, name in enumerate(["SWIGGY", "NETFLIX COM", "QUILL VENTURES"])
    ]
    await import_pasted_statement(temp_db_path, parse_pasted_rows("\n".join(rows)))
    saved = {t.merchant_name: t.category_name for t in await list_transactions(temp_db_path)}
    assert saved == {"Swiggy": "Food", "Netflix Com": "Entertainment", "Quill Ventures": "Misc"}


async def test_pasting_again_with_more_rows_saves_only_the_new_ones(temp_db_path):
    await initialize_database(temp_db_path)
    assert await import_pasted_statement(temp_db_path, parse_pasted_rows("\n".join(ICICI_ROWS[:2]))) == 2
    assert await import_pasted_statement(temp_db_path, parse_pasted_rows("\n".join(ICICI_ROWS))) == 1
    assert await import_pasted_statement(temp_db_path, parse_pasted_rows("\n".join(ICICI_ROWS))) == 0
    sheet = await get_month_sheet(temp_db_path, "2026-05")
    assert (sheet.opening_balance, sheet.closing_balance, sheet.balances_match) == (1000.0, -200.5, True)


async def test_paste_on_the_month_screen_previews_then_imports(temp_db_path, tmp_path):
    await initialize_database(temp_db_path)
    app = PaisaTuiApp(Settings(db_path=temp_db_path, statements_dir=tmp_path / "statements"))

    async with app.run_test(size=(80, 24)) as pilot:
        await pilot.pause()
        app.post_message(events.Paste("not a statement"))
        await pilot.pause()
        await pilot.pause()
        assert isinstance(app.screen, PasteStatementModal)
        assert app.screen.query_one("#paste-status").has_class("-error")
        assert app.screen.query_one("#paste-import").disabled

        app.post_message(events.Paste(f"{HDFC_HEADER}\r{HDFC_ROW}\r{HDFC_NEXT}"))
        await pilot.pause()
        await pilot.pause()
        preview = str(app.screen.query_one("#paste-preview").render())
        assert "HDFC · 2 transactions · 02 May 2026 to 03 May 2026" in preview
        assert await list_transactions(temp_db_path) == []

        await pilot.press("enter")
        await app.workers.wait_for_complete()
        await pilot.pause()
        assert "May 2026" in str(app.query_one("#month-title").render())
        assert app.query_one("#month-transactions").row_count == 2
        assert app.focused.id == "month-summary"

        # The palette opens the same window from any other screen.
        await pilot.press("4", "ctrl+k")
        await pilot.pause()
        await pilot.press(*"paste", "enter")
        await pilot.pause()
        assert app.active_view == "month"
        assert isinstance(app.screen, PasteStatementModal)
        await pilot.press("enter")  # nothing pasted: closes without importing
        await pilot.pause()
        assert not isinstance(app.screen, PasteStatementModal)


async def test_weak_guesses_stay_uncategorized_and_never_ask_the_model(monkeypatch, temp_db_path):
    async def no_model(self, messages, *, model=None):
        raise AssertionError("import asked Ollama")

    monkeypatch.setattr("paisa.ai.ollama_client.OllamaClient.chat", no_model)
    await initialize_database(temp_db_path)
    food_id = await get_category_id(temp_db_path, "Food")
    service = CategorizationService(temp_db_path)
    await service.remember_feedback("Selvam Kumar", "SELVAM KUMAR", food_id)

    rows = [
        f"{i}\t02/05/2026\t02/05/2026\t\tUPI/{name}\t10.00\t0.00\t{100 - i * 10}.00"
        for i, name in enumerate(["RAMESH KUMAR", "DINESH", "SELVAM KUMAR", "ZOMATO LTD"])
    ]
    await import_pasted_statement(temp_db_path, parse_pasted_rows("\n".join(rows)))
    saved = {t.merchant_name: t.category_name for t in await list_transactions(temp_db_path)}
    # A shared surname or part of a word is not enough; the same merchant or a known brand is.
    assert saved == {"Ramesh Kumar": "Misc", "Dinesh": "Misc", "Selvam Kumar": "Food", "Zomato Ltd": "Food"}
