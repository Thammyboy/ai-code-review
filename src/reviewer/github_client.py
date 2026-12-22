"""A very small GitHub REST API client.

It reads a pull request's changed files, the repo's config file and earlier
comments, and it posts one review with inline comments plus one summary comment.
"""

from __future__ import annotations

import base64
from collections.abc import Sequence
from typing import Any

import httpx

GITHUB_API_URL = "https://api.github.com"

# GitHub returns at most 100 items per page and at most 3,000 files per PR.
FILES_PER_PAGE = 100
MAX_FILE_PAGES = 30


class GitHubClient:
    def __init__(
        self,
        token: str,
        api_url: str = GITHUB_API_URL,
        transport: httpx.BaseTransport | None = None,
    ) -> None:
        # The token goes only into the Authorization header. It is never logged.
        # `transport` lets tests swap in a fake network (httpx.MockTransport).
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
        response = self._client.post(
            f"/repos/{repo}/issues/{pr_number}/comments", json={"body": body}
        )
        response.raise_for_status()
        return str(response.json()["html_url"])

    def update_pr_comment(self, repo: str, comment_id: int, body: str) -> str:
        """Replace the text of an earlier comment and return its URL (F8)."""
        response = self._client.patch(
            f"/repos/{repo}/issues/comments/{comment_id}", json={"body": body}
        )
        response.raise_for_status()
        return str(response.json()["html_url"])

    def create_review(
        self, repo: str, pr_number: int, commit: str, body: str, comments: Sequence[dict[str, Any]]
    ) -> None:
        """Post inline comments together as one review, so people get one notification (F7).

        The event is always COMMENT: the bot never approves or blocks a pull request.
        """
        response = self._client.post(
            f"/repos/{repo}/pulls/{pr_number}/reviews",
            json={
                "commit_id": commit,
                "event": "COMMENT",
                "body": body,
                "comments": list(comments),
            },
        )
        response.raise_for_status()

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
            response = self._client.get(path, params={"per_page": FILES_PER_PAGE, "page": page})
            response.raise_for_status()
            batch = response.json()
            items.extend(batch)
            if len(batch) < FILES_PER_PAGE:
                break
        return items

    def get_file_text(self, repo: str, path: str, ref: str) -> str | None:
        """Return a text file's content at a commit, or None if it does not exist."""
        response = self._client.get(f"/repos/{repo}/contents/{path}", params={"ref": ref})
        if response.status_code == 404:
            return None
        response.raise_for_status()
        data = response.json()
        if not isinstance(data, dict) or data.get("type") != "file":
            return None
        return base64.b64decode(data["content"]).decode("utf-8")

    def close(self) -> None:
        self._client.close()
