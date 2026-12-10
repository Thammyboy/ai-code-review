"""Tests for the action's entry point. No real network: httpx.MockTransport fakes GitHub."""

from __future__ import annotations

import base64
import json
from pathlib import Path

import httpx
import pytest

from reviewer.github_client import GitHubClient
from reviewer.main import COMMENT_TITLE, read_event, run

FAKE_TOKEN = "fake-token-for-tests"

PR_FILES = [
    {
        "filename": "src/app.py",
        "status": "modified",
        "additions": 1,
        "deletions": 1,
        "patch": "@@ -1,2 +1,2 @@\n import os\n-x = 1\n+x = 2",
    },
    {
        "filename": "package-lock.json",
        "status": "modified",
        "additions": 900,
        "deletions": 3,
        "patch": "@@ -1 +1 @@\n-a\n+b",
    },
    {"filename": "logo.png", "status": "added", "additions": 0, "deletions": 0},
]


@pytest.fixture
def event_file(tmp_path: Path) -> Path:
    path = tmp_path / "event.json"
    payload = {"action": "opened", "pull_request": {"number": 7, "base": {"sha": "base123"}}}
    path.write_text(json.dumps(payload))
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


def fake_github(
    seen: list[httpx.Request],
    config_yaml: str | None = None,
    files_status: int = 200,
    comment_status: int = 201,
) -> GitHubClient:
    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        path = request.url.path
        if path.endswith("/contents/.ai-review.yml"):
            if config_yaml is None:
                return httpx.Response(404, json={"message": "Not Found"})
            content = base64.b64encode(config_yaml.encode()).decode()
            return httpx.Response(200, json={"type": "file", "content": content})
        if path.endswith("/pulls/7/files"):
            return httpx.Response(files_status, json=PR_FILES)
        if path.endswith("/issues/7/comments"):
            return httpx.Response(
                comment_status, json={"html_url": "https://github.com/octo/demo/pull/7#c1"}
            )
        return httpx.Response(500)

    return GitHubClient(FAKE_TOKEN, transport=httpx.MockTransport(handler))


def posted_body(seen: list[httpx.Request]) -> str:
    [comment] = [r for r in seen if r.method == "POST"]
    return str(json.loads(comment.content)["body"])


def test_read_event_reads_number_and_base(event_file: Path) -> None:
    pr = read_event(str(event_file))
    assert (pr.number, pr.base_sha) == (7, "base123")


def test_posts_diff_plan_comment(event_file: Path) -> None:
    seen: list[httpx.Request] = []
    code = run(make_env(event_file), client=fake_github(seen))

    assert code == 0
    body = posted_body(seen)
    assert body.startswith(COMMENT_TITLE)
    assert "`src/app.py`" in body
    assert "`package-lock.json`: matches ignore pattern" in body
    assert "`logo.png`: matches ignore pattern" in body
    assert all(r.headers["Authorization"] == f"Bearer {FAKE_TOKEN}" for r in seen)


def test_config_is_read_from_the_base_commit(event_file: Path) -> None:
    seen: list[httpx.Request] = []
    run(make_env(event_file), client=fake_github(seen, config_yaml="ignore: ['src/**']\n"))

    [config_request] = [r for r in seen if "contents" in r.url.path]
    assert config_request.url.params["ref"] == "base123"
    assert "`src/app.py`: matches ignore pattern `src/**`" in posted_body(seen)


def test_invalid_config_fails_with_a_clear_error(
    event_file: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    seen: list[httpx.Request] = []
    code = run(make_env(event_file), client=fake_github(seen, config_yaml="max_file: 3\n"))

    assert code == 1
    assert "max_file" in capsys.readouterr().out
    assert not [r for r in seen if r.method == "POST"]


def test_skips_other_events(event_file: Path) -> None:
    seen: list[httpx.Request] = []
    code = run(make_env(event_file, GITHUB_EVENT_NAME="push"), client=fake_github(seen))

    assert code == 0
    assert seen == []


def test_fails_clearly_without_token(event_file: Path) -> None:
    assert run(make_env(event_file, INPUT_GITHUB_TOKEN="")) == 1


def test_api_error_never_prints_the_token(
    event_file: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    seen: list[httpx.Request] = []
    code = run(make_env(event_file), client=fake_github(seen, files_status=403))

    output = capsys.readouterr().out
    assert code == 1
    assert "HTTP 403 when listing the changed files" in output
    assert FAKE_TOKEN not in output
