"""Measure the review prompt on the labelled cases in `eval/cases` (N17).

Each case is a small change, given as the file before and after. A `bug-` case holds
one known problem and says which lines count as finding it. A `clean-` case holds none,
so anything the bot would post there is a false positive.

    LLM_API_KEY=... python eval/run_eval.py --output eval-results

It runs the same code as the bot, thresholds included, and scores what the bot would
have posted:

* precision: the share of posted findings that point at the known bug
* recall: the share of known bugs that were found

A finding counts as right when it is within `LINE_TOLERANCE` lines of a labelled line.
Everything else counts as wrong, even if it is a fair remark, so precision here is a
lower bound. Read the misses in the report before you change the prompt.

This calls the real LLM API and costs money.
"""

from __future__ import annotations

import argparse
import difflib
import json
import os
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

from reviewer.config import Config, parse_config
from reviewer.diff import ChangedFile, Chunk, DiffPlan, plan_review
from reviewer.llm import LLMProvider, make_provider
from reviewer.review import PROMPT_VERSION, Finding, added_line_text, run_review, select_findings

CASES_DIR = Path(__file__).parent / "cases"
LINE_TOLERANCE = 2


@dataclass(frozen=True)
class Case:
    name: str
    description: str
    chunk: Chunk
    expected_lines: frozenset[int]  # empty for a clean case

    @property
    def has_bug(self) -> bool:
        return bool(self.expected_lines)

    def is_hit(self, finding: Finding) -> bool:
        return any(abs(finding.line - line) <= LINE_TOLERANCE for line in self.expected_lines)


@dataclass
class CaseResult:
    case: Case
    hits: list[Finding] = field(default_factory=list)
    wrong: list[Finding] = field(default_factory=list)
    below: int = 0
    skipped: list[str] = field(default_factory=list)
    cost: float = 0.0


def make_patch(before: str, after: str) -> str:
    """A patch in the form GitHub returns: hunks only, no file headers."""
    diff = difflib.unified_diff(before.splitlines(), after.splitlines(), lineterm="", n=3)
    return "\n".join(list(diff)[2:])


def load_case(path: Path) -> Case:
    data: dict[str, Any] = yaml.safe_load(path.read_text(encoding="utf-8"))
    patch = make_patch(data["before"], data["after"])
    file = ChangedFile(
        path=data["path"],
        status="modified",
        additions=sum(line.startswith("+") for line in patch.splitlines()),
        deletions=sum(line.startswith("-") for line in patch.splitlines()),
        patch=patch,
    )
    [chunk] = plan_review([file], Config()).chunks
    lines = added_line_text(chunk)
    expected: set[int] = set()
    for text in data.get("expected_at", []):
        found = [number for number, line in lines.items() if text in line]
        if not found:
            raise ValueError(f"{path.name}: no added line contains {text!r}")
        expected.update(found)
    return Case(path.stem, data["description"], chunk, frozenset(expected))


def load_cases(folder: Path = CASES_DIR) -> list[Case]:
    return [load_case(path) for path in sorted(folder.glob("*.yaml"))]


def run_case(provider: LLMProvider, case: Case, config: Config) -> CaseResult:
    result = run_review(provider, DiffPlan(chunks=[case.chunk], total_files=1), config)
    kept, below = select_findings(result.findings, config.review)
    outcome = CaseResult(case, below=len(below), cost=result.cost(config.llm))
    outcome.skipped = [item.reason for item in result.skipped]
    for finding in kept:
        (outcome.hits if case.is_hit(finding) else outcome.wrong).append(finding)
    return outcome


@dataclass(frozen=True)
class Score:
    posted: int
    right: int
    bugs: int
    found: int
    skipped: int
    cost: float

    @property
    def precision(self) -> float | None:
        return self.right / self.posted if self.posted else None

    @property
    def recall(self) -> float | None:
        return self.found / self.bugs if self.bugs else None


