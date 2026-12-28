"""Teach Paisa who your payees are: the local model guesses, you correct, the answer is remembered.

What is learned lives in SQLite, not in the model. Every payee you confirm becomes a rule that later
imports apply without a model, and an example that the model sees when it guesses the next payees.
"""
from __future__ import annotations

import asyncio
import json
import re
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from statistics import median

from paisa.ai.ollama_client import OllamaClient
from paisa.categorization.logic import normalize_merchant_key
from paisa.db.queries import (
    UNCATEGORIZED,
    ensure_category,
    list_categories,
    list_transactions,
    remember_payee,
    remember_sorted_payees,
)
from paisa.models import LedgerTransaction
from paisa.parsers.merchant_cleaner import clean_merchant_name


BATCH_SIZE = 12  # one screen; small enough to fit a 4k context next to the examples
EXAMPLES_PER_CATEGORY = 4
UNSURE = "Unsure"

INSTRUCTIONS = """You sort the payees of one person's Indian bank account into spending categories.
For each numbered payee you get the name, the bank's text, how many payments were made and the amounts in rupees.
- "already_sorted" holds this person's own choices. They outrank everything below; follow them for similar payees.
- The bank's text may hold a UPI ID and a note typed by the payer. A note such as "auto", "milk" or "rent" is strong evidence.
- IDs with paytmqr, bharatpe, okbiz, or q and digits belong to shops. A plain person's name can be a small shop,
  an auto or cab driver, or a friend. If already_sorted has such people with one or two payments of a similar
  amount in a category, use that category. Otherwise name and amount alone do not tell which.
- Answer "Unsure" when neither the name, the text nor a similar sorted payee points to a category.
Return JSON that gives every payee number its category."""


@dataclass
class Payee:
    key: str
    name: str
    rows: list[LedgerTransaction]  # newest first

    @property
    def waiting(self) -> list[LedgerTransaction]:
        return [row for row in self.rows if row.category_name == UNCATEGORIZED]

    @property
    def category(self) -> str | None:
        """The category most of this payee's sorted rows have."""
        names = Counter(row.category_name for row in self.rows if row.category_name != UNCATEGORIZED)
        return names.most_common(1)[0][0] if names else None

    @property
    def amounts(self) -> str:
        values = [row.amount for row in self.rows]
        low, high = f"{min(values):,.0f}", f"{max(values):,.0f}"
        return low if low == high else f"{low}-{high}"


def group_payees(transactions: list[LedgerTransaction]) -> list[Payee]:
    # ponytail: two people with the same name and no UPI ID in the text share a key; the last answer wins
    payees: dict[str, Payee] = {}
    for row in transactions:
        # From the narration, as an import does: a name edited in the ledger would never match again.
        name = clean_merchant_name(row.narration)
        key = normalize_merchant_key(name)
        if key != "unknown":  # nothing in the text says who was paid
            payees.setdefault(key, Payee(key, name, [])).rows.append(row)
    return list(payees.values())


def learn(db_path: Path, client: OllamaClient, ask: Callable[[str], str] = input) -> None:
    """Go through the uncategorized payees, most frequent first. Each confirmed screen is saved."""
    if client.model.endswith("cloud"):
        raise ValueError(f"{client.model} runs on Ollama's servers. Set OLLAMA_MODEL to a local model.")

    payees = group_payees(asyncio.run(list_transactions(db_path)))
    # Only where every payment agrees: a shop you split over two categories has no single answer.
    sorted_already = {
        p.key: p.category for p in payees if p.category and len({row.category_name for row in p.rows}) == 1
    }
    if added := asyncio.run(remember_sorted_payees(db_path, sorted_already)):
        print(f"Remembered {added} payees you had already sorted.")

    todo = [p for p in payees if any(row.type == "DEBIT" for row in p.waiting)]
    todo.sort(key=lambda p: (-len(p.waiting), -sum(row.amount for row in p.waiting)))
    if not todo:
        print("Every payee has a category.")
        return

    print(f"{len(todo)} payees need a category. Guesses come from {client.model} at {client.base_url}.")
    known = [p for p in payees if p.category]
    saved = 0
    for start in range(0, len(todo), BATCH_SIZE):
        batch = todo[start : start + BATCH_SIZE]
        print(f"\nPayees {start + 1}-{start + len(batch)} of {len(todo)}. Asking {client.model}…")
        categories = [name for _, name in asyncio.run(list_categories(db_path)) if name != UNCATEGORIZED]
        guesses = [p.category for p in batch]
        new = [i for i, guess in enumerate(guesses) if guess is None]
        if new:
            for i, guess in zip(new, asyncio.run(guess_categories(client, [batch[i] for i in new], known, categories))):
                guesses[i] = guess

        try:
            answers = _confirm(batch, guesses, categories, ask)
        except (EOFError, KeyboardInterrupt):
            answers = None
        if answers is None:
            break
        for payee, name in zip(batch, answers):
            if name is None:
                continue
            category_id = asyncio.run(ensure_category(db_path, name))
            asyncio.run(remember_payee(db_path, payee.key, category_id, [row.id for row in payee.waiting]))
            saved += 1
        # Later screens learn from this one.
        known = [p for p in group_payees(asyncio.run(list_transactions(db_path))) if p.category]
    print(f"\nRemembered {saved} payees. Later imports sort them without asking.")


