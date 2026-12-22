"""Tests for secret masking (N6). The fake secrets are joined at run time, so that
secret scanners don't report this file."""

from __future__ import annotations

import pytest

from reviewer.config import Config
from reviewer.diff import ChangedFile, plan_review
from reviewer.secrets import mask_line, mask_patch

RANDOM = "q7Zt3Lw9Xb2Vn6Rk1Ys8Dp4Hf5Gj0Mc"
SECRETS = {
    "AWS access key": "AKIA" + "IOSFODNN7EXAMPLE",
    "GitHub token": "ghp_" + "a1B2" * 9,
    "Stripe live key": "sk_live_" + RANDOM,
    "API key": "sk-ant-" + RANDOM,
    "Google API key": "AIza" + "Sy" + RANDOM + "xy",
    "Slack token": "xoxb-" + "123456789012-" + RANDOM,
    "JSON web token": "eyJ" + RANDOM + ".eyJ" + RANDOM + "." + RANDOM,
}


@pytest.mark.parametrize("kind", SECRETS)
def test_known_formats_are_masked(kind: str) -> None:
    masked, found = mask_line(f"value = {SECRETS[kind]} # note")
    assert found == kind
    assert masked == f"value = [MASKED {kind}] # note"


def test_random_values_given_to_a_secret_name_are_masked() -> None:
    masked, found = mask_line(f'  "db_password": "{RANDOM}",')
    assert found == "hard-coded secret"
    assert masked == '  "db_password": "[MASKED secret]",'


@pytest.mark.parametrize(
    "line",
    [
        'password = "change-me-please-now"',
        'token = os.environ["LLM_API_KEY"]',
        "LLM_API_KEY: ${{ secrets.LLM_API_KEY }}",
        "task-runner-with-a-very-long-name-here",
        "uses: actions/checkout@9c091bb21b7c1c1d1991bb908d89e4e9dddfe3e0",
    ],
)
def test_ordinary_lines_are_left_alone(line: str) -> None:
    assert mask_line(line) == (line, None)


def test_only_added_lines_are_reported_but_every_line_is_masked() -> None:
    key = SECRETS["AWS access key"]
    patch = f"@@ -1,2 +10,3 @@ def f({key}):\n a = '{key}'\n-b = '{key}'\n+c = 1\n+d = '{key}'"
    masked, hits = mask_patch("app.py", patch)
    assert key not in masked
    assert [(hit.line, hit.kind) for hit in hits] == [(12, "AWS access key")]


def test_a_private_key_is_masked_to_its_last_line() -> None:
    begin, end = "-----BEGIN RSA PRIVATE " + "KEY-----", "-----END RSA PRIVATE " + "KEY-----"
    patch = f"@@ -0,0 +1,5 @@\n+{begin}\n+MIIEow\n+AAAB\n+{end}\n+after = 1"
    masked, hits = mask_patch("key.pem", patch)
    assert masked.splitlines()[1:] == [
        "+[MASKED private key]",
        "+[MASKED]",
        "+[MASKED]",
        "+[MASKED]",
        "+after = 1",
    ]
    assert [(hit.line, hit.kind) for hit in hits] == [(1, "private key")]


def test_the_plan_never_holds_the_secret() -> None:
    key = SECRETS["GitHub token"]
    file = ChangedFile("app.py", "added", 1, 0, f"@@ -0,0 +1 @@\n+token = '{key}'")
    plan = plan_review([file], Config())
    assert key not in plan.chunks[0].text()
    assert [hit.path for hit in plan.secrets] == ["app.py"]
