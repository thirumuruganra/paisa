from __future__ import annotations

from datetime import date

import httpx
import pytest

from paisa.ai.chat_service import ANSWER_ROW_LIMIT, ChatService, ChatServiceError, _dates_prompt
from paisa.ai.ollama_client import OllamaClient, OllamaRequestError, OllamaUnavailableError
from paisa.ai.sql_guard import SqlGuardError, validate_select_sql
from paisa.db.connection import connect as real_connect
from paisa.db.migrations import initialize_database
from paisa.db.queries import (
    ensure_category,
    get_category_id,
    get_current_balance,
    get_monthly_expenses,
    get_monthly_income,
    insert_imported_statement,
)
from paisa.models import ImportedFile, TransactionInput


class FakeModelClient:
    def __init__(self, responses: list[str]) -> None:
        self.responses = responses
        self.calls: list[list[dict[str, str]]] = []

    async def chat(self, messages, *, model=None, temperature=None):
        self.calls.append(list(messages))
        return self.responses.pop(0)


async def _seed_transactions(temp_db_path) -> None:
    await initialize_database(temp_db_path)
    food_id = await get_category_id(temp_db_path, "Food")

    await insert_imported_statement(
        temp_db_path,
        ImportedFile(file_hash="phase4-hash", filename="phase4.pdf", bank="HDFC"),
        [
            TransactionInput(
                bank="HDFC",
                date=date(2026, 5, 1),
                narration="UPI/P2M/ZOMATO",
                merchant_name="Zomato",
                amount=350.0,
                type="DEBIT",
                category_id=food_id,
            )
        ],
    )


async def test_chat_service_connection_refuses_writes(temp_db_path) -> None:
    await _seed_transactions(temp_db_path)
    service = ChatService(temp_db_path, model_client=FakeModelClient([]))

    # Skips the SQL guard on purpose: this is the layer behind it.
    with pytest.raises(ChatServiceError, match="readonly database"):
        await service._run_query("DELETE FROM transactions")


def test_sql_guard_rejects_non_select_statements() -> None:
    with pytest.raises(SqlGuardError):
        validate_select_sql("DELETE FROM transactions")

    assert validate_select_sql("```sql\nSELECT * FROM transactions;\n```") == "SELECT * FROM transactions"


@pytest.mark.parametrize(
    ("raw", "sql"),
    [
        ("SELECT REPLACE(merchant, 'x', '') FROM ledger", "SELECT REPLACE(merchant, 'x', '') FROM ledger"),
        ("SELECT 1 WHERE 'create; -- it''s' = ''", "SELECT 1 WHERE 'create; -- it''s' = ''"),
        ("Here is the query:\n```sqlite\nSELECT 1;\n```\nIt returns one.", "SELECT 1"),
        ("SQL: SELECT 1", "SELECT 1"),
    ],
)
def test_sql_guard_accepts_reads(raw, sql) -> None:
    assert validate_select_sql(raw) == sql


@pytest.mark.parametrize(
    "raw",
    [
        "SELECT 1; DROP TABLE ledger",
        "SELECT 'a'; DELETE FROM ledger WHERE note = 'b'",
        "SELECT \"'\"; DROP TABLE ledger; SELECT \"'\"",
        "SELECT 1 -- '\n; DROP TABLE ledger --'",
        "WITH a AS (SELECT 1) REPLACE INTO categories SELECT 1, 'x'",
        "WITH a AS (SELECT 1) DELETE FROM transactions",
        "I cannot do that.",
        "",
    ],
)
def test_sql_guard_rejects_everything_else(raw) -> None:
    with pytest.raises(SqlGuardError):
        validate_select_sql(raw)