async def guess_categories(
    client: OllamaClient, payees: list[Payee], known: list[Payee], categories: list[str]
) -> list[str | None]:
    """One category per payee, or None where the model is unsure."""
    examples: dict[str, list[dict[str, object]]] = {}
    for payee in known:  # most recently paid first
        shown = examples.setdefault(payee.category or "", [])
        if len(shown) < EXAMPLES_PER_CATEGORY:
            shown.append(_describe(payee))

    categories = [name for name in categories if name != "Income"]  # these payees were paid
    numbers = [str(number) for number in range(1, len(payees) + 1)]
    choice = {"type": "string", "enum": [*categories, UNSURE]}
    content = await client.chat(
        [
            {"role": "system", "content": INSTRUCTIONS},
            {
                "role": "user",
                "content": json.dumps(
                    {
                        "categories": [*categories, UNSURE],
                        "already_sorted": examples,
                        "payees": {number: _describe(payee) for number, payee in zip(numbers, payees)},
                    },
                    ensure_ascii=False,
                ),
            },
        ],
        # The schema makes the model answer for every payee and only with categories that exist.
        reply_schema={
            "type": "object",
            "properties": {number: choice for number in numbers},
            "required": numbers,
        },
    )
    try:
        reply = json.loads(content)
    except json.JSONDecodeError:
        reply = None
    if not isinstance(reply, dict):
        reply = {}  # you still get the screen, without guesses
    return [reply.get(number) if reply.get(number) in categories else None for number in numbers]


def _describe(payee: Payee) -> dict[str, object]:
    return {
        "name": payee.name,
        "bank_text": payee.rows[0].narration[:90],
        "payments": len(payee.rows),
        "amounts": payee.amounts,
        "typical": round(median(row.amount for row in payee.rows)),
    }


def _confirm(
    batch: list[Payee], guesses: list[str | None], categories: list[str], ask: Callable[[str], str]
) -> list[str | None] | None:
    """The corrected guesses, or None to stop without saving this screen."""
    answers = list(guesses)
    while True:
        print()
        for number, (payee, name) in enumerate(zip(batch, answers), start=1):
            print(f"{number:>3}  {payee.name[:32]:<32}  {len(payee.rows):>3}x  Rs {payee.amounts:<15}  {name or '?'}")
            print(f"     {payee.rows[0].narration[:90]}")
        print("\nEnter saves. Correct with 2=Food, 5=Auto rides. Leave out with 3=?. Stop with q.")
        reply = ask("> ").strip()
        if not reply:
            return answers
        if reply.lower() == "q":
            return None
        for part in reply.split(","):
            match = re.fullmatch(r"\s*(\d+)\s*=\s*(.+?)\s*", part)
            if match is None or not 1 <= int(match[1]) <= len(batch):
                print(f"Did not understand “{part.strip()}”.")
                continue
            typed = " ".join(match[2].split())
            name = next((c for c in categories if c.lower() == typed.lower()), None)
            if name is None and typed not in ("?", UNCATEGORIZED):
                if ask(f"Add a new category “{typed}”? y/n > ").strip().lower() != "y":
                    continue
                categories.append(typed)
                name = typed
            answers[int(match[1]) - 1] = name
