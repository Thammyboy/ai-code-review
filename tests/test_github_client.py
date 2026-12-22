"""Tests for the GitHub client's milestone 2 calls, with a faked GitHub."""

from __future__ import annotations

import base64
import time

import httpx
import pytest

from reviewer.github_client import FILES_PER_PAGE, GitHubClient


def client_for(handler: httpx.MockTransport) -> GitHubClient:
    return GitHubClient("fake-token", transport=handler, sleep=lambda seconds: None)


def retrying_client(*responses: httpx.Response | Exception) -> tuple[GitHubClient, list[float]]:
    """A client that gets these answers in turn, and the waits it made between them."""
    answers, waits = iter(responses), list[float]()

    def handler(request: httpx.Request) -> httpx.Response:
        answer = next(answers)
        if isinstance(answer, Exception):
            raise answer
        return answer

    transport = httpx.MockTransport(handler)
    return GitHubClient("fake-token", transport=transport, sleep=waits.append), waits


OK = httpx.Response(200, json=[])
CREATED = httpx.Response(201, json={"html_url": "https://github.com/c"})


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


# --- Retries (N12) ------------------------------------------------------------------


def test_server_errors_are_retried_with_growing_waits() -> None:
    client, waits = retrying_client(*[httpx.Response(502)] * 3, OK)
    assert client.get_pr_files("octo/demo", 7) == []
    assert [0.5 <= waits[0] <= 1, 1 <= waits[1] <= 2, 2 <= waits[2] <= 4] == [True] * 3


def test_gives_up_after_three_retries() -> None:
    client, waits = retrying_client(*[httpx.Response(500)] * 5)
    with pytest.raises(httpx.HTTPStatusError):
        client.get_pr_files("octo/demo", 7)
    assert len(waits) == 3


@pytest.mark.parametrize("status", [429, 403])
def test_retry_after_is_honoured(status: int) -> None:
    client, waits = retrying_client(httpx.Response(status, headers={"retry-after": "7"}), OK)
    client.get_pr_files("octo/demo", 7)
    assert waits == [7]


def test_waits_for_the_rate_limit_to_reset() -> None:
    headers = {"x-ratelimit-remaining": "0", "x-ratelimit-reset": str(time.time() + 20)}
    client, waits = retrying_client(httpx.Response(403, headers=headers), OK)
    client.get_pr_files("octo/demo", 7)
    assert 19 <= waits[0] <= 21


def test_does_not_wait_longer_than_a_minute() -> None:
    client, waits = retrying_client(httpx.Response(429, headers={"retry-after": "3600"}))
    with pytest.raises(httpx.HTTPStatusError):
        client.get_pr_files("octo/demo", 7)
    assert waits == []


def test_a_plain_403_is_not_retried() -> None:
    client, waits = retrying_client(httpx.Response(403))
    with pytest.raises(httpx.HTTPStatusError):
        client.get_pr_files("octo/demo", 7)
    assert waits == []


def test_a_comment_is_not_posted_twice() -> None:
    """After a 502 the comment may exist, so only clear rejections are retried."""
    client, waits = retrying_client(httpx.Response(502))
    with pytest.raises(httpx.HTTPStatusError):
        client.post_pr_comment("octo/demo", 7, "hi")
    assert waits == []

    client, waits = retrying_client(httpx.Response(429, headers={"retry-after": "1"}), CREATED)
    assert client.post_pr_comment("octo/demo", 7, "hi") == "https://github.com/c"


def test_network_errors_are_retried_for_reads_only() -> None:
    client, waits = retrying_client(httpx.ConnectError("x"), OK)
    client.get_pr_files("octo/demo", 7)
    assert len(waits) == 1

    client, waits = retrying_client(httpx.ReadTimeout("x"))
    with pytest.raises(httpx.ReadTimeout):
        client.post_pr_comment("octo/demo", 7, "hi")