async def test_chat_service_queries_only_local_sqlite_database(monkeypatch, temp_db_path) -> None:
    await _seed_transactions(temp_db_path)
    seen_paths = []

    def tracked_connect(db_path):
        seen_paths.append(db_path)
        return real_connect(db_path)

    monkeypatch.setattr("paisa.ai.chat_service.connect", tracked_connect)
    model_client = FakeModelClient(
        [
            "SELECT merchant_name, amount FROM transactions ORDER BY date DESC LIMIT 1",
            "Latest debit is Zomato for Rs 350.0.",
        ]
    )

    answer = await ChatService(temp_db_path, model_client=model_client).answer_question("latest debit")

    assert seen_paths == [temp_db_path]
    assert answer.result.columns == ["merchant_name", "amount"]
    assert answer.result.rows == [("Zomato", 350.0)]
    assert "Zomato" in answer.answer


async def test_chat_service_includes_live_categories_and_type_guidance_in_sql_prompt(temp_db_path) -> None:
    await initialize_database(temp_db_path)
    await ensure_category(temp_db_path, "Education")
    model_client = FakeModelClient(
        [
            "SELECT 1 AS total",
            "total is 1.",
        ]
    )

    await ChatService(temp_db_path, model_client=model_client).answer_question("educational expenses")

    system_prompt = model_client.calls[0][0]["content"]
    assert "Available categories:" in system_prompt
    assert "- Education" in system_prompt
    assert f"This month = {date.today():%Y-%m}" in system_prompt


def test_dates_prompt_crosses_the_year() -> None:
    prompt = _dates_prompt(date(2027, 1, 31))

    assert "Today is Sunday 2027-01-31." in prompt
    assert "January = 2027-01, December = 2026-12, " in prompt
    assert "February = 2026-02." in prompt
    assert "last month = 2026-12." in prompt


async def test_ask_ai_views_follow_the_app_definitions(temp_db_path) -> None:
    await initialize_database(temp_db_path)
    categories = {
        "Food": await get_category_id(temp_db_path, "Food"),
        "Investments": await ensure_category(temp_db_path, "Investments"),
        "Income": await get_category_id(temp_db_path, "Income"),
    }
    today = date.today()

    def row(category: str, amount: float, type_: str, balance: float | None, bank: str = "HDFC") -> TransactionInput:
        return TransactionInput(
            bank=bank, date=today, narration=f"UPI/{category}/{amount}", merchant_name=category,
            amount=amount, type=type_, running_balance=balance, category_id=categories[category],
        )

    # Two HDFC rows share the day, so only the row order says which balance is the newest.
    hdfc = [row("Income", 900.0, "CREDIT", 900.0), row("Investments", 300.0, "DEBIT", 600.0), row("Food", 50.0, "DEBIT", 550.0)]
    icici = [row("Income", 70.0, "CREDIT", None, "ICICI"), row("Food", 20.0, "DEBIT", None, "ICICI")]
    for bank, rows in (("HDFC", hdfc), ("ICICI", icici)):
        await insert_imported_statement(temp_db_path, ImportedFile(file_hash=bank, filename=f"{bank}.pdf", bank=bank), rows)

    service = ChatService(temp_db_path, model_client=FakeModelClient([]))

    async def rows_of(sql: str) -> list[tuple[object, ...]]:
        return (await service._run_query(sql)).rows

    spending = await rows_of("SELECT SUM(amount) FROM ledger WHERE kind = 'spending'")
    assert spending == [(await get_monthly_expenses(temp_db_path),)] == [(70.0,)]
    income = await rows_of("SELECT SUM(amount) FROM ledger WHERE kind = 'income'")
    assert income == [(await get_monthly_income(temp_db_path),)] == [(970.0,)]
    assert await rows_of("SELECT bank, balance FROM current_balance ORDER BY bank") == [("HDFC", 550.0), ("ICICI", 50.0)]
    assert await get_current_balance(temp_db_path) == 600.0
    assert await rows_of("SELECT bank, date, balance FROM balances") == [("HDFC", today.isoformat(), 550.0)]


