"""Tests for the evaluation script and its labelled cases. No real LLM calls."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
import run_eval
from fakes import FakeLLM, finding
from run_eval import CaseResult, load_cases, make_patch, score

from reviewer.llm import LLMError
from reviewer.review import Finding, added_line_text

CASES = {case.name: case for case in load_cases()}


def make(line: int) -> Finding:
    return Finding(**finding(line=line))


def test_the_set_has_20_bugs_and_10_clean_changes() -> None:
    assert sum(case.has_bug for case in CASES.values()) == 20
    assert sum(not case.has_bug for case in CASES.values()) == 10


@pytest.mark.parametrize("name", CASES)
def test_labels_match_the_kind_of_case(name: str) -> None:
    case = CASES[name]
    assert case.has_bug == name.startswith("bug-")
    assert case.expected_lines <= set(added_line_text(case.chunk))


def test_patch_line_numbers_match_the_new_file() -> None:
    patch = make_patch("a\nb\nc\n", "a\nB\nc\nd\n")
    assert patch.splitlines() == ["@@ -1,3 +1,4 @@", " a", "-b", "+B", " c", "+d"]


def test_findings_near_the_label_are_hits() -> None:
    case = CASES["bug-01-sql-injection"]
    [line] = case.expected_lines
    assert case.is_hit(make(line)) and case.is_hit(make(line + 2))
    assert not case.is_hit(make(line + 3))


def test_score_counts_precision_and_recall() -> None:
    bug, other = CASES["bug-01-sql-injection"], CASES["bug-02-off-by-one"]
    clean = CASES["clean-01-parameterised-query"]
    results = [
        CaseResult(bug, hits=[make(1), make(2)], wrong=[make(9)]),
        CaseResult(other),
        CaseResult(clean, wrong=[make(1)]),
    ]
    total = score(results)
    assert total.precision == 0.5
    assert total.recall == 0.5


def test_no_findings_means_no_precision() -> None:
    assert score([CaseResult(CASES["clean-02-rename"])]).precision is None


def test_main_writes_the_report_and_passes_a_perfect_run(tmp_path: Path) -> None:
    answers: list[dict[str, Any]] = [
        {"findings": [finding(file=case.chunk.path, line=min(case.expected_lines))]}
        if case.has_bug
        else {"findings": []}
        for case in CASES.values()
    ]
    code = run_eval.main(["--output", str(tmp_path)], provider=FakeLLM(*answers))
    data = json.loads((tmp_path / "results.json").read_text())
    assert code == 0
    assert (data["precision"], data["recall"]) == (1.0, 1.0)
    assert "| 100% | 100% | 20 |" in (tmp_path / "report.md").read_text()


def test_main_fails_when_cases_get_no_answer(tmp_path: Path) -> None:
    code = run_eval.main(["--output", str(tmp_path)], provider=FakeLLM(LLMError("HTTP 500")))
    assert code == 1


def test_main_needs_a_key(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("LLM_API_KEY", raising=False)
    assert run_eval.main([]) == 2
