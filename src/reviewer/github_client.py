"""A very small GitHub REST API client.

Milestone 1: post a comment on a pull request.
Milestone 2: list a pull request's changed files and read the repo's config file.
Later milestones add review comments here.
"""

from __future__ import annotations

import base64
from typing import Any

import httpx

GITHUB_API_URL = "https://api.github.com"

# GitHub returns at most 100 files per page and at most 3,000 files per PR.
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

    def get_pr_files(self, repo: str, pr_number: int) -> list[dict[str, Any]]:
        """Return every changed file of a pull request, following pagination (F2).

        Each item has `filename`, `status`, `additions`, `deletions` and usually
        `patch` (the unified diff hunks). GitHub leaves `patch` out for binary
        files and very large diffs.
        """
        files: list[dict[str, Any]] = []
        for page in range(1, MAX_FILE_PAGES + 1):
            response = self._client.get(
                f"/repos/{repo}/pulls/{pr_number}/files",
                params={"per_page": FILES_PER_PAGE, "page": page},
            )
            response.raise_for_status()
            batch = response.json()
            files.extend(batch)
            if len(batch) < FILES_PER_PAGE:
                break
        return files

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
