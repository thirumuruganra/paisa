from __future__ import annotations

from collections import Counter
from datetime import date, timedelta
from pathlib import Path

import aiosqlite

from paisa.db.connection import connect
from paisa.models import (
    CategoryExample,
    CategoryNet,
    ExpenseBankFilter,
    ExpenseGrouping,
    ExpenseTimeframe,
    CategorySummary,
    DailyBalancePoint,
    DashboardSnapshot,
    ExpenseSnapshot,
    ImportedFile,
    LedgerTransaction,
    MonthlyTotal,
    MonthSheet,
    SpendBreakdown,
    TransactionInput,
)


UNCATEGORIZED = "Misc"  # imports fall back to it, so it means "still needs a category"

_IS_INVESTMENT = "LOWER(c.name) LIKE 'invest%'"
_IS_SPENDING = f"(c.id IS NULL OR NOT ({_IS_INVESTMENT}))"

_BANK_BALANCES = """
    SELECT
        banks.bank,
        COALESCE(
            (
                SELECT latest.running_balance
                FROM transactions AS latest
                WHERE latest.bank = banks.bank AND latest.running_balance IS NOT NULL
                ORDER BY latest.date DESC, latest.created_at DESC, latest.rowid DESC
                LIMIT 1
            ),
            (
                SELECT COALESCE(SUM(
                    CASE fallback.type
                        WHEN 'CREDIT' THEN fallback.amount
                        ELSE -fallback.amount
                    END
                ), 0)
                FROM transactions AS fallback
                WHERE fallback.bank = banks.bank
            )
        ) AS balance
    FROM (
        SELECT DISTINCT bank
        FROM transactions
    ) AS banks
"""

# What Ask AI queries instead of the tables, so a small model cannot get joins or the app's
# definitions of spending and balance wrong. Temporary: they live only in its connection.
ASK_AI_VIEWS = f"""
    CREATE TEMP VIEW ledger AS
    SELECT
        t.date,
        substr(t.date, 1, 7) AS month,
        t.bank,
        t.merchant_name AS merchant,
        t.narration AS note,
        t.amount,
        c.name AS category,
        CASE
            WHEN t.type = 'CREDIT' THEN 'income'
            WHEN {_IS_INVESTMENT} THEN 'investment'
            ELSE 'spending'
        END AS kind
    FROM transactions AS t
    JOIN categories AS c ON c.id = t.category_id;

    CREATE TEMP VIEW current_balance AS {_BANK_BALANCES};

    CREATE TEMP VIEW balances AS
    SELECT bank, date, running_balance AS balance
    FROM (
        SELECT
            bank,
            date,
            running_balance,
            ROW_NUMBER() OVER (PARTITION BY bank, date ORDER BY created_at DESC, rowid DESC) AS newest
        FROM transactions
        WHERE running_balance IS NOT NULL
    )
    WHERE newest = 1;
"""


def _month_start(day: date) -> date:
    return day.replace(day=1)


def _subtract_months(day: date, months: int) -> date:
    year = day.year
    month = day.month - months
    while month <= 0:
        month += 12
        year -= 1
    return day.replace(year=year, month=month)


def _timeframe_start(
    timeframe: ExpenseTimeframe,
    current_day: date,
) -> date | None:
    if timeframe == "all_time":
        return None
    if timeframe == "this_month":
        return _month_start(current_day)
    if timeframe == "last_3_months":
        # Month start first: day 29-31 may not exist in the earlier month.
        return _subtract_months(_month_start(current_day), 2)
    if timeframe == "this_year":
        return current_day.replace(month=1, day=1)
    raise ValueError(f"Unsupported expense timeframe: {timeframe}")


def _build_debit_filter_clause(
    *,
    investments: bool,
    timeframe: ExpenseTimeframe,
    bank: ExpenseBankFilter,
    current_day: date | None,
) -> tuple[str, tuple[object, ...]]:
    filters = ["t.type = 'DEBIT'", _IS_INVESTMENT if investments else _IS_SPENDING]
    params: list[object] = []

    if bank != "all":
        filters.append("t.bank = ?")
        params.append(bank)

    start_day = _timeframe_start(timeframe, current_day or date.today())
    if start_day is not None:
        filters.append("t.date >= ?")
        params.append(start_day.isoformat())

    return " AND ".join(filters), tuple(params)


async def _fetch_total(db_path: Path, sql: str, params: tuple[object, ...] = ()) -> float:
    """Run an aggregate query that always yields exactly one value."""
    async with connect(db_path) as db:
        ((value,),) = await db.execute_fetchall(sql, params)
    return float(value)


