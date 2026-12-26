"""Cliente LLM falso para testes (nenhuma chamada de rede)."""

from __future__ import annotations

import json
from collections.abc import Callable

from app.ai.classifier import LLMResponse


def valid_json(category: str = "software", confidence: float = 0.92, review: bool = False) -> str:
    return json.dumps({
        "category": category,
        "confidence": confidence,
        "executive_summary": "Fatura de licenciamento de software corporativo, recorrente e esperada.",
        "needs_human_review": review,
    })


class FakeLLM:
    provider = "fake"
    model = "fake-model-1"

    def __init__(self, behavior: str | Callable[[str], str] | Exception = None, prompt_tokens=120, completion_tokens=45):
        self.behavior = behavior if behavior is not None else valid_json()
        self.prompt_tokens = prompt_tokens
        self.completion_tokens = completion_tokens
        self.calls: list[str] = []

    def complete(self, system: str, user: str) -> LLMResponse:
        self.calls.append(user)
        if isinstance(self.behavior, Exception):
            raise self.behavior
        text = self.behavior(user) if callable(self.behavior) else self.behavior
        return LLMResponse(text=text, prompt_tokens=self.prompt_tokens,
                           completion_tokens=self.completion_tokens, model=self.model)
