from __future__ import annotations

import sqlite3
from dataclasses import dataclass
from datetime import date, timedelta
from pathlib import Path

from paisa.ai.ollama_client import OllamaClient
from paisa.ai.sql_guard import validate_select_sql
from paisa.db.connection import connect
from paisa.db.queries import ASK_AI_VIEWS, UNCATEGORIZED, list_categories


ANSWER_ROW_LIMIT = 5  # longer results are shown as a table: the model is slow at retyping them and can misquote


class ChatServiceError(RuntimeError):
    pass


@dataclass(frozen=True)
class QueryResult:
    columns: list[str]
    rows: list[tuple[object, ...]]
    truncated: bool


@dataclass(frozen=True)
class ChatAnswer:
    sql: str
    answer: str
    result: QueryResult


_SCHEMA_PROMPT = f"""
You write one SQLite SELECT query that answers a question about the user's bank transactions.
Return SQL only. No markdown. No commentary.

Tables:
ledger(date 'YYYY-MM-DD', month 'YYYY-MM', bank 'HDFC' or 'ICICI', merchant, note, amount, category, kind) - one row per transaction; note is the raw bank text with UPI notes; amount is always positive; kind is 'spending', 'investment' or 'income'
current_balance(bank, balance) - one row per bank, balance now
balances(bank, date, balance) - closing balance of a bank, only on days with transactions
parsed_files(filename, bank, import_date) - imported statements

Rules:
- Spent, expenses, paid: kind = 'spending'. Received, income: kind = 'income'. Invested: kind = 'investment'.
- Uncategorized means category = '{UNCATEGORIZED}'.
- Current balance: SELECT SUM(balance) FROM current_balance, or one bank's row.
- Past balance of a bank: its newest row in balances with date on or before that day.
- Merchant names vary: use merchant LIKE '%name%'. For an item or note such as medicine or petrol, use note LIKE '%item%'.
- Use a category only if the question names one or a synonym of one.
- Show or list means the matching rows with date, merchant and amount, newest first. How much means one total.
- Monthly average: SUM(amount) / COUNT(DISTINCT month).
- Write literal dates worked out from today's date, not date('now').
- A question may continue the previous one. If it does not, ignore the previous one.
""".strip()

_ANSWER_PROMPT = """
You answer finance questions from Paisa query results.
Keep answers concise. Mention when no rows match.
Use rupee amounts exactly as given. Do not invent data.
""".strip()


def _dates_prompt(today: date) -> str:
    """Spelled out, because small models guess the year and get "last month" wrong."""
    months = [today.replace(day=1)]
    while len(months) < 12:
        months.append((months[-1] - timedelta(days=1)).replace(day=1))
    names = ", ".join(f"{month:%B} = {month:%Y-%m}" for month in months)
    return (
        f"Today is {today:%A} {today:%Y-%m-%d}.\n"
        f"Months: {names}.\n"
        f"This month = {months[0]:%Y-%m}, last month = {months[1]:%Y-%m}."
    )


class ChatService:
    def __init__(
        self,
        db_path: Path,
        *,
        model_client: OllamaClient | None = None,
        sql_row_limit: int = 50,
    ) -> None:
        self.db_path = db_path
        self.model_client = model_client or OllamaClient()
        self.sql_row_limit = sql_row_limit
        self._previous: tuple[str, str] | None = None  # last question and its SQL, for follow-ups

    async def answer_question(self, question: str) -> ChatAnswer:
        normalized_question = " ".join(question.split()).strip()
        if not normalized_question:
            raise ValueError("Question cannot be empty.")

        sql = await self._generate_sql(normalized_question)
        result = await self._run_query(sql)
        self._previous = (normalized_question, sql)
        if len(result.rows) > ANSWER_ROW_LIMIT:
            count = len(result.rows)
            answer = f"First {count} rows; there are more." if result.truncated else f"{count} rows."
        else:
            answer = await self._generate_answer(normalized_question, sql, result)
        return ChatAnswer(sql=sql, answer=answer, result=result)

    async def _generate_sql(self, question: str) -> str:
        messages = [{"role": "system", "content": await self._build_schema_prompt()}]
        if self._previous is not None:
            previous_question, previous_sql = self._previous
            messages.append({"role": "user", "content": previous_question})
            messages.append({"role": "assistant", "content": previous_sql})
        messages.append({"role": "user", "content": question})
        response = await self.model_client.chat(messages, temperature=0)
        return validate_select_sql(response)

    async def _build_schema_prompt(self) -> str:
        try:
            categories = await list_categories(self.db_path)
        except sqlite3.OperationalError:
            categories = []

        sections = [_SCHEMA_PROMPT]
        if categories:
            sections.append("Available categories:\n" + "\n".join(f"- {name}" for _, name in categories))
        sections.append(_dates_prompt(date.today()))
        return "\n\n".join(sections)

    async def _generate_answer(self, question: str, sql: str, result: QueryResult) -> str:
        response = await self.model_client.chat(
            [
                {"role": "system", "content": _ANSWER_PROMPT},
                {
                    "role": "user",
                    "content": (
                        f"Question: {question}\n"
                        f"SQL: {sql}\n"
                        f"Columns: {', '.join(result.columns) if result.columns else '(none)'}\n"
                        f"Rows: {result.rows}\n"
                        f"Truncated: {'yes' if result.truncated else 'no'}"
                    ),
                },
            ],
            temperature=0,
        )
        return response.strip()

    async def _run_query(self, sql: str) -> QueryResult:
        async with connect(self.db_path) as db:
            await db.executescript(ASK_AI_VIEWS)
            # The SQL is model-written: SQLite itself refuses writes, whatever the guard missed.
            await db.execute("PRAGMA query_only = ON")
            try:
                cursor = await db.execute(sql)
                rows = list(await cursor.fetchmany(self.sql_row_limit + 1))
            except sqlite3.Error as exc:
                raise ChatServiceError(f"Could not run the generated query: {exc}") from exc
            columns = [description[0] for description in cursor.description or []]

        truncated = len(rows) > self.sql_row_limit
        limited_rows = rows[: self.sql_row_limit]
        serialized_rows = [tuple(row[column] for column in columns) for row in limited_rows]
        return QueryResult(columns=columns, rows=serialized_rows, truncated=truncated)