async def test_follow_up_question_gets_the_previous_question_and_sql(temp_db_path) -> None:
    await initialize_database(temp_db_path)
    model_client = FakeModelClient(["SELECT 1 AS n", "One.", "DROP TABLE ledger", "SELECT 2 AS n", "Two."])
    service = ChatService(temp_db_path, model_client=model_client)

    await service.answer_question("food in November")
    with pytest.raises(SqlGuardError):
        await service.answer_question("a question that fails")
    await service.answer_question("and October?")

    assert model_client.calls[3][1:] == [
        {"role": "user", "content": "food in November"},
        {"role": "assistant", "content": "SELECT 1 AS n"},
        {"role": "user", "content": "and October?"},
    ]


@pytest.mark.parametrize(
    ("row_limit", "expected"), [(50, "6 rows."), (5, "First 5 rows; there are more."), (6, "6 rows.")]
)
async def test_long_results_skip_the_model(temp_db_path, row_limit, expected) -> None:
    await initialize_database(temp_db_path)
    model_client = FakeModelClient(["SELECT name FROM categories LIMIT 6", "written by the model"])
    service = ChatService(temp_db_path, model_client=model_client, sql_row_limit=row_limit)

    answer = await service.answer_question("list categories")

    if row_limit == ANSWER_ROW_LIMIT:
        assert answer.answer == "written by the model"
    else:
        assert answer.answer == expected
        assert len(model_client.calls) == 1


async def test_chat_service_surfaces_ollama_unavailable(temp_db_path) -> None:
    class OfflineModel:
        async def chat(self, messages, *, model=None, temperature=None):
            raise OllamaUnavailableError("Ollama unavailable at http://127.0.0.1:11434. Start Ollama locally and retry.")

    with pytest.raises(OllamaUnavailableError):
        await ChatService(temp_db_path, model_client=OfflineModel()).answer_question("balance")


async def test_ollama_client_normalizes_chat_endpoint(monkeypatch) -> None:
    captured: dict[str, object] = {}

    class FakeResponse:
        def raise_for_status(self) -> None:
            return None

        def json(self) -> dict[str, object]:
            return {"message": {"content": "ok"}}

    class FakeAsyncClient:
        def __init__(self, *, base_url: str, timeout: float) -> None:
            captured["base_url"] = base_url
            captured["timeout"] = timeout

        async def __aenter__(self):
            return self

        async def __aexit__(self, exc_type, exc, tb) -> None:
            return None

        async def post(self, path: str, json: dict[str, object]) -> FakeResponse:
            captured["path"] = path
            captured["payload"] = json
            return FakeResponse()

    monkeypatch.setattr("paisa.ai.ollama_client.httpx.AsyncClient", FakeAsyncClient)

    client = OllamaClient(base_url="http://127.0.0.1:11434/api/chat")
    answer = await client.chat([{"role": "user", "content": "ping"}])

    assert answer == "ok"
    assert captured["base_url"] == "http://127.0.0.1:11434"
    assert captured["path"] == "/api/chat"


def test_ollama_client_reads_base_url_from_environment(monkeypatch) -> None:
    monkeypatch.setenv("OLLAMA_BASE_URL", "http://172.26.48.1:11434/api/chat")

    client = OllamaClient()

    assert client.base_url == "http://172.26.48.1:11434"


async def test_ollama_client_surfaces_timeout_as_request_error(monkeypatch) -> None:
    class SlowAsyncClient:
        def __init__(self, *, base_url: str, timeout: float) -> None:
            self.base_url = base_url
            self.timeout = timeout

        async def __aenter__(self):
            return self

        async def __aexit__(self, exc_type, exc, tb) -> None:
            return None

        async def post(self, path: str, json: dict[str, object]):
            raise httpx.ReadTimeout("timed out")

    monkeypatch.setattr("paisa.ai.ollama_client.httpx.AsyncClient", SlowAsyncClient)

    with pytest.raises(OllamaRequestError, match="timed out after 15s"):
        await OllamaClient(base_url="http://172.26.48.1:11434", timeout=15).chat(
            [{"role": "user", "content": "ping"}]
        )