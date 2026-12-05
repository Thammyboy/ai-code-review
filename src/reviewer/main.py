"""Entry point of the container action.

Milestone 1 ("Hello, Action"): when a pull request is opened or updated,
post "Hello from the bot" as a comment on it.

GitHub gives a Docker action everything it needs through environment variables:
  GITHUB_EVENT_NAME   which event started the workflow, e.g. "pull_request"
  GITHUB_EVENT_PATH   path to a JSON file with the full event payload
  GITHUB_REPOSITORY   "owner/repo"
  INPUT_GITHUB_TOKEN  the `github_token` input from action.yml
"""

from __future__ import annotations

import json
import os
import sys
from collections.abc import Mapping
from pathlib import Path

import httpx

from reviewer.github_client import GitHubClient

HELLO_MESSAGE = "Hello from the bot :wave:"


def get_pr_number(event_path: str) -> int:
    """Read the pull request number from the event payload file."""
    payload = json.loads(Path(event_path).read_text(encoding="utf-8"))
    return int(payload["pull_request"]["number"])


def run(env: Mapping[str, str], client: GitHubClient | None = None) -> int:
    """Do the work and return a process exit code (0 means success).

    `env` and `client` are parameters so tests can pass fakes instead of
    touching real environment variables or the real GitHub API.
    """
    event_name = env.get("GITHUB_EVENT_NAME", "")
    if event_name != "pull_request":
        print(f"Event is '{event_name}', not 'pull_request'. Nothing to do.")
        return 0

    token = env.get("INPUT_GITHUB_TOKEN", "")
    if not token:
        print("::error::No GitHub token. Pass `github_token` to the action.")
        return 1

    repo = env["GITHUB_REPOSITORY"]
    pr_number = get_pr_number(env["GITHUB_EVENT_PATH"])
    print(f"Commenting on {repo} PR #{pr_number}")

    own_client = client is None
    api_url = env.get("GITHUB_API_URL", "https://api.github.com")
    github = client or GitHubClient(token, api_url=api_url)
    try:
        url = github.post_pr_comment(repo, pr_number, HELLO_MESSAGE)
    except httpx.HTTPStatusError as error:
        # Print only the status code, never the request (it holds the token).
        status = error.response.status_code
        print(f"::error::GitHub API returned HTTP {status} when posting the comment.")
        if status == 403:
            print(
                "Hint: the workflow needs `permissions: pull-requests: write`, "
                "and PRs from forks only get a read-only token."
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
