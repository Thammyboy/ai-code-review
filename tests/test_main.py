"""Tests for milestone 1. No real network calls: httpx.MockTransport fakes GitHub."""

from __future__ import annotations

import json
from pathlib import Path

import httpx
import pytest

from reviewer.github_client import GitHubClient
from reviewer.main import HELLO_MESSAGE, get_pr_number, run

FAKE_TOKEN = "fake-token-for-tests"


@pytest.fixture
def event_file(tmp_path: Path) -> Path:
    path = tmp_path / "event.json"
    path.write_text(json.dumps({"action": "opened", "pull_request": {"number": 7}}))
    return path


def make_env(event_file: Path, **overrides: str) -> dict[str, str]:
    env = {
        "GITHUB_EVENT_NAME": "pull_request",
        "GITHUB_EVENT_PATH": str(event_file),
        "GITHUB_REPOSITORY": "octo/demo",
        "INPUT_GITHUB_TOKEN": FAKE_TOKEN,
    }
    env.update(overrides)
    return env


def fake_github(status: int, seen: list[httpx.Request]) -> GitHubClient:
    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(
            status, json={"html_url": "https://github.com/octo/demo/pull/7#issuecomment-1"}
        )

    return GitHubClient(FAKE_TOKEN, transport=httpx.MockTransport(handler))


def test_get_pr_number_reads_event_payload(event_file: Path) -> None:
    assert get_pr_number(str(event_file)) == 7


def test_posts_hello_comment_on_the_pr(event_file: Path) -> None:
    seen: list[httpx.Request] = []
    code = run(make_env(event_file), client=fake_github(201, seen))

    assert code == 0
    assert len(seen) == 1
    request = seen[0]
    assert request.method == "POST"
    assert request.url.path == "/repos/octo/demo/issues/7/comments"
    assert json.loads(request.content) == {"body": HELLO_MESSAGE}
    assert request.headers["Authorization"] == f"Bearer {FAKE_TOKEN}"


def test_skips_other_events(event_file: Path) -> None:
    seen: list[httpx.Request] = []
    code = run(make_env(event_file, GITHUB_EVENT_NAME="push"), client=fake_github(201, seen))

    assert code == 0
    assert seen == []


def test_fails_clearly_without_token(event_file: Path) -> None:
    assert run(make_env(event_file, INPUT_GITHUB_TOKEN="")) == 1


def test_api_error_never_prints_the_token(
    event_file: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    seen: list[httpx.Request] = []
    code = run(make_env(event_file), client=fake_github(403, seen))

    output = capsys.readouterr().out
    assert code == 1
    assert "HTTP 403" in output
    assert FAKE_TOKEN not in output
