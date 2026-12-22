"""Tests for the LLM review step. The LLM is a fake (tests/fakes.py): no network or cost."""

from __future__ import annotations

import json

import pytest
from fakes import FakeLLM, finding

from reviewer.config import LLMSettings, ReviewSettings
from reviewer.diff import Chunk, DiffPlan, Hunk, Skipped
from reviewer.llm import LLMError
from reviewer.review import (
    FINDINGS_SCHEMA,
    PROMPT_VERSION,
    Finding,
    InvalidOutput,
    ReviewResult,
    added_line_text,
    build_user_message,
    keep_findings_in_diff,
    load_prompt,
    parse_output,
    run_review,
    select_findings,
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


def test_added_lines_use_new_file_line_numbers() -> None:
    assert added_line_text(CHUNK) == {2: "x = 2", 3: "y = 3"}


def test_added_lines_with_several_hunks() -> None:
    second = Hunk(10, 2, 11, 3, (" a", "+b", " c"))
    assert set(added_line_text(Chunk("f.py", (HUNK, second)))) == {2, 3, 12}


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


# --- Thresholds (F9, N16) --------------------------------------------------------------


def make(**overrides: object) -> Finding:
    return Finding(**finding(**overrides))


def test_default_threshold_is_medium_severity() -> None:
    kept, below = select_findings(
        [make(severity="low"), make(severity="medium"), make(severity="high")], ReviewSettings()
    )
    assert [f.severity for f in kept] == ["high", "medium"]
    assert [f.severity for f in below] == ["low"]


def test_unsure_findings_are_held_back() -> None:
    settings = ReviewSettings(min_confidence=0.7)
    kept, below = select_findings([make(confidence=0.69), make(confidence=0.7)], settings)
    assert [f.confidence for f in kept] == [0.7]
    assert len(below) == 1


def test_review_remembers_the_text_of_each_line_with_a_finding() -> None:
    result = run_review(FakeLLM({"findings": [finding(line=2)]}), make_plan(), system="S")
    assert result.line_text == {("src/app.py", 2): "x = 2"}
