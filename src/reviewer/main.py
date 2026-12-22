"""Entry point of the container action.

When a pull request is opened or updated: fetch its changed files, filter and chunk
them, send each chunk to the LLM, validate the findings, then post the new ones as
inline comments and update one summary comment. In dry-run mode the comments are
printed to the log and nothing is posted.

The bot never fails a pull request's checks because of its own problems (N14). When it
can't review, it says why in the log, the job summary and, if it can, a comment.

GitHub gives a Docker action everything it needs through environment variables:
  GITHUB_EVENT_NAME   which event started the workflow, e.g. "pull_request"
  GITHUB_EVENT_PATH   path to a JSON file with the full event payload
  GITHUB_REPOSITORY   "owner/repo"
  INPUT_GITHUB_TOKEN  the `github_token` input from action.yml
  INPUT_DRY_RUN       the `dry_run` input from action.yml ("true" or "false")
  INPUT_BOT_LOGIN     the `bot_login` input: who the bot's comments are posted as
  GITHUB_RUN_ID       the workflow run, put on every log line (N20)
  GITHUB_STEP_SUMMARY file whose Markdown GitHub shows on the run's page (F10)
  LLM_API_KEY         the LLM key, from the workflow's `env:` and an Actions secret (N1)
"""

from __future__ import annotations

import json
import os
import secrets
import sys
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

import httpx

from reviewer.comments import (
    SUMMARY_MARKER,
    find_summary,
    format_not_reviewed,
    format_summary,
    inline_payload,
    place_findings,
    read_earlier,
)
from reviewer.config import CONFIG_PATH, Config, ConfigError, parse_config
from reviewer.diff import ChangedFile, DiffPlan, plan_review
from reviewer.github_client import GitHubClient
from reviewer.llm import LLMProvider, make_provider
from reviewer.log import RunLog
from reviewer.review import ReviewResult, run_review, select_findings

DEFAULT_BOT_LOGIN = "github-actions[bot]"  # who GITHUB_TOKEN posts as


@dataclass(frozen=True)
class PullRequest:
    number: int
    base_sha: str
    head_sha: str
    draft: bool = False
    head_repo: str = ""  # empty if the fork was deleted


def read_event(event_path: str) -> PullRequest:
    """Read what the bot needs to know about the pull request from the event payload."""
    payload = json.loads(Path(event_path).read_text(encoding="utf-8"))
    pr = payload["pull_request"]
    return PullRequest(
        number=int(pr["number"]),
        base_sha=str(pr["base"]["sha"]),
        head_sha=str(pr["head"]["sha"]),
        draft=bool(pr.get("draft")),
        head_repo=str((pr["head"].get("repo") or {}).get("full_name", "")),
    )


def load_config(github: GitHubClient, repo: str, base_sha: str, log: RunLog) -> Config:
    """Read `.ai-review.yml` from the PR's base commit, not from the PR itself.

    Reading it from the base means a pull request cannot change its own review
    settings, for example to ignore the file it is trying to sneak in.
    """
    text = github.get_file_text(repo, CONFIG_PATH, base_sha)
    log.event("config", source="defaults" if text is None else CONFIG_PATH)
    return parse_config(text)


def is_true(value: str | None) -> bool:
    return (value or "").strip().lower() in ("1", "true", "yes", "on")


def print_untrusted(text: str) -> None:
    """Print model text without letting a line such as `::error::` act as a command."""
    token = secrets.token_hex(16)
    print(f"::stop-commands::{token}\n{text}\n::{token}::", flush=True)


def write_job_summary(path: str | None, body: str, log: RunLog) -> None:
    """Show the review on the workflow run's page, with how long it took (F10)."""
    if not path:
        return
    text = body.replace(SUMMARY_MARKER, "").rstrip()
    try:
        with open(path, "a", encoding="utf-8") as file:
            file.write(f"{text}\n\nTime taken: {log.seconds:.0f} seconds.\n")
    except OSError as error:
        log.event("job_summary_failed", level="warning", error=type(error).__name__)


