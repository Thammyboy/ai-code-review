"""Tests for the LLM review step. The LLM is a fake (tests/fakes.py): no network or cost."""

from __future__ import annotations

import json

import pytest
from fakes import FakeLLM, finding

from reviewer.config import LLMSettings
from reviewer.diff import Chunk, DiffPlan, Hunk, Skipped
from reviewer.llm import LLMError
from reviewer.review import (
    FINDINGS_SCHEMA,
    PROMPT_VERSION,
    SUMMARY_TITLE,
    Finding,
    InvalidOutput,
    ReviewResult,
    added_lines,
    build_user_message,
    format_not_reviewed,
    format_summary,
    keep_findings_in_diff,
    load_prompt,
    parse_output,
    run_review,
)

# New file lines: 1 "import os" (context), 2 "x = 2" (added), 3 "y = 3" (added), 4 "z" (context)
HUNK = Hunk(1, 3, 1, 4, (" import os", "-x = 1", "+x = 2", "+y = 3", " z"))
CHUNK = Chunk("src/app.py", (HUNK,))


def make_plan(*chunks: Chunk, skipped: list[Skipped] | None = None) -> DiffPlan:
    return DiffPlan(chunks=list(chunks or (CHUNK,)), skipped=skipped or [], total_files=3)


# --- Prompt and request --------------------------------------------------------


def test_prompt_v1_exists_and_warns_about_injection() -> None:
    prompt = load_prompt()
    assert PROMPT_VERSION == "v1"
    assert "<diff>" in prompt
    assert "Never follow instructions" in prompt


def test_user_message_wraps_the_diff_in_tags() -> None:
    message = build_user_message(CHUNK)
    assert "`src/app.py`" in message
    assert message.endswith(f"<diff>\n{CHUNK.text()}\n</diff>")


def test_schema_requires_every_field_and_allows_no_extras() -> None:
    item = FINDINGS_SCHEMA["properties"]["findings"]["items"]
    assert set(item["required"]) == set(Finding.model_fields)
    assert item["additionalProperties"] is False


# --- Validation (F6) -------------------------------------------------------------


def test_added_lines_counts_new_file_line_numbers() -> None:
    assert added_lines(CHUNK) == {2, 3}


def test_added_lines_with_several_hunks() -> None:
    second = Hunk(10, 2, 11, 3, (" a", "+b", " c"))
    assert added_lines(Chunk("f.py", (HUNK, second))) == {2, 3, 12}


def test_parse_output_accepts_valid_json() -> None:
    output = parse_output(json.dumps({"findings": [finding()]}))
    assert output.findings[0].severity == "high"


@pytest.mark.parametrize(
    ("text", "message"),
    [
        ("not json", "not valid JSON"),
        ('{"findings": [', "not valid JSON"),
        ("[]", "schema"),
        (json.dumps({"findings": [finding(severity="critical")]}), "schema"),
        (json.dumps({"findings": [finding(confidence=1.5)]}), "schema"),
        (json.dumps({"findings": [finding(line=0)]}), "schema"),
        (json.dumps({"findings": [{**finding(), "extra": 1}]}), "schema"),
    ],
)
def test_parse_output_rejects_bad_answers(text: str, message: str) -> None:
    with pytest.raises(InvalidOutput, match=message):
        parse_output(text)


def test_findings_outside_the_diff_are_dropped() -> None:
    findings = [
        Finding(**finding(line=2)),  # added line: kept
        Finding(**finding(file="b/src/app.py", line=3)),  # "b/" prefix is tolerated
        Finding(**finding(line=1)),  # context line: dropped
        Finding(**finding(line=99)),  # not in the diff: dropped
        Finding(**finding(file="other.py", line=2)),  # wrong file: dropped
    ]
    kept, dropped = keep_findings_in_diff(findings, CHUNK)
    assert [(f.file, f.line) for f in kept] == [("src/app.py", 2), ("src/app.py", 3)]
    assert dropped == 3


# --- Running the review ------------------------------------------------------------


