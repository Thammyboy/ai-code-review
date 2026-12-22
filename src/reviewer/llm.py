"""The LLM behind one small interface (F11).

The rest of the bot only sees `LLMProvider`: a system prompt and a user message go
in, the model's text and token counts come out. Adding a second provider means
writing one more class here, nothing else.

The API key reaches this module as an argument (read from the `LLM_API_KEY`
environment variable in main.py). It is only handed to the SDK client and is
never printed or written anywhere (N1).
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any, Protocol

import anthropic

from reviewer.config import LLMSettings

# Server-side refusal fallback: if the model declines a request for a safety
# reason, the API re-runs it on a fallback model it picks, inside the same call.
MAX_RETRIES = 3
FALLBACK_BETA = "server-side-fallback-2026-07-01"


@dataclass(frozen=True)
class LLMResponse:
    text: str
    input_tokens: int
    output_tokens: int
    model: str


class LLMError(Exception):
    """The LLM call failed. The message is safe to log: no key, no diff content.

    A refused or cut-off answer is still paid for, so it carries its token counts.
    """

    def __init__(self, message: str, input_tokens: int = 0, output_tokens: int = 0) -> None:
        super().__init__(message)
        self.input_tokens = input_tokens
        self.output_tokens = output_tokens


class LLMProvider(Protocol):
    def count_tokens(self, system: str, user: str) -> int: ...

    def complete(self, system: str, user: str, json_schema: Mapping[str, Any]) -> LLMResponse: ...


class AnthropicProvider:
    """Claude through the official `anthropic` SDK, with structured JSON output."""

    def __init__(
        self,
        api_key: str,
        settings: LLMSettings,
        client: anthropic.Anthropic | None = None,
    ) -> None:
        # N12: the SDK retries 429, 5xx and network errors with exponential backoff and
        # jitter, and honours `Retry-After`. The run's time limit caps the total wait.
        self._client = client or anthropic.Anthropic(
            api_key=api_key, timeout=120.0, max_retries=MAX_RETRIES
        )
        self._settings = settings

    def count_tokens(self, system: str, user: str) -> int:
        """Input tokens of a request, from Anthropic's free token counting endpoint (N9)."""
        try:
            counted = self._client.messages.count_tokens(
                model=self._settings.model,
                system=system,
                messages=[{"role": "user", "content": user}],
            )
        except (anthropic.APIStatusError, anthropic.APIConnectionError):
            # Guess high, so the budget stays safe: 2 characters per token.
            return (len(system) + len(user)) // 2
        return counted.input_tokens

    def complete(self, system: str, user: str, json_schema: Mapping[str, Any]) -> LLMResponse:
        settings = self._settings
        try:
            response = self._client.beta.messages.create(
                model=settings.model,
                max_tokens=settings.max_output_tokens,
                system=system,
                messages=[{"role": "user", "content": user}],
                output_config={
                    "effort": settings.effort,
                    "format": {"type": "json_schema", "schema": dict(json_schema)},
                },
                betas=[FALLBACK_BETA],
                fallbacks="default",
            )
        except anthropic.APIStatusError as error:
            raise LLMError(f"LLM API returned HTTP {error.status_code}") from error
        except anthropic.APIConnectionError as error:
            raise LLMError("could not reach the LLM API (network error or timeout)") from error

        used = (response.usage.input_tokens, response.usage.output_tokens)
        if response.stop_reason == "refusal":
            raise LLMError("the model declined to review this chunk", *used)
        if response.stop_reason == "max_tokens":
            raise LLMError("the answer was cut off at max_output_tokens", *used)
        text = "".join(block.text for block in response.content if block.type == "text")
        return LLMResponse(
            text=text,
            input_tokens=response.usage.input_tokens,
            output_tokens=response.usage.output_tokens,
            model=response.model,
        )


def make_provider(api_key: str, settings: LLMSettings) -> LLMProvider:
    if settings.provider == "anthropic":
        return AnthropicProvider(api_key, settings)
    raise ValueError(f"Unknown LLM provider: {settings.provider}")  # pragma: no cover
