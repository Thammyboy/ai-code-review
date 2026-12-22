"""Tests for turning findings into comments: markers, dedup, the cap and the summary."""

from __future__ import annotations

from typing import Any

import pytest
from fakes import finding

from reviewer.comments import (
    SUMMARY_MARKER,
    SUMMARY_TITLE,
    Earlier,
    Placement,
    find_summary,
    finding_id,
    finding_place,
    format_inline,
    format_not_reviewed,
    format_summary,
    inline_payload,
    place_findings,
    read_earlier,
    safe_markdown,
)
from reviewer.config import LLMSettings
from reviewer.diff import Chunk, DiffPlan, Hunk, Skipped
from reviewer.review import PROMPT_VERSION, Finding, ReviewResult

BOT = "github-actions[bot]"
CHUNK = Chunk("src/app.py", (Hunk(1, 1, 1, 2, (" import os", "+x = 2")),))


def make(**overrides: Any) -> Finding:
    return Finding(**finding(**overrides))


def comment(id: int, body: str, login: str = BOT, **extra: Any) -> dict[str, Any]:
    return {"id": id, "body": body, "user": {"login": login}, **extra}


def make_plan(skipped: list[Skipped] | None = None) -> DiffPlan:
    return DiffPlan(chunks=[CHUNK], skipped=skipped or [], total_files=3)


# --- Dedup (F8) ---------------------------------------------------------------------


def test_a_posted_finding_is_recognised_on_the_next_run() -> None:
    first = make(line=2, message="Bad thing.")
    earlier = read_earlier([comment(1, format_inline(first, "x = 2"))], BOT)

    moved = make(line=40, message="Bad thing.")  # code was added above it
    assert earlier.has(moved, "    x = 2")
    reworded = make(line=2, message="This is a bad thing to do.")
    assert earlier.has(reworded, "x = 2")


def test_a_changed_line_or_another_file_counts_as_new() -> None:
    earlier = read_earlier([comment(1, format_inline(make(), "x = 2"))], BOT)
    assert not earlier.has(make(), "x = 3")
    assert not earlier.has(make(file="src/other.py"), "x = 2")
    assert not earlier.has(make(category="security", message="Something else."), "x = 2")


def test_markers_typed_by_other_people_do_not_count() -> None:
    body = format_inline(make(), "x = 2")
    earlier = read_earlier([comment(1, body, login="mallory")], BOT)
    assert not earlier.has(make(), "x = 2")
    assert find_summary([comment(2, SUMMARY_MARKER, login="mallory")], BOT) is None


def test_find_summary_returns_the_comment_to_edit() -> None:
    comments = [comment(1, "hi", login="dana"), comment(2, f"text\n{SUMMARY_MARKER}")]
    assert find_summary(comments, BOT) == 2


def test_comments_by_deleted_accounts_are_ignored() -> None:
    assert find_summary([{"id": 1, "body": SUMMARY_MARKER, "user": None}], BOT) is None


# --- Feedback (F12) -----------------------------------------------------------------


def test_thumbs_down_and_wrong_replies_are_counted_once_per_comment() -> None:
    body = format_inline(make(), "x = 2")
    comments = [
        comment(1, body, reactions={"-1": 2}),
        comment(2, body, reactions={"-1": 1}),
        comment(3, body, reactions={"-1": 0, "+1": 1}),
        comment(4, body),
        comment(5, "/ai-review wrong, this is on purpose", login="dana", in_reply_to_id=2),
        comment(6, " /AI-review  Wrong", login="dana", in_reply_to_id=3),
        comment(7, "not wrong", login="dana", in_reply_to_id=4),
        comment(8, "/ai-review wrong", login="dana", in_reply_to_id=99),
    ]
    earlier = read_earlier(comments, BOT)
    assert (earlier.comments, earlier.marked_wrong) == (4, 3)


# --- The cap (N18) ------------------------------------------------------------------