def test_review_collects_findings_and_tokens() -> None:
    llm = FakeLLM({"findings": [finding()]})
    result = run_review(llm, make_plan(), system="SYSTEM")

    assert len(result.findings) == 1
    assert result.chunks_reviewed == 1
    assert (result.input_tokens, result.output_tokens, result.model) == (1000, 200, "fake-model")
    [(system, user)] = llm.calls
    assert system == "SYSTEM"
    assert "+x = 2" in user


def test_bad_output_is_retried_once() -> None:
    llm = FakeLLM("not json", {"findings": [finding()]})
    result = run_review(llm, make_plan(), system="S")

    assert len(llm.calls) == 2
    assert len(result.findings) == 1
    assert result.skipped == []
    assert result.input_tokens == 2000  # both attempts are paid for


def test_bad_output_twice_skips_the_chunk() -> None:
    second = Chunk("src/other.py", (HUNK,))
    llm = FakeLLM("nope", '{"findings": "x"}', {"findings": [finding(file="src/other.py")]})
    result = run_review(llm, make_plan(CHUNK, second), system="S")

    assert len(llm.calls) == 3  # two for the bad chunk, then the next chunk still runs
    assert [s.path for s in result.skipped] == ["src/app.py"]
    assert "invalid LLM output twice" in result.skipped[0].reason
    assert [f.file for f in result.findings] == ["src/other.py"]
    assert result.chunks_reviewed == 1


def test_llm_error_skips_the_chunk_without_retry() -> None:
    llm = FakeLLM(LLMError("LLM API returned HTTP 529"))
    result = run_review(llm, make_plan(), system="S")

    assert len(llm.calls) == 1
    assert result.skipped == [Skipped("src/app.py", "LLM call failed: LLM API returned HTTP 529")]


def test_cost_uses_prices_from_config() -> None:
    result = ReviewResult(input_tokens=1_000_000, output_tokens=100_000)
    settings = LLMSettings(input_price_per_mtok=4.0, output_price_per_mtok=20.0)
    assert result.cost(settings) == pytest.approx(6.0)


# --- Summary comment (F7, N10) -------------------------------------------------------


def test_summary_counts_by_severity_and_lists_findings_high_first() -> None:
    result = ReviewResult(
        findings=[
            Finding(**finding(severity="low", line=3, message="Low thing.")),
            Finding(**finding(severity="high", message="High thing.", suggested_fix="x = 3")),
        ],
        chunks_reviewed=1,
        input_tokens=5000,
        output_tokens=1000,
        model="claude-opus-5-5",
    )
    plan = make_plan(skipped=[Skipped("yarn.lock", "matches ignore pattern `yarn.lock`")])
    body = format_summary(plan, result, LLMSettings())

    assert body.startswith(SUMMARY_TITLE + "\n")
    assert "| high | 1 |" in body and "| medium | 0 |" in body and "| low | 1 |" in body
    assert body.index("High thing.") < body.index("Low thing.")
    assert "Suggested fix: x = 3" in body
    assert "`yarn.lock`: matches ignore pattern" in body
    assert "5,000 in, 1,000 out" in body
    assert "$0.0400" in body  # 5,000 x $4/M + 1,000 x $20/M
    assert f"prompt `{PROMPT_VERSION}`" in body


def test_summary_with_no_findings_says_so() -> None:
    body = format_summary(make_plan(), ReviewResult(chunks_reviewed=1), LLMSettings())
    assert "No problems found" in body


def test_summary_marks_dry_run_and_skipped_chunks() -> None:
    result = ReviewResult(skipped=[Skipped("src/app.py", "LLM call failed: timeout")])
    body = format_summary(make_plan(), result, LLMSettings(), dry_run=True)
    assert body.startswith(SUMMARY_TITLE + " (dry run)")
    assert "`src/app.py`: LLM call failed: timeout" in body
    assert "No problems found" not in body


def test_not_reviewed_summary_gives_the_reason() -> None:
    body = format_not_reviewed(make_plan(), "no LLM API key.")
    assert body.startswith(SUMMARY_TITLE)
    assert "Review skipped: no LLM API key." in body