@dataclass
class Run:
    """One review of one pull request."""

    github: GitHubClient
    repo: str
    pr: PullRequest
    login: str
    dry_run: bool
    log: RunLog
    step: str = "starting"  # what the bot was doing, for error messages

    def review(self, api_key: str, provider: LLMProvider | None) -> str | None:
        """Review the pull request. Returns the summary, or None if there is nothing to say."""
        self.step = "reading the config"
        try:
            config = load_config(self.github, self.repo, self.pr.base_sha, self.log)
        except ConfigError as error:
            self.log.problem("bad_config", str(error), level="error")
            return format_not_reviewed(str(error))
        if self.pr.draft and not config.review.review_drafts:
            self.log.event("skipped", reason="draft pull request")
            return None

        self.step = "listing the changed files"
        items = self.github.get_pr_files(self.repo, self.pr.number)
        plan = plan_review([ChangedFile.from_api(item) for item in items], config)
        self.log.event(
            "plan",
            changed_files=plan.total_files,
            files=len(plan.files),
            chunks=len(plan.chunks),
            estimated_tokens=plan.tokens,
            masked_secrets=len(plan.secrets),
            skipped=[f"{item.path}: {item.reason}" for item in plan.skipped],
        )
        if not plan.chunks:
            return format_not_reviewed("nothing to review after filtering.", plan)
        if provider is None and not api_key:
            self.log.problem("no_api_key", "LLM_API_KEY is not set, so the review is skipped.")
            return format_not_reviewed("no LLM API key (`LLM_API_KEY` secret) available.", plan)

        llm = provider or make_provider(api_key, config.llm)
        result = run_review(llm, plan, config, log=self.log)
        self.step = "posting the inline comments"
        return self.publish(plan, result, config)

    def publish(self, plan: DiffPlan, result: ReviewResult, config: Config) -> str:
        """Post the new findings inline and return the text of the summary comment."""
        findings, below = select_findings(result.findings, config.review)
        earlier = read_earlier(
            self.github.list_review_comments(self.repo, self.pr.number), self.login
        )
        placement = place_findings(findings, result, earlier, config.review.max_inline_comments)
        placement.below = len(below)

        comments = [inline_payload(f, result.line_text[f.file, f.line]) for f in placement.inline]
        if self.dry_run:
            for comment in comments:
                where = f"{comment['path']}:{comment['line']}"
                print_untrusted(f"Would comment on {where}:\n{comment['body']}\n")
        elif comments:
            title = f"AI code review: {len(comments)} new comment(s). See the summary comment."
            try:
                self.github.create_review(
                    self.repo, self.pr.number, self.pr.head_sha, title, comments
                )
            except httpx.HTTPStatusError as error:
                if error.response.status_code != 422:
                    raise
                # GitHub rejects the whole review if one line is no longer in the diff, for
                # example after a force-push during the run. Use the summary instead.
                self.log.problem(
                    "inline_refused", "GitHub refused the inline comments; see the summary."
                )
                placement.summary_only = [*placement.inline, *placement.summary_only]
                placement.inline = []
        self.log.event(
            "review_done",
            inline=len(placement.inline),
            repeated=len(placement.repeated),
            summary_only=len(placement.summary_only),
            below_threshold=placement.below,
            marked_wrong=earlier.marked_wrong,
            input_tokens=result.input_tokens,
            output_tokens=result.output_tokens,
            cost_usd=round(result.cost(config.llm), 6),
            seconds=round(self.log.seconds, 2),
        )
        return format_summary(plan, result, placement, config.llm, earlier, self.dry_run)

    def post_summary(self, body: str) -> str:
        """Edit the bot's summary comment if there is one, otherwise post it (F8)."""
        self.step = "posting the summary comment"
        comments = self.github.list_pr_comments(self.repo, self.pr.number)
        comment_id = find_summary(comments, self.login)
        if comment_id is None:
            return self.github.post_pr_comment(self.repo, self.pr.number, body)
        return self.github.update_pr_comment(self.repo, comment_id, body)


def run(
    env: Mapping[str, str],
    client: GitHubClient | None = None,
    provider: LLMProvider | None = None,
) -> int:
    """Do the work and return a process exit code (0 means success).

    `env`, `client` and `provider` are parameters so tests can pass fakes instead
    of touching real environment variables, the GitHub API or the LLM API.
    """
    log = RunLog(env.get("GITHUB_RUN_ID") or "local")
    event_name = env.get("GITHUB_EVENT_NAME", "")
    if event_name != "pull_request":
        print(f"Event is '{event_name}', not 'pull_request'. Nothing to do.")
        return 0
    token = env.get("INPUT_GITHUB_TOKEN", "")
    if not token:  # a mistake in the workflow file, so this one does fail
        log.problem("no_token", "No GitHub token. Pass `github_token` to the action.", "error")
        return 1

    repo = env["GITHUB_REPOSITORY"]
    pr = read_event(env["GITHUB_EVENT_PATH"])
    dry_run = is_true(env.get("INPUT_DRY_RUN"))
    summary_path = env.get("GITHUB_STEP_SUMMARY")
    log.event("start", repo=repo, pull_request=pr.number, dry_run=dry_run)
    if pr.head_repo.lower() != repo.lower():
        # N2: runs for forks get no secrets and a read-only token, so there is nothing to do.
        reason = "pull requests from forks are not reviewed, because they get no secrets."
        log.problem("fork", f"Review skipped: {reason}", level="notice")
        write_job_summary(summary_path, format_not_reviewed(reason), log)
        return 0

    api_url = env.get("GITHUB_API_URL", "https://api.github.com")
    github = client or GitHubClient(token, api_url=api_url)
    login = env.get("INPUT_BOT_LOGIN") or DEFAULT_BOT_LOGIN
    job = Run(github, repo, pr, login, dry_run, log)
    body: str | None = None
    try:
        # N1: the key comes only from the environment and is never printed.
        body = job.review(env.get("LLM_API_KEY", ""), provider)
        if body and dry_run:
            print_untrusted(f"Dry run. The summary comment would be:\n{body}")
        elif body:
            log.event("posted", url=job.post_summary(body))
    except httpx.HTTPStatusError as error:
        # Log only the status code, never the request (it holds the token).
        status = error.response.status_code
        hint = " Check the workflow's `permissions` block." if status == 403 else ""
        log.problem("github_error", f"GitHub API returned HTTP {status} when {job.step}.{hint}")
    except httpx.TransportError as error:
        name = type(error).__name__
        log.problem("github_error", f"Could not reach GitHub when {job.step} ({name}).")
    finally:
        if client is None:
            github.close()
    if body:
        write_job_summary(summary_path, body, log)
    return 0


def main() -> None:
    try:
        code = run(os.environ)
    except Exception as error:  # N14: a bug in the bot must not fail the pull request
        # Only the type: the message or traceback could hold diff text.
        RunLog(os.environ.get("GITHUB_RUN_ID") or "local").problem(
            "crash", f"The review stopped because of a bug in the bot ({type(error).__name__})."
        )
        code = 0
    sys.stdout.flush()
    # Not sys.exit: that waits for LLM requests that are past the run's time limit.
    os._exit(code)


if __name__ == "__main__":
    main()
