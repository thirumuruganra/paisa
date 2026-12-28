from __future__ import annotations

import inspect
from collections.abc import Awaitable, Callable
from dataclasses import replace
from pathlib import Path
from typing import Any

from langchain_core.runnables import RunnableConfig
from langgraph.types import Command

from paisa.ai.ollama_client import OllamaClient
from paisa.categorization.graph import CategorizationGraph, CategorizationState
from paisa.categorization.embeddings import LocalEmbeddingScorer
from paisa.categorization.logic import AUTO_ACCEPT_THRESHOLD, build_match_text, normalize_merchant_key
from paisa.db.queries import ensure_category, record_categorization_feedback
from paisa.models import (
    CategorizationCandidate,
    CategorizationDecision,
    CategorizationPendingReview,
    CategorizationPrompt,
    CategorizationResolution,
    TransactionInput,
)


CategorizationResolver = Callable[
    [CategorizationPrompt],
    CategorizationResolution | Awaitable[CategorizationResolution | None] | None,
]


class CategorizationService:
    def __init__(
        self,
        db_path: Path,
        similarity_threshold: float = AUTO_ACCEPT_THRESHOLD,
        embedding_scorer: LocalEmbeddingScorer | None = None,
        ollama_client: OllamaClient | None = None,
        ask_ollama: bool = True,
    ) -> None:
        self.db_path = db_path
        self.similarity_threshold = similarity_threshold
        self.embedding_scorer = embedding_scorer or LocalEmbeddingScorer()
        self.graph = CategorizationGraph(
            db_path,
            embedding_scorer=self.embedding_scorer,
            ollama_client=(ollama_client or OllamaClient()) if ask_ollama else None,
            auto_accept_threshold=similarity_threshold,
        )

    async def categorize_transaction(
        self,
        transaction: TransactionInput,
        resolver: CategorizationResolver | None = None,
    ) -> CategorizationDecision:
        result = await self.start_categorization(transaction)
        if isinstance(result, CategorizationDecision):
            return result

        resolution = await self._resolve_prompt(result.prompt, resolver)
        if resolution is None:
            resolution = CategorizationResolution(skipped=True)
        return await self.resume_categorization(result, resolution)

    async def categorize_transactions(
        self,
        transactions: list[TransactionInput],
        resolver: CategorizationResolver | None = None,
    ) -> list[TransactionInput]:
        categorized: list[TransactionInput] = []
        for transaction in transactions:
            decision = await self.categorize_transaction(transaction, resolver=resolver)
            categorized.append(replace(transaction, category_id=decision.category_id))
        return categorized

    async def remember_feedback(
        self,
        merchant_name: str,
        narration: str,
        category_id: int,
        transaction_id: str | None = None,
    ) -> None:
        merchant_key = normalize_merchant_key(merchant_name or narration)
        sample_text = build_match_text(merchant_name, narration)
        await record_categorization_feedback(
            self.db_path,
            merchant_key=merchant_key,
            sample_text=sample_text,
            category_id=category_id,
            transaction_id=transaction_id,
        )

    async def start_categorization(
        self,
        transaction: TransactionInput,
    ) -> CategorizationDecision | CategorizationPendingReview:
        thread_id = f"categorization:{transaction.id}"
        state = await self.graph.compiled.ainvoke(
            self._build_initial_state(transaction),
            config=self._graph_config(thread_id),
        )
        interrupt_payload = self._interrupt_payload(state)
        if interrupt_payload is not None:
            return CategorizationPendingReview(
                thread_id=thread_id,
                prompt=self._prompt_from_payload(interrupt_payload),
            )
        return self._decision_from_state(state)

    async def resume_categorization(
        self,
        pending_review: CategorizationPendingReview,
        resolution: CategorizationResolution,
    ) -> CategorizationDecision:
        resume_resolution = await self._resume_payload(pending_review.prompt, resolution)
        state = await self.graph.compiled.ainvoke(
            Command(resume=resume_resolution),
            config=self._graph_config(pending_review.thread_id),
        )
        return self._decision_from_state(state, prompt=pending_review.prompt)

    async def _resolve_prompt(
        self,
        prompt: CategorizationPrompt,
        resolver: CategorizationResolver | None,
    ) -> CategorizationResolution | None:
        resolution = resolver(prompt) if resolver else None
        return await resolution if inspect.isawaitable(resolution) else resolution

    def _build_initial_state(self, transaction: TransactionInput) -> CategorizationState:
        return {
            "transaction_id": transaction.id,
            "bank": transaction.bank,
            "date": transaction.date.isoformat(),
            "narration": transaction.narration,
            "merchant_name": transaction.merchant_name,
            "amount": transaction.amount,
            "txn_type": transaction.type,
        }

    def _graph_config(self, thread_id: str) -> RunnableConfig:
        return {"configurable": {"thread_id": thread_id}}

    def _interrupt_payload(self, state: dict[str, Any]) -> dict[str, Any] | None:
        interrupts = state.get("__interrupt__")
        return interrupts[0].value if interrupts else None

    def _prompt_from_payload(self, payload: dict[str, Any]) -> CategorizationPrompt:
        # Payload keys are the prompt's fields; see CategorizationGraph.human_review_interrupt.
        return CategorizationPrompt(
            **{
                **payload,
                "category_options": [(i, name) for i, name in payload["category_options"]],
                "candidate_categories": [
                    CategorizationCandidate(**item) for item in payload["candidate_categories"]
                ],
            }
        )

    async def _resume_payload(
        self,
        prompt: CategorizationPrompt,
        resolution: CategorizationResolution,
    ) -> dict[str, int | bool | None]:
        if resolution.skipped:
            return {"category_id": None, "skipped": True}

        resolved_category_id = resolution.category_id
        if resolution.new_category_name:
            resolved_category_id = await ensure_category(self.db_path, resolution.new_category_name)
        if resolved_category_id is None:
            resolved_category_id = next(
                category_id for category_id, name in prompt.category_options if name == "Misc"
            )
        return {"category_id": resolved_category_id, "skipped": False}

    def _decision_from_state(
        self,
        state: dict[str, Any],
        *,
        prompt: CategorizationPrompt | None = None,
    ) -> CategorizationDecision:
        return CategorizationDecision(
            category_id=state["final_category_id"],
            category_name=state["final_category_name"],
            confidence=float(state["confidence"]),
            source=state["source"],
            prompt=prompt,
        )
