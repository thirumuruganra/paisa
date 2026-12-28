from __future__ import annotations

from datetime import date

import pytest

from paisa.db.queries import list_transactions
from paisa.importers.pipeline import import_statements
from paisa.models import ParsedStatement, TransactionInput


class DummyPasswordStore:
    def get_password(self, bank):
        return None

    def set_password(self, bank, password):
        return None


async def test_import_pipeline_skips_duplicate_files(monkeypatch, temp_db_path, tmp_path):
    statements_dir = tmp_path / "statements"
    statements_dir.mkdir()
    pdf_path = statements_dir / "statement.pdf"
    pdf_path.write_bytes(b"fake pdf")

    def fake_parse_statement(path, password=None, debug_pdf=False):
        return ParsedStatement(
            bank="HDFC",
            transactions=[
                TransactionInput(
                    bank="HDFC",
                    date=date(2026, 3, 1),
                    narration="ZOMATO",
                    merchant_name="Zomato",
                    amount=250,
                    type="DEBIT",
                )
            ],
        )

    monkeypatch.setattr("paisa.importers.pipeline.parse_statement", fake_parse_statement)

    first = await import_statements(
        temp_db_path,
        statements_dir,
        password_store=DummyPasswordStore(),
    )
    second = await import_statements(
        temp_db_path,
        statements_dir,
        password_store=DummyPasswordStore(),
    )

    assert first.imported_files == 1
    assert first.imported_transactions == 1
    assert second.imported_files == 0
    assert second.skipped_duplicates == 1
    assert second.imported_transactions == 0


async def test_import_pipeline_reports_why_a_file_failed(monkeypatch, temp_db_path, tmp_path):
    statements_dir = tmp_path / "statements"
    statements_dir.mkdir()
    (statements_dir / "statement.pdf").write_bytes(b"fake pdf")

    def broken_parse_statement(path, password=None, debug_pdf=False):
        raise RuntimeError("disk fell over")

    monkeypatch.setattr("paisa.importers.pipeline.parse_statement", broken_parse_statement)

    result = await import_statements(
        temp_db_path,
        statements_dir,
        password_store=DummyPasswordStore(),
    )

    assert result.imported_files == 0
    assert result.failures[0].reason == "Import failed: RuntimeError: disk fell over"


def _coffee(balance: float | None, narration: str = "ZOMATO COFFEE") -> TransactionInput:
    return TransactionInput(
        bank="HDFC",
        date=date(2026, 3, 1),
        narration=narration,
        merchant_name="Zomato",
        amount=250,
        type="DEBIT",
        running_balance=balance,
    )


@pytest.mark.parametrize(
    ("first", "second", "expected"),
    [
        # Overlap: only the row the first statement lacked is new, even if its text was read differently.
        ([_coffee(750)], [_coffee(750, "ZOMATO COFFEE BLR"), _coffee(500)], 2),
        # Two real, identical purchases in one statement both count, and stay two after an overlap.
        ([_coffee(None), _coffee(None)], [_coffee(None), _coffee(None)], 2),
        ([_coffee(None)], [_coffee(None), _coffee(None)], 2),
        # Without a balance the narration has to match.
        ([_coffee(None)], [_coffee(None, "ZOMATO DINNER")], 2),
    ],
)
async def test_overlapping_statements_import_each_transaction_once(
    monkeypatch, temp_db_path, tmp_path, first, second, expected
):
    (tmp_path / "a.pdf").write_bytes(b"a")
    (tmp_path / "b.pdf").write_bytes(b"b")
    statements = {"a.pdf": first, "b.pdf": second}
    monkeypatch.setattr(
        "paisa.importers.pipeline.parse_statement",
        lambda path, password=None, debug_pdf=False: ParsedStatement("HDFC", statements[path.name]),
    )

    result = await import_statements(temp_db_path, tmp_path, password_store=DummyPasswordStore())

    assert not result.failures
    assert result.imported_files == 2
    assert result.imported_transactions == expected
    assert len(await list_transactions(temp_db_path)) == expected