def score(results: list[CaseResult]) -> Score:
    """Cases the LLM could not answer are left out of the counts and reported apart."""
    answered = [r for r in results if not r.skipped]
    return Score(
        posted=sum(len(r.hits) + len(r.wrong) for r in answered),
        right=sum(len(r.hits) for r in answered),
        bugs=sum(r.case.has_bug for r in answered),
        found=sum(bool(r.hits) for r in answered),
        skipped=len(results) - len(answered),
        cost=sum(r.cost for r in results),
    )


def percent(value: float | None) -> str:
    return "n/a" if value is None else f"{value:.0%}"


def format_report(results: list[CaseResult], total: Score, model: str) -> str:
    lines = [
        "# Prompt evaluation",
        "",
        f"Model `{model}`, prompt `{PROMPT_VERSION}`, {len(results)} cases.",
        "",
        "| Precision | Recall | Findings posted | Cases not answered | Cost |",
        "| --- | --- | --- | --- | --- |",
        f"| {percent(total.precision)} | {percent(total.recall)} | {total.posted} "
        f"| {total.skipped} | ${total.cost:.4f} |",
        "",
        "| Case | Right | Wrong | Below threshold | Result |",
        "| --- | --- | --- | --- | --- |",
    ]
    for r in results:
        if r.skipped:
            verdict = "not answered"
        elif r.case.has_bug and not r.hits:
            verdict = "missed"
        else:
            verdict = "false positive" if r.wrong else "ok"
        lines.append(f"| {r.case.name} | {len(r.hits)} | {len(r.wrong)} | {r.below} | {verdict} |")
    wrong = [(r.case.name, finding) for r in results for finding in r.wrong]
    if wrong:
        lines += ["", "## Findings counted as wrong", ""]
        lines += [
            f"- {name}, line {f.line}, {f.severity} {f.category} ({f.confidence:.2f}): {f.message}"
            for name, f in wrong
        ]
    return "\n".join(lines) + "\n"


def as_json(results: list[CaseResult], total: Score, model: str) -> dict[str, Any]:
    return {
        "model": model,
        "prompt": PROMPT_VERSION,
        "precision": total.precision,
        "recall": total.recall,
        "posted": total.posted,
        "skipped_cases": total.skipped,
        "cost_usd": round(total.cost, 6),
        "cases": [
            {
                "name": r.case.name,
                "hits": [f.model_dump() for f in r.hits],
                "wrong": [f.model_dump() for f in r.wrong],
                "below_threshold": r.below,
                "skipped": r.skipped,
            }
            for r in results
        ],
    }


def main(argv: list[str] | None = None, provider: LLMProvider | None = None) -> int:
    parser = argparse.ArgumentParser(description="Score the review prompt on the labelled cases.")
    parser.add_argument("--config", type=Path, help="an .ai-review.yml with the model and limits")
    parser.add_argument("--output", type=Path, default=Path("eval-results"))
    parser.add_argument("--min-precision", type=float, default=0.7)
    args = parser.parse_args(argv)

    config = parse_config(args.config.read_text(encoding="utf-8") if args.config else None)
    if provider is None:
        key = os.environ.get("LLM_API_KEY", "")
        if not key:
            print("Set LLM_API_KEY to run the evaluation.", file=sys.stderr)
            return 2
        provider = make_provider(key, config.llm)

    results = [run_case(provider, case, config) for case in load_cases()]
    total = score(results)
    report = format_report(results, total, config.llm.model)
    args.output.mkdir(parents=True, exist_ok=True)
    (args.output / "report.md").write_text(report, encoding="utf-8")
    data = json.dumps(as_json(results, total, config.llm.model), indent=2)
    (args.output / "results.json").write_text(data + "\n", encoding="utf-8")
    print(report)

    if total.skipped:
        print(f"{total.skipped} case(s) got no answer, so the score is incomplete.")
        return 1
    if total.precision is None or total.precision < args.min_precision:
        print(f"Precision {percent(total.precision)} is under {args.min_precision:.0%}.")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
