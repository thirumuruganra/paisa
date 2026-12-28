from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path
from typing import TypedDict

from langgraph.checkpoint.memory import MemorySaver
from langgraph.graph import END, START, StateGraph
from langgraph.types import interrupt

from paisa.ai.ollama_client import OllamaClient, OllamaRequestError, OllamaUnavailableError
from paisa.categorization.embeddings import LocalEmbeddingScorer
from paisa.categorization.logic import (
    AUTO_ACCEPT_THRESHOLD,
    OLLAMA_REVIEW_THRESHOLD,
    build_match_text,
    normalize_merchant_key,
    rank_category_candidates,
)
from paisa.db.queries import (
    get_category_name,
    get_merchant_rule,
    list_categories,
    record_categorization_feedback,
)
from paisa.models import CategorizationSource


class CategorizationState(TypedDict, total=False):
    transaction_id: str
    bank: str
    date: str
    narration: str
    merchant_name: str
    amount: float
    txn_type: str
    merchant_key: str
    sample_text: str
    category_options: list[tuple[int, str]]
    candidate_categories: list[dict[str, int | float | str]]
    suggested_category_id: int | None
    suggested_category_name: str | None
    confidence: float
    source: CategorizationSource
    needs_human_review: bool
    human_resolution: dict[str, int | bool | None] | None
    should_persist_feedback: bool
    final_category_id: int | None
    final_category_name: str | None
    review_reason: str | None


def _needs_review(reason: str) -> CategorizationState:
    return {"needs_human_review": True, "should_persist_feedback": False, "review_reason": reason}


