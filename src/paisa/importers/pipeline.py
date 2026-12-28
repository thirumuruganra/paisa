from __future__ import annotations

import asyncio
from collections.abc import Callable, Iterator
from contextlib import suppress
from pathlib import Path
from typing import TYPE_CHECKING
from uuid import uuid4

from paisa.db.migrations import initialize_database
from paisa.db.queries import drop_already_imported, insert_imported_statement, is_file_parsed
from paisa.importers.hashing import compute_file_hash
from paisa.models import Bank, ImportedFile, ImportFailure, ImportResult, ParsedStatement
from paisa.parsers.base import InvalidPasswordError, ParseError, parse_statement

if TYPE_CHECKING:
    from paisa.categorization import CategorizationResolver
    from paisa.importers.password_store import PasswordStore


PasswordProvider = Callable[[Path], str | None]


async def import_statements(
    db_path: Path,
    statements_dir: Path,
    password_store: PasswordStore | None = None,
    password_provider: PasswordProvider | None = None,
    categorization_resolver: CategorizationResolver | None = None,
    debug_pdf: bool = False,
) -> ImportResult:
    await initialize_database(db_path)
    statements_dir.mkdir(parents=True, exist_ok=True)

    imported_files = 0
    imported_transactions = 0
    skipped_duplicates = 0
    failures: list[ImportFailure] = []
    if password_store is None:
        # Deferred: keyring and cryptography would slow TUI startup.
        from paisa.importers.password_store import PasswordStore

        password_store = PasswordStore()
    session_passwords: list[str] = []
    categorizer = None

    for pdf_path in sorted(statements_dir.glob("*.pdf")):
        file_hash = await asyncio.to_thread(compute_file_hash, pdf_path)
        if await is_file_parsed(db_path, file_hash):
            skipped_duplicates += 1
            continue

        try:
            parsed = await _parse_with_available_passwords(
                pdf_path,
                password_store=password_store,
                session_passwords=session_passwords,
                password_provider=password_provider,
                debug_pdf=debug_pdf,
            )
            if categorizer is None:
                # Deferred: langgraph is slow to import and duplicates never need it.
                from paisa.categorization import CategorizationService

                # A weak guess stays in Misc for the user to pick, so there is nothing to ask a model.
                categorizer = CategorizationService(db_path, ask_ollama=False)
            categorized_transactions = await categorizer.categorize_transactions(
                await drop_already_imported(db_path, parsed.transactions),
                resolver=categorization_resolver,
            )
            imported_transactions += await insert_imported_statement(
                db_path,
                ImportedFile(file_hash=file_hash, filename=pdf_path.name, bank=parsed.bank),
                categorized_transactions,
            )
            imported_files += 1
        except ParseError as exc:
            failures.append(ImportFailure(pdf_path.name, str(exc)))
        except Exception as exc:  # one bad file must not stop the rest
            reason = f"Import failed: {type(exc).__name__}: {exc}"
            failures.append(ImportFailure(pdf_path.name, reason))

    return ImportResult(
        imported_files=imported_files,
        imported_transactions=imported_transactions,
        skipped_duplicates=skipped_duplicates,
        failures=failures,
    )


async def import_pasted_statement(db_path: Path, statement: ParsedStatement) -> int:
    """Save the rows that are not in the database yet and return how many there were."""
    new_rows = await drop_already_imported(db_path, statement.transactions)
    if not new_rows:
        return 0
    from paisa.categorization import CategorizationService  # deferred: langgraph is slow to import

    return await insert_imported_statement(
        db_path,
        # Repeats are caught row by row above, so the hash only has to be unique.
        ImportedFile(file_hash=f"pasted-{uuid4()}", filename="Pasted rows", bank=statement.bank),
        await CategorizationService(db_path, ask_ollama=False).categorize_transactions(new_rows),
    )


async def _parse_with_available_passwords(
    pdf_path: Path,
    password_store: PasswordStore,
    session_passwords: list[str],
    password_provider: PasswordProvider | None,
    debug_pdf: bool,
) -> ParsedStatement:
    prompted: str | None = None

    # A generator, so the keyring is read and the user asked only when earlier tries fail.
    def candidates() -> Iterator[str | None]:
        nonlocal prompted
        yield None
        yield from session_passwords
        yield _get_stored_password_if_possible(password_store, "HDFC")
        yield _get_stored_password_if_possible(password_store, "ICICI")
        if password_provider is not None:
            prompted = password_provider(pdf_path) or None
            yield prompted

    tried: set[str | None] = set()
    for password in candidates():
        if password in tried:
            continue
        tried.add(password)
        try:
            parsed = await asyncio.to_thread(parse_statement, pdf_path, password, debug_pdf)
        except InvalidPasswordError:
            continue
        if password:
            if password == prompted:
                session_passwords.append(password)
            _store_password_if_possible(password_store, parsed.bank, password)
        return parsed

    raise InvalidPasswordError("PDF password is required or invalid")


def _get_stored_password_if_possible(password_store: PasswordStore, bank: Bank) -> str | None:
    from paisa.importers.password_store import PasswordStoreError

    try:
        return password_store.get_password(bank)
    except PasswordStoreError:
        return None


def _store_password_if_possible(password_store: PasswordStore, bank: Bank, password: str) -> None:
    from paisa.importers.password_store import PasswordStoreError

    with suppress(PasswordStoreError):
        password_store.set_password(bank, password)