async def get_category_id(db_path: Path, name: str) -> int:
    async with connect(db_path) as db:
        cursor = await db.execute("SELECT id FROM categories WHERE name = ?", (name,))
        row = await cursor.fetchone()
        if row is None:
            raise LookupError(f"Category not found: {name}")
        return int(row["id"])


async def get_category_name(db_path: Path, category_id: int) -> str:
    async with connect(db_path) as db:
        cursor = await db.execute("SELECT name FROM categories WHERE id = ?", (category_id,))
        row = await cursor.fetchone()
        if row is None:
            raise LookupError(f"Category not found: {category_id}")
        return str(row["name"])


async def is_file_parsed(db_path: Path, file_hash: str) -> bool:
    async with connect(db_path) as db:
        cursor = await db.execute(
            "SELECT 1 FROM parsed_files WHERE file_hash = ? LIMIT 1",
            (file_hash,),
        )
        return await cursor.fetchone() is not None


def _overlap_key(
    bank: str, day: str, type_: str, amount: float, balance: float | None, narration: str
) -> tuple[object, ...]:
    # Narration can be read differently in another PDF, so it only counts when there is no balance.
    return (bank, day, type_, amount, balance, narration if balance is None else None)


async def drop_already_imported(
    db_path: Path, transactions: list[TransactionInput]
) -> list[TransactionInput]:
    """Remove rows an overlapping statement already saved.

    Matches are counted, not just looked up, so identical purchases within one statement all survive.
    """
    # ponytail: two accounts at one bank are indistinguishable; add an account column if that matters
    if not transactions:
        return []
    days = [transaction.date.isoformat() for transaction in transactions]
    async with connect(db_path) as db:
        rows = await db.execute_fetchall(
            """
            SELECT bank, date, type, amount, running_balance, narration
            FROM transactions
            WHERE date BETWEEN ? AND ?
            """,
            (min(days), max(days)),
        )
    saved = Counter(_overlap_key(*row) for row in rows)

    new: list[TransactionInput] = []
    for t in transactions:
        key = _overlap_key(t.bank, t.date.isoformat(), t.type, t.amount, t.running_balance, t.narration)
        if saved[key]:
            saved[key] -= 1
        else:
            new.append(t)
    return new


