"""Tests for the action's entry point. No real network: httpx.MockTransport fakes GitHub
and FakeLLM (tests/fakes.py) fakes the LLM."""

from __future__ import annotations

import base64
import json
from pathlib import Path
from typing import Any

import httpx
import pytest
from fakes import FakeLLM, finding

from reviewer.comments import SUMMARY_MARKER, SUMMARY_TITLE, format_inline
from reviewer.github_client import GitHubClient
from reviewer.llm import LLMError
from reviewer.main import DEFAULT_BOT_LOGIN, read_event, run
from reviewer.review import Finding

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


def write_event(path: Path, **overrides: Any) -> None:
    head = {"sha": "head456", "repo": {"full_name": "octo/demo"}}
    pr = {"number": 7, "draft": False, "base": {"sha": "base123"}, "head": head}
    path.write_text(json.dumps({"action": "opened", "pull_request": {**pr, **overrides}}))


@pytest.fixture
def event_file(tmp_path: Path) -> Path:
    path = tmp_path / "event.json"
    write_event(path)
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
    files: list[dict[str, Any]] | None = None,
    comment_status: int = 201,
    review_status: int = 200,
    issue_comments: list[dict[str, Any]] | None = None,
    review_comments: list[dict[str, Any]] | None = None,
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
            return httpx.Response(files_status, json=files or PR_FILES)
        if path.endswith("/pulls/7/comments"):
            return httpx.Response(200, json=review_comments or [])
        if path.endswith("/pulls/7/reviews"):
            return httpx.Response(review_status, json={})
        if path.endswith("/issues/7/comments") and request.method == "GET":
            return httpx.Response(200, json=issue_comments or [])
        if path.endswith("/issues/7/comments") or "/issues/comments/" in path:
            return httpx.Response(
                comment_status, json={"html_url": "https://github.com/octo/demo/pull/7#c1"}
            )
        return httpx.Response(500)

    transport = httpx.MockTransport(handler)
    return GitHubClient(FAKE_TOKEN, transport=transport, sleep=lambda seconds: None)


def writes(seen: list[httpx.Request]) -> list[str]:
    return [f"{r.method} {r.url.path}" for r in seen if r.method != "GET"]


def posted_body(seen: list[httpx.Request]) -> str:
    """The text of the summary comment, whether it was posted or edited."""
    [comment] = [r for r in seen if r.method != "GET" and "/issues/" in r.url.path]
    return str(json.loads(comment.content)["body"])


def posted_review(seen: list[httpx.Request]) -> dict[str, Any]:
    [review] = [r for r in seen if r.url.path.endswith("/reviews")]
    return dict(json.loads(review.content))


def test_read_event_reads_number_and_base(event_file: Path) -> None:
    pr = read_event(str(event_file))
    assert (pr.number, pr.base_sha, pr.head_sha, pr.draft) == (7, "base123", "head456", False)


def test_posts_inline_comments_and_one_summary(event_file: Path) -> None:
    seen: list[httpx.Request] = []
    llm = FakeLLM({"findings": [finding(line=2, message="x changed without a test.")]})
    code = run(make_env(event_file), client=fake_github(seen), provider=llm)

    assert code == 0
    assert len(llm.calls) == 1  # one chunk: src/app.py
    assert "+x = 2" in llm.calls[0][1]
    body = posted_body(seen)
    assert body.startswith(SUMMARY_TITLE + "\n")
    assert "| high | 1 |" in body
    review = posted_review(seen)
    assert (review["commit_id"], review["event"]) == ("head456", "COMMENT")
    [inline] = review["comments"]
    assert (inline["path"], inline["line"], inline["side"]) == ("src/app.py", 2, "RIGHT")
    assert "x changed without a test." in inline["body"]
    assert "`package-lock.json`: matches ignore pattern" in body
    assert "`logo.png`: matches ignore pattern" in body
    assert all(r.headers["Authorization"] == f"Bearer {FAKE_TOKEN}" for r in seen)


def test_second_push_edits_the_summary_and_repeats_nothing(event_file: Path) -> None:
    bot = {"login": DEFAULT_BOT_LOGIN}
    old = format_inline(Finding(**finding(message="First wording.")), "x = 2")
    seen: list[httpx.Request] = []
    github = fake_github(
        seen,
        issue_comments=[{"id": 55, "body": SUMMARY_MARKER, "user": bot}],
        review_comments=[{"id": 9, "body": old, "user": bot, "reactions": {"-1": 1}}],
    )
    llm = FakeLLM({"findings": [finding(message="Second wording.")]})

    assert run(make_env(event_file), client=github, provider=llm) == 0
    assert writes(seen) == ["PATCH /repos/octo/demo/issues/comments/55"]
    assert "Already commented on an earlier push: **1**" in posted_body(seen)
    assert "Marked wrong so far: **1** of **1**" in posted_body(seen)


def test_refused_inline_comments_move_to_the_summary(event_file: Path) -> None:
    seen: list[httpx.Request] = []
    llm = FakeLLM({"findings": [finding(message="Still worth saying.")]})
    code = run(make_env(event_file), client=fake_github(seen, review_status=422), provider=llm)

    assert code == 0
    assert "`src/app.py` line 2: Still worth saying." in posted_body(seen)


