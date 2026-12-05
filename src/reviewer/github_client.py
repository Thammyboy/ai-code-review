"""A very small GitHub REST API client.

Milestone 1 only needs one call: post a comment on a pull request.
Later milestones add more methods here (fetch the diff, post review comments).
"""

from __future__ import annotations

import httpx

GITHUB_API_URL = "https://api.github.com"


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

    def close(self) -> None:
        self._client.close()