async def insert_imported_statement(
    db_path: Path,
    parsed_file: ImportedFile,
    transactions: list[TransactionInput],
    default_category_name: str = UNCATEGORIZED,
) -> int:
    async with connect(db_path) as db:
        cursor = await db.execute(
            "SELECT id FROM categories WHERE name = ?",
            (default_category_name,),
        )
        category_row = await cursor.fetchone()
        if category_row is None:
            raise LookupError(f"Category not found: {default_category_name}")
        default_category_id = int(category_row["id"])

        await db.execute("BEGIN")
        try:
            await db.execute(
                """
                INSERT INTO parsed_files (file_hash, filename, bank, import_date)
                VALUES (?, ?, ?, ?)
                """,
                (
                    parsed_file.file_hash,
                    parsed_file.filename,
                    parsed_file.bank,
                    parsed_file.import_date.isoformat(),
                ),
            )

            await db.executemany(
                """
                INSERT INTO transactions (
                        id, bank, date, narration, merchant_name, amount, type, running_balance, category_id
                )
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                [
                    (
                        transaction.id,
                        transaction.bank,
                        transaction.date.isoformat(),
                        transaction.narration,
                        transaction.merchant_name,
                        transaction.amount,
                        transaction.type,
                        transaction.running_balance,
                        transaction.category_id or default_category_id,
                    )
                    for transaction in transactions
                ],
            )
        except Exception:
            await db.rollback()
            raise
        else:
            await db.commit()

    return len(transactions)


async def list_transactions(db_path: Path, limit: int | None = None) -> list[LedgerTransaction]:
    async with connect(db_path) as db:
        query = """
            SELECT
                t.id,
                t.bank,
                t.date,
                t.narration,
                t.merchant_name,
                t.amount,
                t.type,
                t.running_balance,
                c.name AS category_name
            FROM transactions AS t
            JOIN categories AS c ON c.id = t.category_id
            ORDER BY t.date DESC, t.created_at DESC
            LIMIT ?
        """
        cursor = await db.execute(query, (-1 if limit is None else limit,))
        rows = await cursor.fetchall()
        return [_row_to_ledger_transaction(row) for row in rows]


async def list_months(db_path: Path) -> list[str]:
    """Months that have transactions, oldest first, as YYYY-MM."""
    async with connect(db_path) as db:
        rows = await db.execute_fetchall("SELECT DISTINCT substr(date, 1, 7) FROM transactions ORDER BY 1")
    return [str(month) for (month,) in rows]


async def get_month_sheet(db_path: Path, month: str) -> MonthSheet:
    async with connect(db_path) as db:
        rows = await db.execute_fetchall(
            """
            SELECT t.id, t.bank, t.date, t.narration, t.merchant_name, t.amount, t.type,
                   t.running_balance, c.name AS category_name
            FROM transactions AS t
            JOIN categories AS c ON c.id = t.category_id
            WHERE substr(t.date, 1, 7) = ?
            ORDER BY t.date, t.created_at, t.rowid
            """,
            (month,),
        )
    transactions = [_row_to_ledger_transaction(row) for row in rows]

    by_category: dict[str, list[LedgerTransaction]] = {}
    by_bank: dict[str, list[LedgerTransaction]] = {}
    for transaction in transactions:
        by_category.setdefault(transaction.category_name, []).append(transaction)
        by_bank.setdefault(transaction.bank, []).append(transaction)
    uncategorized = by_category.pop(UNCATEGORIZED, [])

    balances = [_statement_balances(rows) for rows in by_bank.values()]
    known = [balance for balance in balances if balance is not None]
    complete = len(known) == len(balances)
    return MonthSheet(
        transactions=transactions,
        total=_category_net("Total", transactions),
        uncategorized=_category_net(UNCATEGORIZED, uncategorized),
        categories=sorted(
            (_category_net(name, rows) for name, rows in by_category.items()),
            key=lambda category: (-category.net, category.name.lower()),
        ),
        uncategorized_count=len(uncategorized),
        opening_balance=round(sum(opening for opening, _ in known), 2) if complete else None,
        closing_balance=round(sum(closing for _, closing in known), 2) if complete else None,
    )


def _category_net(name: str, transactions: list[LedgerTransaction]) -> CategoryNet:
    return CategoryNet(
        name=name,
        spent=round(sum(t.amount for t in transactions if t.type == "DEBIT"), 2),
        received=round(sum(t.amount for t in transactions if t.type == "CREDIT"), 2),
    )


def _statement_balances(transactions: list[LedgerTransaction]) -> tuple[float, float] | None:
    """Opening and closing balance of one bank's month, from the balances its statement printed."""
    printed = [i for i, transaction in enumerate(transactions) if transaction.running_balance is not None]
    if not printed:
        return None
    first, last = printed[0], printed[-1]
    # Rows without a balance before the first or after the last printed one still moved money.
    opening = (transactions[first].running_balance or 0.0) + _category_net("", transactions[: first + 1]).net
    closing = (transactions[last].running_balance or 0.0) - _category_net("", transactions[last + 1 :]).net
    return opening, closing


async def get_dashboard_snapshot(db_path: Path, today: date | None = None) -> DashboardSnapshot:
    current_day = today or date.today()
    recent_transactions = await list_transactions(db_path, limit=10)
    return DashboardSnapshot(
        current_balance=await get_current_balance(db_path),
        income_this_month=await get_monthly_income(db_path, current_day),
        expenses_this_month=await get_monthly_expenses(db_path, current_day),
        recent_transactions=recent_transactions,
        rolling_balance=await get_rolling_balance_series(db_path, today=current_day),
    )


async def list_categories(db_path: Path) -> list[tuple[int, str]]:
    async with connect(db_path) as db:
        cursor = await db.execute("SELECT id, name FROM categories ORDER BY name COLLATE NOCASE")
        rows = await cursor.fetchall()
        return [(int(row["id"]), str(row["name"])) for row in rows]


async def list_category_summaries(db_path: Path) -> list[CategorySummary]:
    async with connect(db_path) as db:
        cursor = await db.execute(
            """
            SELECT
                c.id AS category_id,
                c.name AS category_name,
                COALESCE(tx.transaction_count, 0) AS transaction_count,
                COALESCE(r.rule_count, 0) AS rule_count,
                COALESCE(e.example_count, 0) AS example_count
            FROM categories AS c
            LEFT JOIN (
                SELECT category_id, COUNT(*) AS transaction_count
                FROM transactions
                GROUP BY category_id
            ) AS tx ON tx.category_id = c.id
            LEFT JOIN (
                SELECT category_id, COUNT(*) AS rule_count
                FROM merchant_category_rules
                GROUP BY category_id
            ) AS r ON r.category_id = c.id
            LEFT JOIN (
                SELECT category_id, COUNT(*) AS example_count
                FROM categorization_examples
                GROUP BY category_id
            ) AS e ON e.category_id = c.id
            ORDER BY c.name COLLATE NOCASE
            """
        )
        rows = await cursor.fetchall()
        return [
            CategorySummary(
                category_id=int(row["category_id"]),
                category_name=str(row["category_name"]),
                transaction_count=int(row["transaction_count"]),
                rule_count=int(row["rule_count"]),
                example_count=int(row["example_count"]),
            )
            for row in rows
        ]


async def get_current_balance(db_path: Path) -> float:
    return await _fetch_total(db_path, f"SELECT COALESCE(SUM(balance), 0) FROM ({_BANK_BALANCES})")


async def get_monthly_income(db_path: Path, current_day: date | None = None) -> float:
    month_prefix = (current_day or date.today()).strftime("%Y-%m")
    return await _fetch_total(
        db_path,
        """
        SELECT COALESCE(SUM(amount), 0) AS income_this_month
        FROM transactions
        WHERE type = 'CREDIT' AND substr(date, 1, 7) = ?
        """,
        (month_prefix,),
    )


async def get_monthly_expenses(db_path: Path, current_day: date | None = None) -> float:
    month_prefix = (current_day or date.today()).strftime("%Y-%m")
    return await _fetch_total(
        db_path,
        f"""
        SELECT COALESCE(SUM(amount), 0) AS expenses_this_month
        FROM transactions AS t
        LEFT JOIN categories AS c ON c.id = t.category_id
        WHERE t.type = 'DEBIT'
          AND {_IS_SPENDING}
          AND substr(t.date, 1, 7) = ?
        """,
        (month_prefix,),
    )


async def get_monthly_investments(
    db_path: Path,
    *,
    timeframe: ExpenseTimeframe,
    bank: ExpenseBankFilter,
    current_day: date | None = None,
) -> list[MonthlyTotal]:
    async with connect(db_path) as db:
        where_clause, params = _build_debit_filter_clause(
            investments=True,
            timeframe=timeframe,
            bank=bank,
            current_day=current_day,
        )
        cursor = await db.execute(
            f"""
            SELECT
                substr(t.date, 1, 7) AS month,
                COALESCE(SUM(t.amount), 0) AS total_amount
            FROM transactions AS t
            JOIN categories AS c ON c.id = t.category_id
            WHERE {where_clause}
            GROUP BY substr(t.date, 1, 7)
            HAVING total_amount > 0
            ORDER BY month ASC
            """,
            params,
        )
        rows = await cursor.fetchall()
        return [
            MonthlyTotal(
                month=str(row["month"]),
                total_amount=float(row["total_amount"]),
            )
            for row in rows
        ]


async def get_rolling_balance_series(
    db_path: Path,
    today: date | None = None,
    days: int = 30,
) -> list[DailyBalancePoint]:
    if days <= 0:
        return []

    current_day = today or date.today()
    start_day = current_day - timedelta(days=days - 1)

    async with connect(db_path) as db:
        cursor = await db.execute(
            """
            SELECT bank, date, type, amount, running_balance
            FROM transactions
            WHERE date <= ?
            ORDER BY bank ASC, date ASC, created_at ASC, rowid ASC
            """,
            (current_day.isoformat(),),
        )
        rows = await cursor.fetchall()

    bank_rows: dict[str, list[tuple[date, str, float, float | None]]] = {}
    for row in rows:
        bank = str(row["bank"])
        bank_rows.setdefault(bank, []).append(
            (
                date.fromisoformat(str(row["date"])),
                str(row["type"]),
                float(row["amount"]),
                None if row["running_balance"] is None else float(row["running_balance"]),
            )
        )

    points: list[DailyBalancePoint] = []
    for offset in range(days):
        point_day = start_day + timedelta(days=offset)
        total_balance = 0.0
        for transactions in bank_rows.values():
            running_balance: float | None = None
            signed_total = 0.0
            for tx_day, tx_type, amount, tx_running_balance in transactions:
                if tx_day > point_day:
                    break
                signed_total += amount if tx_type == "CREDIT" else -amount
                if tx_running_balance is not None:
                    running_balance = tx_running_balance
            total_balance += running_balance if running_balance is not None else signed_total
        points.append(DailyBalancePoint(day=point_day, balance=total_balance))

    return points


async def get_merchant_rule(db_path: Path, merchant_key: str) -> tuple[int, str] | None:
    async with connect(db_path) as db:
        cursor = await db.execute(
            """
            SELECT c.id AS category_id, c.name AS category_name
            FROM merchant_category_rules AS r
            JOIN categories AS c ON c.id = r.category_id
            WHERE r.merchant_key = ?
            """,
            (merchant_key,),
        )
        row = await cursor.fetchone()
        if row is None:
            return None
        return int(row["category_id"]), str(row["category_name"])


async def list_category_examples(db_path: Path) -> list[CategoryExample]:
    async with connect(db_path) as db:
        cursor = await db.execute(
            """
            SELECT
                e.sample_text,
                c.id AS category_id,
                c.name AS category_name
            FROM categorization_examples AS e
            JOIN categories AS c ON c.id = e.category_id
            ORDER BY e.created_at DESC, e.id DESC
            """
        )
        rows = await cursor.fetchall()
        return [
            CategoryExample(
                sample_text=str(row["sample_text"]),
                category_id=int(row["category_id"]),
                category_name=str(row["category_name"]),
            )
            for row in rows
        ]


async def record_categorization_feedback(
    db_path: Path,
    merchant_key: str,
    sample_text: str,
    category_id: int,
    transaction_id: str | None = None,
) -> None:
    # The id subquery stores NULL for a transaction that is not saved yet (mid-import).
    async with connect(db_path) as db:
        await db.execute(
            """
            INSERT INTO categorization_examples (
                merchant_key,
                sample_text,
                category_id,
                source_transaction_id
            ) VALUES (?, ?, ?, (SELECT id FROM transactions WHERE id = ?))
            """,
            (merchant_key, sample_text, category_id, transaction_id),
        )
        await _save_merchant_rule(db, merchant_key, category_id, transaction_id)
        await db.commit()


async def _save_merchant_rule(
    db: aiosqlite.Connection, merchant_key: str, category_id: int, transaction_id: str | None
) -> None:
    await db.execute(
        """
        INSERT INTO merchant_category_rules (
            merchant_key,
            category_id,
            source_transaction_id,
            updated_at
        ) VALUES (?, ?, (SELECT id FROM transactions WHERE id = ?), CURRENT_TIMESTAMP)
        ON CONFLICT(merchant_key) DO UPDATE SET
            category_id = excluded.category_id,
            source_transaction_id = excluded.source_transaction_id,
            updated_at = CURRENT_TIMESTAMP
        """,
        (merchant_key, category_id, transaction_id),
    )


async def remember_payee(
    db_path: Path, merchant_key: str, category_id: int, transaction_ids: list[str]
) -> None:
    """Move these transactions to the category and give later imports of the payee the same one.

    Adds no categorization example: those match on similar names, and one driver called Ramesh says
    nothing about the next Ramesh.
    """
    async with connect(db_path) as db:
        await db.executemany(
            "UPDATE transactions SET category_id = ? WHERE id = ?",
            [(category_id, transaction_id) for transaction_id in transaction_ids],
        )
        await _save_merchant_rule(db, merchant_key, category_id, transaction_ids[0])
        await db.commit()


async def remember_sorted_payees(db_path: Path, categories_by_key: dict[str, str]) -> int:
    """Add rules for payees that have none yet and return how many were added."""
    async with connect(db_path) as db:
        cursor = await db.executemany(
            """
            INSERT OR IGNORE INTO merchant_category_rules (merchant_key, category_id)
            SELECT ?, id FROM categories WHERE name = ?
            """,
            list(categories_by_key.items()),
        )
        await db.commit()
        return cursor.rowcount


async def ensure_category(db_path: Path, name: str) -> int:
    normalized_name = " ".join(name.split()).strip()
    if not normalized_name:
        raise ValueError("Category name cannot be empty")

    async with connect(db_path) as db:
        await db.execute("INSERT OR IGNORE INTO categories (name) VALUES (?)", (normalized_name,))
        await db.commit()

    return await get_category_id(db_path, normalized_name)


async def _require_editable_category(db: aiosqlite.Connection, category_id: int, action: str) -> None:
    cursor = await db.execute("SELECT name FROM categories WHERE id = ?", (category_id,))
    row = await cursor.fetchone()
    if row is None:
        raise LookupError(f"Category not found: {category_id}")
    if row["name"] == UNCATEGORIZED:
        raise ValueError(f"{UNCATEGORIZED} category cannot be {action}")


async def rename_category(db_path: Path, category_id: int, new_name: str) -> None:
    normalized_name = " ".join(new_name.split()).strip()
    if not normalized_name:
        raise ValueError("Category name cannot be empty")

    async with connect(db_path) as db:
        await _require_editable_category(db, category_id, "renamed")
        try:
            await db.execute(
                "UPDATE categories SET name = ? WHERE id = ?",
                (normalized_name, category_id),
            )
        except aiosqlite.IntegrityError as exc:
            raise ValueError(f"Category already exists: {normalized_name}") from exc
        await db.commit()


async def delete_category(db_path: Path, category_id: int) -> None:
    async with connect(db_path) as db:
        await _require_editable_category(db, category_id, "deleted")
        cursor = await db.execute(
            """
            SELECT 1 FROM transactions WHERE category_id = :id
            UNION ALL SELECT 1 FROM merchant_category_rules WHERE category_id = :id
            UNION ALL SELECT 1 FROM categorization_examples WHERE category_id = :id
            LIMIT 1
            """,
            {"id": category_id},
        )
        if await cursor.fetchone() is not None:
            raise ValueError("Category is still linked to transactions or learned matches")

        await db.execute("DELETE FROM categories WHERE id = ?", (category_id,))
        await db.commit()


async def update_transaction_details(
    db_path: Path,
    transaction_id: str,
    merchant_name: str,
    category_id: int,
) -> None:
    normalized_merchant_name = " ".join(merchant_name.split()).strip()
    if not normalized_merchant_name:
        raise ValueError("Merchant name cannot be empty")

    async with connect(db_path) as db:
        cursor = await db.execute(
            """
            UPDATE transactions
            SET merchant_name = ?, category_id = ?
            WHERE id = ?
            """,
            (normalized_merchant_name, category_id, transaction_id),
        )
        await db.commit()
        if cursor.rowcount == 0:
            raise LookupError(f"Transaction not found: {transaction_id}")


async def get_expense_snapshot(
    db_path: Path,
    *,
    timeframe: ExpenseTimeframe = "all_time",
    bank: ExpenseBankFilter = "all",
    grouping: ExpenseGrouping = "category",
    current_day: date | None = None,
) -> ExpenseSnapshot:
    where_clause, params = _build_debit_filter_clause(
        investments=False,
        timeframe=timeframe,
        bank=bank,
        current_day=current_day,
    )
    # Category view shows the top 7; bank view shows every bank (LIMIT -1).
    label, limit = ("t.bank", -1) if grouping == "bank" else ("c.name", 7)

    async with connect(db_path) as db:
        cursor = await db.execute(
            f"""
            SELECT
                COUNT(*) AS debit_transaction_count,
                COUNT(DISTINCT category_id) AS category_count,
                COALESCE(SUM(amount), 0) AS total_spend
            FROM transactions AS t
            LEFT JOIN categories AS c ON c.id = t.category_id
            WHERE {where_clause}
            """,
            params,
        )
        ((debit_count, category_count, total_spend),) = await cursor.fetchall()

        cursor = await db.execute(
            f"""
            SELECT {label} AS label, COALESCE(SUM(t.amount), 0) AS total_amount
            FROM transactions AS t
            JOIN categories AS c ON c.id = t.category_id
            WHERE {where_clause}
            GROUP BY {label}
            HAVING total_amount > 0
            ORDER BY total_amount DESC, {label} COLLATE NOCASE ASC
            LIMIT ?
            """,
            (*params, limit),
        )
        breakdown = [
            SpendBreakdown(label=str(row["label"]), total_amount=float(row["total_amount"]))
            for row in await cursor.fetchall()
        ]

    return ExpenseSnapshot(
        debit_transaction_count=int(debit_count),
        category_count=int(category_count),
        total_spend=float(total_spend),
        breakdown=breakdown,
        monthly_investments=await get_monthly_investments(
            db_path,
            timeframe=timeframe,
            bank=bank,
            current_day=current_day,
        ),
    )


def _row_to_ledger_transaction(row) -> LedgerTransaction:
    return LedgerTransaction(
        id=str(row["id"]),
        bank=row["bank"],
        date=date.fromisoformat(row["date"]),
        narration=str(row["narration"]),
        merchant_name=str(row["merchant_name"]),
        amount=float(row["amount"]),
        type=row["type"],
        category_name=str(row["category_name"]),
        running_balance=None if row["running_balance"] is None else float(row["running_balance"]),
    )
