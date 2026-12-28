from __future__ import annotations

import asyncio
import json
from datetime import date

import pytest

from paisa.categorization import CategorizationService
from paisa.categorization.learn import learn
from paisa.categorization.logic import normalize_merchant_key
from paisa.db.migrations import initialize_database
from paisa.db.queries import get_category_id, get_merchant_rule, insert_imported_statement, list_transactions
from paisa.models import ImportedFile, TransactionInput
from paisa.parsers.merchant_cleaner import clean_merchant_name

MILK = "UPI/LAKSHMI/9876543210@yb/milk/State Bank"
DRIVER = "UPI/RAMESH/9123456780@yb/Payment fr/State Bank"


def row(narration: str, amount: float = 60, category_id: int | None = None) -> TransactionInput:
    return TransactionInput(
        bank="ICICI", date=date(2026, 5, 2), narration=narration, merchant_name=clean_merchant_name(narration),
        amount=amount, type="DEBIT", category_id=category_id,
    )


def save(db_path, *rows: TransactionInput) -> None:
    asyncio.run(insert_imported_statement(db_path, ImportedFile(rows[0].id, "f.pdf", "ICICI"), list(rows)))


def categories(db_path) -> dict[str, set[str]]:
    result: dict[str, set[str]] = {}
    for transaction in asyncio.run(list_transactions(db_path)):
        result.setdefault(transaction.narration, set()).add(transaction.category_name)
    return result


class FakeOllama:
    base_url = "http://local"

    def __init__(self, guesses: dict[str, str], model: str = "fake") -> None:
        self.guesses = guesses
        self.model = model
        self.prompts: list[dict] = []

    async def chat(self, messages, *, model=None, reply_schema=None) -> str:
        prompt = json.loads(messages[1]["content"])
        self.prompts.append(prompt)
        assert reply_schema["required"] == list(prompt["payees"])
        return json.dumps(
            {n: self.guesses.get(payee["bank_text"], "Unsure") for n, payee in prompt["payees"].items()}
        )


@pytest.fixture
def db_path(temp_db_path):
    asyncio.run(initialize_database(temp_db_path))
    return temp_db_path


def test_strangers_get_their_own_key_and_the_note_does_not_split_a_payee():
    def key(narration: str) -> str:
        return normalize_merchant_key(clean_merchant_name(narration))

    assert key(MILK) != key(DRIVER)
    assert key("UPI/RAVI K/ravi@okaxi/lunch/SBI") == key("UPI/RAVI K/ravi@okaxi/tea/SBI")
    assert key("UPI/RISHABH FO/paytm.s1xwebu@/UPI/YES BANK") == "rishabh fo paytm s1xwebu"


def test_confirmed_payee_is_sorted_everywhere_and_on_later_imports(db_path):
    save(db_path, row(MILK), row(MILK, 58), row(DRIVER, 120))
    replies = iter(["2=auto rides", "y", ""])

    learn(db_path, FakeOllama({MILK: "Groceries", DRIVER: "Food"}), ask=lambda _: next(replies))

    assert categories(db_path) == {MILK: {"Groceries"}, DRIVER: {"auto rides"}}
    service = CategorizationService(db_path, ask_ollama=False)
    decision = asyncio.run(service.categorize_transaction(row(DRIVER, 45)))
    assert (decision.category_name, decision.source) == ("auto rides", "merchant-rule")
    # Another person with the same first name must not inherit the driver's category.
    stranger = asyncio.run(service.categorize_transaction(row("UPI/RAMESH TRADERS/rt@okaxi/UPI/SBI")))
    assert stranger.category_name == "Misc"


@pytest.mark.parametrize("reply", ["q", EOFError()])
def test_stopping_saves_nothing(db_path, reply):
    save(db_path, row(MILK))

    def ask(_):
        if isinstance(reply, Exception):
            raise reply
        return reply

    learn(db_path, FakeOllama({MILK: "Groceries"}), ask=ask)

    assert categories(db_path) == {MILK: {"Misc"}}


def test_unsure_and_left_out_payees_stay_uncategorized(db_path):
    save(db_path, row(MILK), row(MILK), row(DRIVER))
    replies = iter(["1=?, 9=Food, nonsense", ""])

    learn(db_path, FakeOllama({MILK: "Groceries"}), ask=lambda _: next(replies))

    assert categories(db_path) == {MILK: {"Misc"}, DRIVER: {"Misc"}}


def test_already_sorted_payees_become_rules_and_examples(db_path):
    travel = asyncio.run(get_category_id(db_path, "Travel"))
    food = asyncio.run(get_category_id(db_path, "Food"))
    split = "UPI/BIG STORE/big@okaxi/UPI/SBI"
    save(db_path, row(DRIVER, category_id=travel), row(MILK),
         row(split, category_id=travel), row(split, category_id=food))
    client = FakeOllama({})

    learn(db_path, client, ask=lambda _: "")

    rule = asyncio.run(get_merchant_rule(db_path, normalize_merchant_key(clean_merchant_name(DRIVER))))
    assert rule == (travel, "Travel")
    assert asyncio.run(get_merchant_rule(db_path, normalize_merchant_key(clean_merchant_name(split)))) is None
    assert DRIVER in [example["bank_text"] for example in client.prompts[0]["already_sorted"]["Travel"]]


def test_later_screens_see_what_was_just_confirmed(db_path, monkeypatch):
    monkeypatch.setattr("paisa.categorization.learn.BATCH_SIZE", 1)
    save(db_path, row(MILK), row(MILK), row(DRIVER))
    client = FakeOllama({MILK: "Groceries"})

    learn(db_path, client, ask=lambda _: "")

    assert client.prompts[0]["already_sorted"] == {}
    assert client.prompts[1]["already_sorted"]["Groceries"][0]["bank_text"] == MILK


def test_cloud_models_are_refused(db_path):
    save(db_path, row(MILK))
    client = FakeOllama({}, model="gpt-oss:120b-cloud")

    with pytest.raises(ValueError, match="local model"):
        learn(db_path, client)

    assert client.prompts == []
