"""A fake LLM for tests: returns scripted answers and records what it was sent."""

from __future__ import annotations

import json
from collections.abc import Mapping
from typing import Any

from reviewer.llm import LLMError, LLMResponse


class FakeLLM:
    """Each call pops the next answer: a dict (sent as JSON), a str (sent as is) or an LLMError."""

    def __init__(self, *answers: dict[str, Any] | str | LLMError) -> None:
        self.answers = list(answers)
        self.calls: list[tuple[str, str]] = []

    def count_tokens(self, system: str, user: str) -> int:
        return 1000

    def complete(self, system: str, user: str, json_schema: Mapping[str, Any]) -> LLMResponse:
        self.calls.append((system, user))
        answer = self.answers.pop(0) if self.answers else {"findings": []}
        if isinstance(answer, LLMError):
            raise answer
        text = answer if isinstance(answer, str) else json.dumps(answer)
        return LLMResponse(text=text, input_tokens=1000, output_tokens=200, model="fake-model")


def finding(**overrides: Any) -> dict[str, Any]:
    data: dict[str, Any] = {
        "file": "src/app.py",
        "line": 2,
        "severity": "high",
        "category": "bug",
        "message": "x is never used.",
        "suggested_fix": "",
        "confidence": 0.9,
    }
    data.update(overrides)
    return data
