"""A very small GitHub REST API client.

It reads a pull request's changed files, the repo's config file and earlier
comments, and it posts one review with inline comments plus one summary comment.
"""

from __future__ import annotations

import base64
import random
import time
from collections.abc import Callable, Sequence
from typing import Any

import httpx

GITHUB_API_URL = "https://api.github.com"

# GitHub returns at most 100 items per page and at most 3,000 files per PR.
FILES_PER_PAGE = 100
MAX_FILE_PAGES = 30


MAX_RETRIES = 3
MAX_WAIT_SECONDS = 60.0  # if GitHub asks for longer than this, give up instead


def backoff(attempt: int) -> float:
    """Exponential backoff with jitter: up to 1, 2, then 4 seconds, and at least half that."""
    return float(2**attempt * random.uniform(0.5, 1))


def _number(text: str | None) -> float | None:
    try:
        return max(float(text or ""), 0.0)
    except ValueError:
        return None


def retry_wait(method: str, response: httpx.Response, attempt: int) -> float | None:
    """Seconds to wait before trying again, or None if a retry would not help.

    GitHub answers 403 as well as 429 when a rate limit is hit. A POST is not retried
    on 500, 502 or 504: the comment may have been created, and a retry would post it twice.
    """
    status, headers = response.status_code, response.headers
    asked = _number(headers.get("retry-after"))
    exhausted = headers.get("x-ratelimit-remaining") == "0"
    if status == 429 or (status == 403 and (asked is not None or exhausted)):
        if asked is not None:
            return asked
        reset = _number(headers.get("x-ratelimit-reset"))
        if exhausted and reset is not None:
            return max(reset - time.time(), 0.0) + 1
        return MAX_WAIT_SECONDS  # GitHub's advice when it gives no time
    if status == 503 or (status >= 500 and method != "POST"):
        return backoff(attempt) if asked is None else asked
    return None


class GitHubClient:
    def __init__(
        self,
        token: str,
        api_url: str = GITHUB_API_URL,
        transport: httpx.BaseTransport | None = None,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        # The token goes only into the Authorization header. It is never logged.
        # `transport` and `sleep` let tests swap in a fake network and clock.
        self._sleep = sleep
        self._client = httpx.Client(
            base_url=api_url,
            headers={
                "Authorization": f"Bearer {token}",
                "Accept": "application/vnd.github+json",
                "X-GitHub-Api-Version": "2022-11-28",
                "User-Agent": "ai-code-review-bot",
            },
            timeout=30.0,
            transport=transport,
        )

    def post_pr_comment(self, repo: str, pr_number: int, body: str) -> str:
        """Post a comment on a pull request and return the comment's URL.

        On GitHub a pull request is also an issue, so the plain (non-inline)
        comment endpoint is the issues one.
        """
        response = self._request(
            "POST", f"/repos/{repo}/issues/{pr_number}/comments", json={"body": body}
        )
        return str(response.json()["html_url"])

    def update_pr_comment(self, repo: str, comment_id: int, body: str) -> str:
        """Replace the text of an earlier comment and return its URL (F8)."""
        response = self._request(
            "PATCH", f"/repos/{repo}/issues/comments/{comment_id}", json={"body": body}
        )
        return str(response.json()["html_url"])

    def create_review(
        self, repo: str, pr_number: int, commit: str, body: str, comments: Sequence[dict[str, Any]]
    ) -> None:
        """Post inline comments together as one review, so people get one notification (F7).

        The event is always COMMENT: the bot never approves or blocks a pull request.
        """
        self._request(
            "POST",
            f"/repos/{repo}/pulls/{pr_number}/reviews",
            json={
                "commit_id": commit,
                "event": "COMMENT",
                "body": body,
                "comments": list(comments),
            },
        )

    def list_pr_comments(self, repo: str, pr_number: int) -> list[dict[str, Any]]:
        """The plain comments in the pull request's conversation."""
        return self._get_pages(f"/repos/{repo}/issues/{pr_number}/comments")

    def list_review_comments(self, repo: str, pr_number: int) -> list[dict[str, Any]]:
        """The inline comments on the diff, replies included."""
        return self._get_pages(f"/repos/{repo}/pulls/{pr_number}/comments")

    def get_pr_files(self, repo: str, pr_number: int) -> list[dict[str, Any]]:
        """Return every changed file of a pull request, following pagination (F2).

        Each item has `filename`, `status`, `additions`, `deletions` and usually
        `patch` (the unified diff hunks). GitHub leaves `patch` out for binary
        files and very large diffs.
        """
        return self._get_pages(f"/repos/{repo}/pulls/{pr_number}/files")

    def _get_pages(self, path: str) -> list[dict[str, Any]]:
        items: list[dict[str, Any]] = []
        for page in range(1, MAX_FILE_PAGES + 1):
            response = self._request("GET", path, params={"per_page": FILES_PER_PAGE, "page": page})
            batch = response.json()
            items.extend(batch)
            if len(batch) < FILES_PER_PAGE:
                break
        return items

    def get_file_text(self, repo: str, path: str, ref: str) -> str | None:
        """Return a text file's content at a commit, or None if it does not exist."""
        try:
            response = self._request("GET", f"/repos/{repo}/contents/{path}", params={"ref": ref})
        except httpx.HTTPStatusError as error:
            if error.response.status_code == 404:
                return None
            raise
        data = response.json()
        if not isinstance(data, dict) or data.get("type") != "file":
            return None
        return base64.b64decode(data["content"]).decode("utf-8")

    def _request(self, method: str, path: str, **kwargs: Any) -> httpx.Response:
        """Send a request, retrying rate limits and server errors (N12)."""
        for attempt in range(MAX_RETRIES + 1):
            last = attempt == MAX_RETRIES
            try:
                response = self._client.request(method, path, **kwargs)
            except httpx.TransportError:
                if last or method == "POST":
                    raise
                self._sleep(backoff(attempt))
                continue
            wait = retry_wait(method, response, attempt)
            if wait is None or last or wait > MAX_WAIT_SECONDS:
                response.raise_for_status()
                return response
            self._sleep(wait)
        raise AssertionError("unreachable")  # pragma: no cover

    def close(self) -> None:
        self._client.close()
