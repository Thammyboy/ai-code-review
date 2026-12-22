"""Ask the LLM to review each chunk and validate what it says (F5, F6, F9).

For every chunk of the diff plan:

1. Build the request: the versioned prompt (`prompts/review_v1.md`) as the system
   prompt and the chunk's diff, wrapped in `<diff>` tags, as the user message (F5, N5).
2. Ask for JSON that matches `FINDINGS_SCHEMA`, then validate it again with
   pydantic. On bad output, retry once; if it is still bad, skip the chunk and
   say so in the summary (F6).
3. Drop findings that point at a different file or at a line that was not added
   in this chunk, so every finding can become an inline comment (F6).

`select_findings` then applies the severity and confidence thresholds (F9).
Turning findings into comments happens in `comments.py`.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from reviewer.config import LLMSettings, ReviewSettings
from reviewer.diff import Chunk, DiffPlan, Skipped
from reviewer.llm import LLMError, LLMProvider

PROMPT_VERSION = "v1"
PROMPTS_DIR = Path(__file__).resolve().parents[2] / "prompts"
SEVERITIES: tuple[str, ...] = ("high", "medium", "low")
MAX_ATTEMPTS = 2  # first try plus one retry on invalid output (F6)

# The JSON shape the model must return. Sent to the API as a structured-output
# schema, and checked again below with the `Finding` model.
FINDINGS_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "findings": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "file": {"type": "string"},
                    "line": {"type": "integer"},
                    "severity": {"type": "string", "enum": list(SEVERITIES)},
                    "category": {
                        "type": "string",
                        "enum": ["bug", "security", "performance", "style"],
                    },
                    "message": {"type": "string"},
                    "suggested_fix": {"type": "string"},
                    "confidence": {"type": "number"},
                },
                "required": [
                    "file",
                    "line",
                    "severity",
                    "category",
                    "message",
                    "suggested_fix",
                    "confidence",
                ],
                "additionalProperties": False,
            },
        }
    },
    "required": ["findings"],
    "additionalProperties": False,
}


class Finding(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    file: str = Field(min_length=1)
    line: int = Field(ge=1)
    severity: Literal["high", "medium", "low"]
    category: Literal["bug", "security", "performance", "style"]
    message: str = Field(min_length=1)
    suggested_fix: str = ""
    confidence: float = Field(ge=0, le=1)


class ReviewOutput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    findings: list[Finding]


class InvalidOutput(ValueError):
    """The model's answer is not valid JSON or does not match the schema."""


@dataclass
class ReviewResult:
    findings: list[Finding] = field(default_factory=list)
    skipped: list[Skipped] = field(default_factory=list)  # chunks the LLM did not review
    # The text of every line that has a finding, used to recognise it on the next push (F8).
    line_text: dict[tuple[str, int], str] = field(default_factory=dict)
    chunks_reviewed: int = 0
    dropped: int = 0  # findings that pointed outside the diff
    input_tokens: int = 0
    output_tokens: int = 0
    model: str = ""

    def cost(self, settings: LLMSettings) -> float:
        """Estimated US dollars, from the prices in the config (N9, N10)."""
        return (
            self.input_tokens * settings.input_price_per_mtok
            + self.output_tokens * settings.output_price_per_mtok
        ) / 1_000_000


# --- Prompt -----------------------------------------------------------------


def load_prompt(version: str = PROMPT_VERSION, prompts_dir: Path = PROMPTS_DIR) -> str:
    return (prompts_dir / f"review_{version}.md").read_text(encoding="utf-8")


def build_user_message(chunk: Chunk) -> str:
    return (
        f"Review this part of the pull request: `{chunk.label}`.\n\n<diff>\n{chunk.text()}\n</diff>"
    )


# --- Validation -------------------------------------------------------------


