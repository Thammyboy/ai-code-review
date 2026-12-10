"""Entry point of the container action.

Milestone 3 ("First AI review"): when a pull request is opened or updated, fetch
its changed files, filter and chunk them (milestone 2), send each chunk to the
LLM with prompt v1, validate the JSON it returns, and post one summary comment.
In dry-run mode the summary is printed to the log and nothing is posted.

GitHub gives a Docker action everything it needs through environment variables:
  GITHUB_EVENT_NAME   which event started the workflow, e.g. "pull_request"
  GITHUB_EVENT_PATH   path to a JSON file with the full event payload
  GITHUB_REPOSITORY   "owner/repo"
  INPUT_GITHUB_TOKEN  the `github_token` input from action.yml
  INPUT_DRY_RUN       the `dry_run` input from action.yml ("true" or "false")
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

from reviewer.config import CONFIG_PATH, Config, ConfigError, parse_config
from reviewer.diff import ChangedFile, DiffPlan, plan_review
from reviewer.github_client import GitHubClient
from reviewer.llm import LLMProvider, make_provider
from reviewer.review import format_not_reviewed, format_summary, run_review

PLAN_TITLE = "AI code review: diff plan"


@dataclass(frozen=True)
class PullRequest:
    number: int
    base_sha: str


def read_event(event_path: str) -> PullRequest:
    """Read the pull request number and base commit from the event payload file."""
    payload = json.loads(Path(event_path).read_text(encoding="utf-8"))
    pr = payload["pull_request"]
    return PullRequest(number=int(pr["number"]), base_sha=str(pr["base"]["sha"]))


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
        step = "listing the changed files"
        files = [ChangedFile.from_api(item) for item in github.get_pr_files(repo, pr.number)]
        plan = plan_review(files, config)
        print(format_plan(plan))

        # N1: the key comes only from the environment and is never printed.
        api_key = env.get("LLM_API_KEY", "")
        if not plan.chunks:
            body = format_not_reviewed(plan, "nothing to review after filtering.")
        elif provider is None and not api_key:
            # N14: a missing key (for example on a fork PR) skips the review, it never fails the PR.
            print("::warning::LLM_API_KEY is not set, so the LLM review is skipped.")
            body = format_not_reviewed(plan, "no LLM API key (`LLM_API_KEY` secret) available.")
        else:
            llm = provider or make_provider(api_key, config.llm)
            result = run_review(llm, plan)
            body = format_summary(plan, result, config.llm, dry_run=dry_run)

        if dry_run:
            print("Dry run. The summary comment would be:")
            print(body)
            return 0
        step = "posting the comment"
        url = github.post_pr_comment(repo, pr.number, body)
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

    print(f"Posted comment: {url}")
    return 0


def main() -> None:
    sys.exit(run(os.environ))


if __name__ == "__main__":
    main()