def test_low_severity_findings_are_not_posted(event_file: Path) -> None:
    seen: list[httpx.Request] = []
    llm = FakeLLM({"findings": [finding(severity="low", message="Nitpick.")]})
    run(make_env(event_file), client=fake_github(seen), provider=llm)

    assert writes(seen) == ["POST /repos/octo/demo/issues/7/comments"]
    assert "Nitpick." not in posted_body(seen)
    assert "1 finding(s) below the threshold" in posted_body(seen)


def test_drafts_are_skipped_unless_configured(event_file: Path) -> None:
    write_event(event_file, draft=True)
    seen: list[httpx.Request] = []
    llm = FakeLLM()
    assert run(make_env(event_file), client=fake_github(seen), provider=llm) == 0
    assert llm.calls == [] and writes(seen) == []

    config = "review:\n  review_drafts: true\n"
    run(make_env(event_file), client=fake_github(seen, config_yaml=config), provider=llm)
    assert len(llm.calls) == 1


def test_dry_run_prints_the_summary_and_posts_nothing(
    event_file: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    seen: list[httpx.Request] = []
    llm = FakeLLM({"findings": [finding(message="Dry run finding.")]})
    code = run(make_env(event_file, INPUT_DRY_RUN="true"), client=fake_github(seen), provider=llm)

    output = capsys.readouterr().out
    assert code == 0
    assert writes(seen) == []
    assert "Would comment on src/app.py:2" in output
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


def test_invalid_config_is_explained_in_the_comment(
    event_file: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    seen: list[httpx.Request] = []
    code = run(make_env(event_file), client=fake_github(seen, config_yaml="max_file: 3\n"))

    assert code == 0  # N14: say what is wrong, but don't fail every pull request
    assert "max_file" in capsys.readouterr().out
    assert "Review skipped: .ai-review.yml has invalid settings" in posted_body(seen)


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
    assert code == 0
    assert "HTTP 403 when listing the changed files" in output
    assert FAKE_TOKEN not in output


@pytest.mark.parametrize("repo", [{"full_name": "stranger/demo"}, None])
def test_fork_pull_requests_are_skipped_without_any_request(
    event_file: Path, tmp_path: Path, repo: dict[str, str] | None
) -> None:
    write_event(event_file, head={"sha": "head456", "repo": repo})
    seen: list[httpx.Request] = []
    llm = FakeLLM()
    summary = tmp_path / "summary.md"
    env = make_env(event_file, GITHUB_STEP_SUMMARY=str(summary), LLM_API_KEY=FAKE_LLM_KEY)

    assert run(env, client=fake_github(seen), provider=llm) == 0
    assert seen == [] and llm.calls == []
    assert "pull requests from forks are not reviewed" in summary.read_text()


def test_job_summary_shows_the_review_and_the_time(event_file: Path, tmp_path: Path) -> None:
    summary = tmp_path / "summary.md"
    env = make_env(event_file, GITHUB_STEP_SUMMARY=str(summary))
    run(env, client=fake_github([]), provider=FakeLLM({"findings": [finding()]}))

    text = summary.read_text()
    assert "| high | 1 |" in text and "Time taken:" in text
    assert SUMMARY_MARKER not in text


def test_logs_are_json_with_the_run_id_and_no_code(
    event_file: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    env = make_env(event_file, GITHUB_RUN_ID="4242")
    llm = FakeLLM({"findings": [finding(message="A secret opinion.")]})
    run(env, client=fake_github([]), provider=llm)

    output = capsys.readouterr().out
    records = [json.loads(line) for line in output.splitlines()]  # every line is JSON
    assert {r["run_id"] for r in records} == {"4242"}
    names = [r["event"] for r in records]
    assert names == ["start", "config", "plan", "chunk_done", "review_done", "posted"]
    assert "x = 2" not in output and "A secret opinion." not in output


def test_a_secret_in_the_diff_is_masked_and_reported(
    event_file: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    key = "AKIA" + "IOSFODNN7EXAMPLE"
    patch = f'@@ -1 +1,2 @@\n import os\n+KEY = "{key}"'
    file = {"filename": "src/app.py", "status": "modified", "additions": 1, "patch": patch}
    seen: list[httpx.Request] = []
    llm = FakeLLM()
    run(make_env(event_file), client=fake_github(seen, files=[file]), provider=llm)

    assert "[MASKED AWS access key]" in llm.calls[0][1]
    [inline] = posted_review(seen)["comments"]
    assert inline["line"] == 2 and "an AWS access key" in inline["body"]
    everything = str(llm.calls) + capsys.readouterr().out + str([r.content for r in seen])
    assert key not in everything


def test_an_unreachable_github_does_not_fail_the_check(
    event_file: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("no route")

    transport = httpx.MockTransport(handler)
    client = GitHubClient(FAKE_TOKEN, transport=transport, sleep=lambda seconds: None)
    assert run(make_env(event_file), client=client, provider=FakeLLM()) == 0
    assert "Could not reach GitHub when reading the config" in capsys.readouterr().out


def test_a_crash_exits_with_success_and_hides_the_details(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    import reviewer.main as main_module

    def broken(env: object) -> int:
        raise RuntimeError("text from the diff")

    codes: list[int] = []
    monkeypatch.setattr(main_module, "run", broken)
    monkeypatch.setattr(main_module.os, "_exit", codes.append)
    main_module.main()

    output = capsys.readouterr().out
    assert codes == [0]
    assert "RuntimeError" in output and "text from the diff" not in output
