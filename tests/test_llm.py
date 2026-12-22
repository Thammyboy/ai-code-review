"""Tests for the Anthropic provider. The SDK client is a fake: no network, no key, no cost."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import anthropic
import httpx2 as httpx
import pytest

from reviewer.config import LLMSettings
from reviewer.llm import FALLBACK_BETA, MAX_RETRIES, AnthropicProvider, LLMError, make_provider
from reviewer.review import FINDINGS_SCHEMA

SECRET = "sk-test-not-a-real-key"


def message(stop_reason: str = "end_turn", text: str = '{"findings": []}') -> Any:
    return SimpleNamespace(
        stop_reason=stop_reason,
        content=[
            SimpleNamespace(type="thinking", thinking=""),
            SimpleNamespace(type="text", text=text),
        ],
        usage=SimpleNamespace(input_tokens=120, output_tokens=30),
        model="claude-opus-5-5",
    )


class FakeMessages:
    def __init__(self, result: Any) -> None:
        self.result = result
        self.kwargs: dict[str, Any] = {}

    def count_tokens(self, **kwargs: Any) -> Any:
        if isinstance(self.result, Exception):
            raise self.result
        return SimpleNamespace(input_tokens=77)

    def create(self, **kwargs: Any) -> Any:
        self.kwargs = kwargs
        if isinstance(self.result, Exception):
            raise self.result
        return self.result


def provider_with(
    result: Any, settings: LLMSettings | None = None
) -> tuple[AnthropicProvider, FakeMessages]:
    messages = FakeMessages(result)
    client: Any = SimpleNamespace(messages=messages, beta=SimpleNamespace(messages=messages))
    return AnthropicProvider(SECRET, settings or LLMSettings(), client=client), messages


def test_sends_prompt_schema_and_settings() -> None:
    settings = LLMSettings(model="claude-haiku-5-5", effort="low", max_output_tokens=4000)
    provider, messages = provider_with(message(), settings)

    response = provider.complete("SYSTEM", "USER", FINDINGS_SCHEMA)

    sent = messages.kwargs
    assert sent["model"] == "claude-haiku-5-5"
    assert sent["max_tokens"] == 4000
    assert sent["system"] == "SYSTEM"
    assert sent["messages"] == [{"role": "user", "content": "USER"}]
    assert sent["output_config"]["effort"] == "low"
    assert sent["output_config"]["format"] == {"type": "json_schema", "schema": FINDINGS_SCHEMA}
    assert sent["betas"] == [FALLBACK_BETA]
    assert sent["fallbacks"] == "default"
    assert "tools" not in sent  # N5: the model gets no tools
    assert (response.text, response.input_tokens, response.output_tokens) == (
        '{"findings": []}',
        120,
        30,
    )


@pytest.mark.parametrize(
    ("stop_reason", "message_text"), [("refusal", "declined"), ("max_tokens", "cut off")]
)
def test_bad_stop_reasons_raise(stop_reason: str, message_text: str) -> None:
    provider, _ = provider_with(message(stop_reason=stop_reason))
    with pytest.raises(LLMError, match=message_text) as raised:
        provider.complete("S", "U", FINDINGS_SCHEMA)
    # These answers are billed, so the cost must not get lost (N10).
    assert (raised.value.input_tokens, raised.value.output_tokens) == (120, 30)


def test_api_errors_become_llm_errors_without_the_key() -> None:
    request = httpx.Request("POST", "https://api.anthropic.com/v1/messages")
    response = httpx.Response(529, request=request)
    error = anthropic.APIStatusError("overloaded", response=response, body=None)
    provider, _ = provider_with(error)

    with pytest.raises(LLMError) as raised:
        provider.complete("S", "U", FINDINGS_SCHEMA)
    assert "HTTP 529" in str(raised.value)
    assert SECRET not in str(raised.value)


def test_connection_errors_become_llm_errors() -> None:
    request = httpx.Request("POST", "https://api.anthropic.com/v1/messages")
    provider, _ = provider_with(anthropic.APIConnectionError(request=request))
    with pytest.raises(LLMError, match="network"):
        provider.complete("S", "U", FINDINGS_SCHEMA)


def test_make_provider_builds_anthropic_without_calling_it() -> None:
    assert isinstance(make_provider(SECRET, LLMSettings()), AnthropicProvider)


def test_counts_tokens_and_guesses_high_when_it_cannot() -> None:
    provider, _ = provider_with(message())
    assert provider.count_tokens("S", "U") == 77

    request = httpx.Request("POST", "https://api.anthropic.com/v1/messages")
    offline, _ = provider_with(anthropic.APIConnectionError(request=request))
    assert offline.count_tokens("s" * 60, "u" * 40) == 50


def test_the_sdk_retries_three_times_and_honours_retry_after(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """N12, through the real SDK with a fake network."""
    waits: list[float] = []
    monkeypatch.setattr("time.sleep", waits.append)
    calls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request.url.path)
        return httpx.Response(429, headers={"retry-after": "3"}, json={"error": {}})

    transport = httpx.MockTransport(handler)
    client = anthropic.Anthropic(
        api_key=SECRET, max_retries=MAX_RETRIES, http_client=httpx.Client(transport=transport)
    )
    with pytest.raises(LLMError, match="HTTP 429"):
        AnthropicProvider(SECRET, LLMSettings(), client=client).complete("S", "U", FINDINGS_SCHEMA)
    assert calls == ["/v1/messages"] * 4
    assert waits == [3, 3, 3]
