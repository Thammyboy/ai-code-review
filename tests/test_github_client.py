"""Tests for the GitHub client's milestone 2 calls, with a faked GitHub."""

from __future__ import annotations

import base64

import httpx
import pytest

from reviewer.github_client import FILES_PER_PAGE, GitHubClient


def client_for(handler: httpx.MockTransport) -> GitHubClient:
    return GitHubClient("fake-token", transport=handler)


def test_get_pr_files_follows_pagination() -> None:
    pages: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        page = int(request.url.params["page"])
        pages.append(request.url.params["page"])
        assert request.url.path == "/repos/octo/demo/pulls/7/files"
        assert request.url.params["per_page"] == str(FILES_PER_PAGE)
        count = FILES_PER_PAGE if page < 3 else 5
        return httpx.Response(200, json=[{"filename": f"f{page}-{i}"} for i in range(count)])

    files = client_for(httpx.MockTransport(handler)).get_pr_files("octo/demo", 7)

    assert pages == ["1", "2", "3"]
    assert len(files) == 2 * FILES_PER_PAGE + 5


def test_get_pr_files_raises_on_http_error() -> None:
    client = client_for(httpx.MockTransport(lambda request: httpx.Response(404)))
    with pytest.raises(httpx.HTTPStatusError):
        client.get_pr_files("octo/demo", 7)


def test_get_file_text_decodes_content() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/repos/octo/demo/contents/.ai-review.yml"
        assert request.url.params["ref"] == "abc"
        content = base64.b64encode(b"ignore: []\n").decode()
        return httpx.Response(200, json={"type": "file", "content": content})

    client = client_for(httpx.MockTransport(handler))
    assert client.get_file_text("octo/demo", ".ai-review.yml", "abc") == "ignore: []\n"


def test_get_file_text_returns_none_when_missing() -> None:
    client = client_for(httpx.MockTransport(lambda request: httpx.Response(404)))
    assert client.get_file_text("octo/demo", ".ai-review.yml", "abc") is None


def test_get_file_text_returns_none_for_a_folder() -> None:
    client = client_for(httpx.MockTransport(lambda request: httpx.Response(200, json=[])))
    assert client.get_file_text("octo/demo", ".ai-review.yml", "abc") is None
