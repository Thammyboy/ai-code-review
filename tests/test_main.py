"""Tests for the action's entry point. No real network: httpx.MockTransport fakes GitHub
and FakeLLM (tests/fakes.py) fakes the LLM."""

from __future__ import annotations

import base64
import json
from pathlib import Path

import httpx
import pytest
from fakes import FakeLLM, finding

from reviewer.github_client import GitHubClient
from reviewer.llm import LLMError
from reviewer.main import read_event, run
from reviewer.review import SUMMARY_TITLE

FAKE_TOKEN = "fake-token-for-tests"
FAKE_LLM_KEY = "sk-fake-llm-key-for-tests"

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


def test_posts_one_summary_comment_with_findings(event_file: Path) -> None:
    seen: list[httpx.Request] = []
    llm = FakeLLM({"findings": [finding(line=2, message="x changed without a test.")]})
    code = run(make_env(event_file), client=fake_github(seen), provider=llm)

    assert code == 0
    assert len(llm.calls) == 1  # one chunk: src/app.py
    assert "+x = 2" in llm.calls[0][1]
    body = posted_body(seen)
    assert body.startswith(SUMMARY_TITLE + "\n")
    assert "| high | 1 |" in body
    assert "`src/app.py` line 2: x changed without a test." in body
    assert "`package-lock.json`: matches ignore pattern" in body
    assert "`logo.png`: matches ignore pattern" in body
    assert all(r.headers["Authorization"] == f"Bearer {FAKE_TOKEN}" for r in seen)


def test_dry_run_prints_the_summary_and_posts_nothing(
    event_file: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    seen: list[httpx.Request] = []
    llm = FakeLLM({"findings": [finding(message="Dry run finding.")]})
    code = run(make_env(event_file, INPUT_DRY_RUN="true"), client=fake_github(seen), provider=llm)

    output = capsys.readouterr().out
    assert code == 0
    assert not [r for r in seen if r.method == "POST"]
    assert SUMMARY_TITLE + " (dry run)" in output
    assert "Dry run finding." in output


def test_missing_llm_key_skips_the_review_but_succeeds(
    event_file: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    seen: list[httpx.Request] = []
    code = run(make_env(event_file), client=fake_github(seen))  # no LLM_API_KEY, no provider

    assert code == 0
    assert "LLM_API_KEY is not set" in capsys.readouterr().out
    assert "Review skipped: no LLM API key" in posted_body(seen)


def test_llm_outage_never_fails_the_pr(event_file: Path) -> None:
    seen: list[httpx.Request] = []
    llm = FakeLLM(LLMError("LLM API returned HTTP 500"))
    code = run(make_env(event_file), client=fake_github(seen), provider=llm)

    assert code == 0
    assert "`src/app.py`: LLM call failed: LLM API returned HTTP 500" in posted_body(seen)


def test_llm_key_is_never_printed(
    event_file: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """N1: run the real provider wiring with a fake SDK call and check the log for the key."""
    import reviewer.main as main_module

    captured: dict[str, str] = {}

    def fake_make_provider(api_key: str, settings: object) -> FakeLLM:
        captured["key"] = api_key
        return FakeLLM({"findings": [finding()]})

    monkeypatch.setattr(main_module, "make_provider", fake_make_provider)
    seen: list[httpx.Request] = []
    env = make_env(event_file, LLM_API_KEY=FAKE_LLM_KEY, INPUT_DRY_RUN="true")
    code = run(env, client=fake_github(seen))

    output = capsys.readouterr().out
    assert code == 0
    assert captured["key"] == FAKE_LLM_KEY
    assert FAKE_LLM_KEY not in output
    assert FAKE_TOKEN not in output


def test_config_is_read_from_the_base_commit(event_file: Path) -> None:
    seen: list[httpx.Request] = []
    run(
        make_env(event_file),
        client=fake_github(seen, config_yaml="ignore: ['src/**']\n"),
        provider=FakeLLM(),
    )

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
    code = run(make_env(event_file), client=fake_github(seen, files_status=403), provider=FakeLLM())

    output = capsys.readouterr().out
    assert code == 1
    assert "HTTP 403 when listing the changed files" in output
    assert FAKE_TOKEN not in output