def added_line_text(chunk: Chunk) -> dict[int, str]:
    """The lines this chunk adds (the `+` lines): new-file line number to text."""
    lines: dict[int, str] = {}
    for hunk in chunk.hunks:
        number = hunk.new_start
        for line in hunk.lines:
            if line.startswith("+"):
                lines[number] = line[1:]
                number += 1
            elif line.startswith(" ") or line == "":
                number += 1  # context line (GitHub may strip the space of an empty one)
            # "-" lines and "\ No newline" markers do not exist in the new file
    return lines


def parse_output(text: str) -> ReviewOutput:
    """Parse and validate the model's answer, or raise InvalidOutput (F6)."""
    try:
        data = json.loads(text)
    except json.JSONDecodeError as error:
        raise InvalidOutput(f"not valid JSON ({error.msg})") from error
    try:
        return ReviewOutput.model_validate(data)
    except ValidationError as error:
        problems = error.error_count()
        raise InvalidOutput(f"does not match the schema ({problems} problem(s))") from error


def keep_findings_in_diff(findings: list[Finding], chunk: Chunk) -> tuple[list[Finding], int]:
    """Keep findings on a line this chunk adds; return them and how many were dropped (F6)."""
    allowed = added_line_text(chunk)
    path = chunk.path
    kept = [
        finding
        for finding in findings
        if finding.file.removeprefix("b/") == path and finding.line in allowed
    ]
    kept = [finding.model_copy(update={"file": path}) for finding in kept]
    return kept, len(findings) - len(kept)


# --- Thresholds --------------------------------------------------------------


def select_findings(
    findings: list[Finding], settings: ReviewSettings
) -> tuple[list[Finding], list[Finding]]:
    """Split into findings worth posting, most important first, and the rest (F9, N16)."""
    lowest = SEVERITIES.index(settings.min_severity)
    kept: list[Finding] = []
    below: list[Finding] = []
    for finding in findings:
        severe = SEVERITIES.index(finding.severity) <= lowest
        sure = finding.confidence >= settings.min_confidence
        (kept if severe and sure else below).append(finding)
    kept.sort(key=lambda f: (SEVERITIES.index(f.severity), -f.confidence, f.file, f.line))
    return kept, below


# --- Running the review ------------------------------------------------------


def review_chunk(provider: LLMProvider, system: str, chunk: Chunk, result: ReviewResult) -> None:
    """Review one chunk and add its findings, tokens and any skip reason to `result`."""
    user = build_user_message(chunk)
    problem = ""
    for attempt in range(1, MAX_ATTEMPTS + 1):
        try:
            response = provider.complete(system, user, FINDINGS_SCHEMA)
        except LLMError as error:
            print(f"::warning::Skipped {chunk.label}: {error}.")
            result.skipped.append(Skipped(chunk.label, f"LLM call failed: {error}"))
            return
        result.input_tokens += response.input_tokens
        result.output_tokens += response.output_tokens
        result.model = response.model
        try:
            output = parse_output(response.text)
        except InvalidOutput as error:
            problem = str(error)
            print(f"Attempt {attempt} for {chunk.label}: answer {problem}.")
            continue
        kept, dropped = keep_findings_in_diff(output.findings, chunk)
        result.findings.extend(kept)
        text = added_line_text(chunk)
        result.line_text.update({(f.file, f.line): text[f.line] for f in kept})
        result.dropped += dropped
        result.chunks_reviewed += 1
        if dropped:
            print(f"{chunk.label}: dropped {dropped} finding(s) that pointed outside the diff.")
        return
    print(f"::warning::Skipped {chunk.label}: the answer {problem}, twice.")
    result.skipped.append(Skipped(chunk.label, f"invalid LLM output twice: {problem}"))


def run_review(provider: LLMProvider, plan: DiffPlan, system: str | None = None) -> ReviewResult:
    """Send every chunk of the plan to the LLM, one at a time."""
    system = system if system is not None else load_prompt()
    result = ReviewResult()
    for chunk in plan.chunks:
        print(f"Reviewing {chunk.label} (about {chunk.tokens:,} tokens)")
        review_chunk(provider, system, chunk, result)
    return result