@dataclass
class CategorizationGraph:
    db_path: Path
    embedding_scorer: LocalEmbeddingScorer
    ollama_client: OllamaClient | None  # None: weak guesses go straight to review
    auto_accept_threshold: float = AUTO_ACCEPT_THRESHOLD

    def __post_init__(self) -> None:
        graph = StateGraph(CategorizationState)
        graph.add_node("prepare_context", self.prepare_context)
        graph.add_node("exact_match", self.exact_match)
        graph.add_node("semantic_candidates", self.semantic_candidates)
        graph.add_node("ollama_evaluator", self.ollama_evaluator)
        graph.add_node("human_review_interrupt", self.human_review_interrupt)
        graph.add_node("persist_feedback", self.persist_feedback)
        graph.add_node("finalize", self.finalize)

        graph.add_edge(START, "prepare_context")
        graph.add_edge("prepare_context", "exact_match")
        graph.add_conditional_edges(
            "exact_match",
            self.route_after_exact,
            {
                "finalize": "finalize",
                "semantic_candidates": "semantic_candidates",
            },
        )
        graph.add_conditional_edges(
            "semantic_candidates",
            self.route_after_semantic,
            {
                "persist_feedback": "persist_feedback",
                "ollama_evaluator": "ollama_evaluator",
                "human_review_interrupt": "human_review_interrupt",
            },
        )
        graph.add_conditional_edges(
            "ollama_evaluator",
            self.route_after_ollama,
            {
                "persist_feedback": "persist_feedback",
                "human_review_interrupt": "human_review_interrupt",
            },
        )
        graph.add_conditional_edges(
            "human_review_interrupt",
            self.route_after_human,
            {
                "persist_feedback": "persist_feedback",
                "finalize": "finalize",
            },
        )
        graph.add_edge("persist_feedback", "finalize")
        graph.add_edge("finalize", END)
        self.compiled = graph.compile(checkpointer=MemorySaver())

    def route_after_exact(self, state: CategorizationState) -> str:
        return "finalize" if state.get("source") == "merchant-rule" else "semantic_candidates"

    def route_after_semantic(self, state: CategorizationState) -> str:
        confidence = state.get("confidence", 0.0)
        if confidence >= self.auto_accept_threshold:
            return "persist_feedback"
        if self.ollama_client is not None and confidence >= OLLAMA_REVIEW_THRESHOLD:
            return "ollama_evaluator"
        return "human_review_interrupt"

    def route_after_ollama(self, state: CategorizationState) -> str:
        return "human_review_interrupt" if state.get("needs_human_review") else "persist_feedback"

    def route_after_human(self, state: CategorizationState) -> str:
        resolution = state["human_resolution"] or {}
        return "finalize" if resolution.get("skipped", True) else "persist_feedback"

    async def prepare_context(self, state: CategorizationState) -> CategorizationState:
        categories = await list_categories(self.db_path)
        merchant_text = state.get("merchant_name") or state["narration"]
        return {
            "merchant_key": normalize_merchant_key(merchant_text),
            "sample_text": build_match_text(state.get("merchant_name", ""), state["narration"]),
            "category_options": categories,
            "candidate_categories": [],
            "suggested_category_id": None,
            "suggested_category_name": None,
            "confidence": 0.0,
            "needs_human_review": False,
            "human_resolution": None,
            "should_persist_feedback": False,
            "final_category_id": None,
            "final_category_name": None,
            "review_reason": None,
        }

    async def exact_match(self, state: CategorizationState) -> CategorizationState:
        exact_match = await get_merchant_rule(self.db_path, state["merchant_key"])
        if exact_match is None:
            return {}

        category_id, category_name = exact_match
        return {
            "final_category_id": category_id,
            "final_category_name": category_name,
            "confidence": 1.0,
            "source": "merchant-rule",
            "should_persist_feedback": False,
        }

    async def semantic_candidates(self, state: CategorizationState) -> CategorizationState:
        match = await rank_category_candidates(
            self.db_path,
            state["sample_text"],
            embedding_scorer=self.embedding_scorer,
        )
        candidates: list[dict[str, int | float | str]] = [
            {
                "category_id": candidate.category_id,
                "category_name": candidate.category_name,
                "score": candidate.score,
                "source": candidate.source,
            }
            for candidate in match.candidates[:5]
        ]
        accepted = (
            match.suggested_category_id is not None
            and match.confidence >= self.auto_accept_threshold
        )
        update: CategorizationState = {
            "candidate_categories": candidates,
            "suggested_category_id": match.suggested_category_id,
            "suggested_category_name": match.suggested_category_name,
            "confidence": match.confidence,
            "source": match.source,
            "should_persist_feedback": accepted,
        }
        if accepted:
            update["final_category_id"] = match.suggested_category_id
            update["final_category_name"] = match.suggested_category_name
        return update

    async def ollama_evaluator(self, state: CategorizationState) -> CategorizationState:
        assert self.ollama_client is not None  # route_after_semantic checked
        messages = [
            {
                "role": "system",
                "content": (
                    "You categorize bank transactions. Return JSON only with keys action, category_id, confidence, reason. "
                    "Allowed actions: accept or review. Pick only from provided candidates."
                ),
            },
            {
                "role": "user",
                "content": json.dumps(
                    {
                        "transaction": {
                            "merchant_name": state.get("merchant_name"),
                            "narration": state.get("narration"),
                            "sample_text": state["sample_text"],
                            "amount": state.get("amount"),
                            "type": state.get("txn_type"),
                        },
                        "candidates": state.get("candidate_categories", []),
                    }
                ),
            },
        ]

        try:
            content = await self.ollama_client.chat(messages)
            # gemma4 wraps its JSON in a markdown code fence
            parsed = json.loads(content.removeprefix("```json").removeprefix("```").removesuffix("```"))
        except (json.JSONDecodeError, OllamaRequestError, OllamaUnavailableError):
            return _needs_review("ollama-unavailable")

        if not isinstance(parsed, dict):
            return _needs_review("ollama-invalid-response")
        if parsed.get("action") != "accept":
            return _needs_review(str(parsed.get("reason") or "model-requested-review"))

        candidate_id = parsed.get("category_id")
        valid_candidates = {
            int(candidate["category_id"]): str(candidate["category_name"])
            for candidate in state.get("candidate_categories", [])
        }
        if type(candidate_id) is not int or candidate_id not in valid_candidates:  # bool is an int
            return _needs_review("ollama-invalid-category")

        confidence = parsed.get("confidence")
        if confidence is None:
            confidence = state.get("confidence", 0.0)
        try:
            confidence = -1.0 if isinstance(confidence, bool) else float(confidence)
        except (TypeError, ValueError, OverflowError):
            confidence = -1.0
        if not 0.0 <= confidence <= 1.0:  # also rejects NaN
            return _needs_review("ollama-invalid-confidence")
        return {
            "final_category_id": candidate_id,
            "final_category_name": valid_candidates[candidate_id],
            "confidence": confidence,
            "source": "ollama-evaluator",
            "needs_human_review": False,
            "should_persist_feedback": True,
            "review_reason": str(parsed.get("reason") or ""),
        }

    async def human_review_interrupt(self, state: CategorizationState) -> CategorizationState:
        payload = {
            "transaction_id": state["transaction_id"],
            "merchant_name": state.get("merchant_name", ""),
            "narration": state["narration"],
            "confidence": state.get("confidence", 0.0),
            "suggested_category_id": state.get("suggested_category_id"),
            "suggested_category_name": state.get("suggested_category_name"),
            "category_options": state.get("category_options", []),
            "candidate_categories": state.get("candidate_categories", []),
            "reason": state.get("review_reason"),
        }
        resolution = interrupt(payload)
        if not isinstance(resolution, dict):
            raise ValueError("Human review resolution must be a dict.")

        skipped = bool(resolution.get("skipped"))
        category_id = resolution.get("category_id")
        if skipped:
            return {
                "human_resolution": {"category_id": None, "skipped": True},
                "should_persist_feedback": False,
            }

        if not isinstance(category_id, int):
            raise ValueError("Human review category_id must be an integer when skipped is false.")

        try:
            category_name = await get_category_name(self.db_path, category_id)
        except LookupError as exc:
            raise ValueError(f"Unknown category_id in human review resolution: {category_id}") from exc

        return {
            "human_resolution": {"category_id": category_id, "skipped": False},
            "final_category_id": category_id,
            "final_category_name": category_name,
            "source": "clarified",
            "needs_human_review": False,
            "should_persist_feedback": True,
        }

    async def persist_feedback(self, state: CategorizationState) -> CategorizationState:
        if not state.get("should_persist_feedback"):
            return {}
        category_id = state.get("final_category_id")
        if category_id is None:
            raise ValueError("Cannot persist feedback without a final category.")

        await record_categorization_feedback(
            self.db_path,
            merchant_key=state["merchant_key"],
            sample_text=state["sample_text"],
            category_id=category_id,
            transaction_id=state.get("transaction_id"),
        )
        return {}

    async def finalize(self, state: CategorizationState) -> CategorizationState:
        if state.get("final_category_id") is not None:
            return {}

        misc_category = next(
            ((category_id, name) for category_id, name in state["category_options"] if name == "Misc"),
            None,
        )
        if misc_category is None:
            raise LookupError("Misc category not found during finalization.")
        misc_id, misc_name = misc_category
        return {
            "final_category_id": misc_id,
            "final_category_name": misc_name,
            "confidence": state.get("confidence", 0.0),
            "source": "default-misc",
        }