def test_findings_over_the_cap_go_to_the_summary() -> None:
    findings = [make(line=n, message=f"Problem {n}.") for n in range(1, 13)]
    result = ReviewResult(line_text={("src/app.py", n): f"line {n}" for n in range(1, 13)})
    earlier = Earlier(ids={finding_id(findings[0], "line 1")})

    placement = place_findings(findings, result, earlier, max_inline=10)

    assert [f.line for f in placement.repeated] == [1]
    assert [f.line for f in placement.inline] == list(range(2, 12))
    assert [f.line for f in placement.summary_only] == [12]


# --- Markdown -----------------------------------------------------------------------


def test_inline_payload_points_at_the_new_side_of_the_line() -> None:
    payload = inline_payload(make(line=2, suggested_fix="x = 3"), "x = 2")
    assert (payload["path"], payload["line"], payload["side"]) == ("src/app.py", 2, "RIGHT")
    assert payload["body"].startswith("**high** (bug): x is never used.")
    assert "**Suggested fix:** x = 3" in payload["body"]
    assert f"place={finding_place(make(), 'x = 2')}" in payload["body"]


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("ping @octocat", "ping @\u200boctocat"),
        ("![x](https://evil.example/p.png)", "!\\[x](https://evil.example/p.png)"),
        ("<details>hidden", "&lt;details>hidden"),
        ("use `@cache` and `a < b`", "use `@cache` and `a < b`"),
        ("```python\n@cache\n```", "```python\n@cache\n```"),
        (f"`{SUMMARY_MARKER}`", "`<! -- ai-review:summary -->`"),
    ],
)
def test_model_text_is_made_harmless(text: str, expected: str) -> None:
    assert safe_markdown(text) == expected


def test_summary_has_counts_cost_and_the_reason_for_each_skip() -> None:
    low, high = make(severity="low", line=3, message="Low thing."), make(message="High thing.")
    result = ReviewResult(
        chunks_reviewed=1, input_tokens=5000, output_tokens=1000, model="claude-opus-5-5"
    )
    placement = Placement(inline=[high], summary_only=[low], below=2)
    plan = make_plan([Skipped("yarn.lock", "matches ignore pattern `yarn.lock`")])
    body = format_summary(plan, result, placement, LLMSettings(), Earlier(comments=4))

    assert body.startswith(SUMMARY_TITLE + "\n")
    assert body.endswith(SUMMARY_MARKER)
    assert "| high | 1 |" in body and "| medium | 0 |" in body and "| low | 1 |" in body
    assert "New inline comments: **1**" in body
    assert "Low thing." in body and "High thing." not in body  # the high one is inline
    assert "2 finding(s) below the threshold" in body
    assert "Marked wrong so far: **0** of **4**" in body
    assert "`yarn.lock`: matches ignore pattern" in body
    assert "5,000 in, 1,000 out" in body
    assert "$0.0400" in body  # 5,000 x $4/M + 1,000 x $20/M
    assert f"prompt `{PROMPT_VERSION}`" in body


def test_summary_with_no_findings_says_so() -> None:
    body = format_summary(make_plan(), ReviewResult(chunks_reviewed=1), Placement(), LLMSettings())
    assert "No problems found" in body


def test_summary_marks_dry_run_and_skipped_chunks() -> None:
    result = ReviewResult(skipped=[Skipped("src/app.py", "LLM call failed: timeout")])
    body = format_summary(make_plan(), result, Placement(), LLMSettings(), dry_run=True)
    assert body.startswith(SUMMARY_TITLE + " (dry run)")
    assert "`src/app.py`: LLM call failed: timeout" in body
    assert "No problems found" not in body


def test_not_reviewed_summary_gives_the_reason_and_can_be_edited_later() -> None:
    body = format_not_reviewed("no LLM API key.", make_plan())
    assert body.startswith(SUMMARY_TITLE)
    assert "Review skipped: no LLM API key." in body
    assert body.endswith(SUMMARY_MARKER)
