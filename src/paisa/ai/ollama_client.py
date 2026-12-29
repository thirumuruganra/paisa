from __future__ import annotations

from collections.abc import Sequence
import os
from typing import Any

import httpx


_OLLAMA_CHAT_PATH = "/api/chat"
_DEFAULT_OLLAMA_BASE_URL = "http://127.0.0.1:11434"
_BASE_URL_ENV_VAR = "OLLAMA_BASE_URL"
_DEFAULT_OLLAMA_MODEL = "llama3.2:3b"
_MODEL_ENV_VAR = "OLLAMA_MODEL"


def _normalize_base_url(base_url: str) -> str:
    value = base_url.strip().rstrip("/")
    if not value:
        raise ValueError("Ollama base URL cannot be empty.")
    if not value.startswith(("http://", "https://")):
        value = f"http://{value}"
    if value.endswith(_OLLAMA_CHAT_PATH):
        value = value[: -len(_OLLAMA_CHAT_PATH)]
    return value.rstrip("/")


class OllamaUnavailableError(RuntimeError):
    pass


class OllamaRequestError(RuntimeError):
    pass


class OllamaClient:
    def __init__(
        self,
        *,
        base_url: str | None = None,
        model: str | None = None,
        timeout: float = 120.0,
    ) -> None:
        if base_url is None:
            base_url = os.environ.get(_BASE_URL_ENV_VAR, _DEFAULT_OLLAMA_BASE_URL)
        self.base_url = _normalize_base_url(base_url)
        self.model = model or os.environ.get(_MODEL_ENV_VAR) or _DEFAULT_OLLAMA_MODEL
        self.timeout = timeout

    async def chat(
        self,
        messages: Sequence[dict[str, str]],
        *,
        model: str | None = None,
        reply_schema: dict[str, Any] | None = None,
        temperature: float | None = None,
    ) -> str:
        payload: dict[str, Any] = {
            "model": model or self.model,
            "messages": list(messages),
            "stream": False,
            "think": False,  # reasoning models otherwise spend most of the timeout thinking
        }
        if reply_schema is not None:
            payload["format"] = reply_schema
        if temperature is not None:
            payload["options"] = {"temperature": temperature}

        try:
            async with httpx.AsyncClient(base_url=self.base_url, timeout=self.timeout) as client:
                response = await client.post(_OLLAMA_CHAT_PATH, json=payload)
                response.raise_for_status()
        except httpx.TimeoutException as exc:
            raise OllamaRequestError(
                f"Ollama request timed out after {self.timeout:.0f}s at {self.base_url}. "
                "Model may still be loading; retry or use a smaller model."
            ) from exc
        except httpx.RequestError as exc:
            raise OllamaUnavailableError(
                f"Ollama unavailable at {self.base_url}. "
                "Start Ollama locally or set OLLAMA_BASE_URL in your environment or .env file and retry."
            ) from exc
        except httpx.HTTPStatusError as exc:
            if exc.response.status_code == 404:
                raise OllamaRequestError(
                    f"Ollama has no model {payload['model']} at {self.base_url}. "
                    f"Run `ollama pull {payload['model']}`, or set {_MODEL_ENV_VAR} to one that `ollama list` shows."
                ) from exc
            raise OllamaRequestError(f"Ollama request failed: HTTP {exc.response.status_code}") from exc

        data = response.json()
        message = data.get("message") or {}
        content = str(message.get("content", "")).strip()
        if not content:
            raise OllamaRequestError("Ollama returned an empty response.")
        return content