"""Entry point of the container action.

When a pull request is opened or updated: fetch its changed files, filter and chunk
them, send each chunk to the LLM, validate the findings, then post the new ones as
inline comments and update one summary comment. In dry-run mode the comments are
printed to the log and nothing is posted.

GitHub gives a Docker action everything it needs through environment variables:
  GITHUB_EVENT_NAME   which event started the workflow, e.g. "pull_request"
  GITHUB_EVENT_PATH   path to a JSON file with the full event payload
  GITHUB_REPOSITORY   "owner/repo"
  INPUT_GITHUB_TOKEN  the `github_token` input from action.yml
  INPUT_DRY_RUN       the `dry_run` input from action.yml ("true" or "false")
  INPUT_BOT_LOGIN     the `bot_login` input: who the bot's comments are posted as
  LLM_API_KEY         the LLM key, from the workflow's `env:` and an Actions secret (N1)
"""

from __future__ import annotations

import json
import os
import sys
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

import httpx

from reviewer.comments import (
    Earlier,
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
from reviewer.review import ReviewResult, run_review, select_findings

PLAN_TITLE = "AI code review: diff plan"
DEFAULT_BOT_LOGIN = "github-actions[bot]"  # who GITHUB_TOKEN posts as


@dataclass(frozen=True)
class PullRequest:
    number: int
    base_sha: str
    head_sha: str
    draft: bool = False


def read_event(event_path: str) -> PullRequest:
    """Read what the bot needs to know about the pull request from the event payload."""
    payload = json.loads(Path(event_path).read_text(encoding="utf-8"))
    pr = payload["pull_request"]
    return PullRequest(
        number=int(pr["number"]),
        base_sha=str(pr["base"]["sha"]),
        head_sha=str(pr["head"]["sha"]),
        draft=bool(pr.get("draft")),
    )


def load_config(github: GitHubClient, repo: str, base_sha: str) -> Config:
    """Read `.ai-review.yml` from the PR's base commit, not from the PR itself.

    Reading it from the base means a pull request cannot change its own review
    settings, for example to ignore the file it is trying to sneak in.
    """
    text = github.get_file_text(repo, CONFIG_PATH, base_sha)
    if text is None:
        print(f"No {CONFIG_PATH} on the base branch. Using the defaults.")
    else:
        print(f"Using {CONFIG_PATH} from the base branch.")
    return parse_config(text)


def format_plan(plan: DiffPlan) -> str:
    """Markdown of the diff plan, printed to the log before the review."""
    lines = [
        PLAN_TITLE,
        "",
        f"Changed files: **{plan.total_files}**. "
        f"Would review **{len(plan.files)}** in **{len(plan.chunks)}** chunk(s), "
        f"about **{plan.tokens:,}** tokens.",
    ]
    if plan.chunks:
        lines += ["", "| Chunk | Hunks | Tokens (est.) |", "| --- | --- | --- |"]
        lines += [
            f"| `{chunk.label}` | {len(chunk.hunks)} | {chunk.tokens:,} |" for chunk in plan.chunks
        ]
    if plan.skipped:
        lines += ["", f"<details><summary>Skipped ({len(plan.skipped)})</summary>", ""]
        lines += [f"- `{item.path}`: {item.reason}" for item in plan.skipped]
        lines += ["", "</details>"]
    return "\n".join(lines)


def is_true(value: str | None) -> bool:
    return (value or "").strip().lower() in ("1", "true", "yes", "on")


def post_summary(github: GitHubClient, repo: str, pr: PullRequest, body: str, login: str) -> str:
    """Edit the bot's summary comment if there is one, otherwise post it (F8)."""
    comment_id = find_summary(github.list_pr_comments(repo, pr.number), login)
    if comment_id is None:
        return github.post_pr_comment(repo, pr.number, body)
    return github.update_pr_comment(repo, comment_id, body)


def publish(
    github: GitHubClient,
    repo: str,
    pr: PullRequest,
    plan: DiffPlan,
    result: ReviewResult,
    config: Config,
    login: str,
    dry_run: bool,
) -> str:
    """Post the new findings inline and return the text of the summary comment."""
    findings, below = select_findings(result.findings, config.review)
    earlier: Earlier = read_earlier(github.list_review_comments(repo, pr.number), login)
    placement = place_findings(findings, result, earlier, config.review.max_inline_comments)
    placement.below = len(below)

    comments = [inline_payload(f, result.line_text[f.file, f.line]) for f in placement.inline]
    if dry_run:
        for comment in comments:
            print(f"Would comment on {comment['path']}:{comment['line']}:\n{comment['body']}\n")
    elif comments:
        title = f"AI code review: {len(comments)} new comment(s). See the summary comment."
        try:
            github.create_review(repo, pr.number, pr.head_sha, title, comments)
        except httpx.HTTPStatusError as error:
            if error.response.status_code != 422:
                raise
            # GitHub rejects the whole review if one line is no longer in the diff, for
            # example after a force-push during the run. Keep the findings in the summary.
            print("::warning::GitHub refused the inline comments, so they go in the summary.")
            placement.summary_only = [*placement.inline, *placement.summary_only]
            placement.inline = []
    return format_summary(plan, result, placement, config.llm, earlier, dry_run)


def run(
    env: Mapping[str, str],
    client: GitHubClient | None = None,
    provider: LLMProvider | None = None,
) -> int:
    """Do the work and return a process exit code (0 means success).

    `env`, `client` and `provider` are parameters so tests can pass fakes instead
    of touching real environment variables, the GitHub API or the LLM API.
    """
    event_name = env.get("GITHUB_EVENT_NAME", "")
    if event_name != "pull_request":
        print(f"Event is '{event_name}', not 'pull_request'. Nothing to do.")
        return 0

    token = env.get("INPUT_GITHUB_TOKEN", "")
    if not token:
        print("::error::No GitHub token. Pass `github_token` to the action.")
        return 1

    login = env.get("INPUT_BOT_LOGIN") or DEFAULT_BOT_LOGIN
    dry_run = is_true(env.get("INPUT_DRY_RUN"))
    repo = env["GITHUB_REPOSITORY"]
    pr = read_event(env["GITHUB_EVENT_PATH"])
    mode = " (dry run: nothing is posted)" if dry_run else ""
    print(f"Reviewing {repo} PR #{pr.number}{mode}")

    own_client = client is None
    api_url = env.get("GITHUB_API_URL", "https://api.github.com")
    github = client or GitHubClient(token, api_url=api_url)
    step = "reading the config"
    try:
        config = load_config(github, repo, pr.base_sha)
        if pr.draft and not config.review.review_drafts:
            print("Draft pull request. The review runs when it is marked ready.")
            return 0
        step = "listing the changed files"
        files = [ChangedFile.from_api(item) for item in github.get_pr_files(repo, pr.number)]
        plan = plan_review(files, config)
        print(format_plan(plan))

        # N1: the key comes only from the environment and is never printed.
        api_key = env.get("LLM_API_KEY", "")
        if not plan.chunks:
            body = format_not_reviewed("nothing to review after filtering.", plan)
        elif provider is None and not api_key:
            # N14: a missing key (for example on a fork PR) skips the review, it never fails the PR.
            print("::warning::LLM_API_KEY is not set, so the LLM review is skipped.")
            body = format_not_reviewed("no LLM API key (`LLM_API_KEY` secret) available.", plan)
        else:
            llm = provider or make_provider(api_key, config.llm)
            result = run_review(llm, plan)
            step = "posting the inline comments"
            body = publish(github, repo, pr, plan, result, config, login, dry_run)

        if dry_run:
            print("Dry run. The summary comment would be:")
            print(body)
            return 0
        step = "posting the summary comment"
        url = post_summary(github, repo, pr, body, login)
    except ConfigError as error:
        print(f"::error::{error}")
        return 1
    except httpx.HTTPStatusError as error:
        # Print only the status code, never the request (it holds the token).
        status = error.response.status_code
        print(f"::error::GitHub API returned HTTP {status} when {step}.")
        if status == 403:
            print(
                "Hint: the workflow needs `permissions: contents: read` and "
                "`pull-requests: write`, and PRs from forks only get a read-only token."
            )
        return 1
    finally:
        if own_client:
            github.close()

    print(f"Summary comment: {url}")
    return 0


def main() -> None:
    sys.exit(run(os.environ))


if __name__ == "__main__":
    main()
