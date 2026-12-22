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
Chunks are reviewed a few at a time (N13), inside a cost budget (N9) and a time limit
(N14). Secrets that were masked in the diff are added as findings of their own (N6).
Turning findings into comments happens in `comments.py`.
"""

from __future__ import annotations

import json
import time
from collections.abc import Sequence
from concurrent.futures import ThreadPoolExecutor, wait
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from reviewer.budget import Budget
from reviewer.config import Config, LLMSettings, ReviewSettings
from reviewer.diff import Chunk, DiffPlan, Skipped
from reviewer.llm import LLMError, LLMProvider
from reviewer.log import RunLog
from reviewer.secrets import SecretHit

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


def token_cost(settings: LLMSettings, input_tokens: int, output_tokens: int) -> float:
    return (
        input_tokens * settings.input_price_per_mtok
        + output_tokens * settings.output_price_per_mtok
    ) / 1_000_000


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
        return token_cost(settings, self.input_tokens, self.output_tokens)


# --- Prompt -----------------------------------------------------------------


def load_prompt(version: str = PROMPT_VERSION, prompts_dir: Path = PROMPTS_DIR) -> str:
    return (prompts_dir / f"review_{version}.md").read_text(encoding="utf-8")


def build_user_message(chunk: Chunk) -> str:
    # A "</diff>" inside the diff must not look like the end of the untrusted part (N5).
    diff = chunk.text().replace("</diff>", "<\\/diff>")
    return f"Review this part of the pull request: `{chunk.label}`.\n\n<diff>\n{diff}\n</diff>"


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


@dataclass
class ChunkOutcome:
    """What reviewing one chunk gave. Each worker thread fills in its own."""

    findings: list[Finding] = field(default_factory=list)
    skipped: str = ""  # the reason, if the chunk was not reviewed
    dropped: int = 0
    attempts: int = 0
    input_tokens: int = 0
    output_tokens: int = 0
    model: str = ""

    def cost(self, settings: LLMSettings) -> float:
        return token_cost(settings, self.input_tokens, self.output_tokens)


def review_chunk(
    provider: LLMProvider, system: str, chunk: Chunk, budget: Budget, settings: LLMSettings
) -> ChunkOutcome:
    """Review one chunk, trying once more if the answer is not valid (F6)."""
    user = build_user_message(chunk)
    outcome = ChunkOutcome()
    most = token_cost(settings, provider.count_tokens(system, user), settings.max_output_tokens)
    while outcome.attempts < MAX_ATTEMPTS:
        if not budget.reserve(most):
            outcome.skipped = "over the run's cost budget"
            return outcome
        before = outcome.cost(settings)
        outcome.attempts += 1
        try:
            response = provider.complete(system, user, FINDINGS_SCHEMA)
        except LLMError as error:
            outcome.input_tokens += error.input_tokens
            outcome.output_tokens += error.output_tokens
            outcome.skipped = f"LLM call failed: {error}"
            return outcome
        else:
            outcome.input_tokens += response.input_tokens
            outcome.output_tokens += response.output_tokens
            outcome.model = response.model
        finally:
            budget.settle(most, outcome.cost(settings) - before)
        try:
            output = parse_output(response.text)
        except InvalidOutput as error:
            outcome.skipped = f"invalid LLM output twice: {error}"
            continue
        outcome.findings, outcome.dropped = keep_findings_in_diff(output.findings, chunk)
        outcome.skipped = ""
        return outcome
    return outcome


def add_secret_findings(result: ReviewResult, secrets: Sequence[SecretHit]) -> None:
    """Report masked secrets, in place of anything the model said about the mask (N6)."""
    places = {(hit.path, hit.line) for hit in secrets}
    result.findings = [
        f for f in result.findings if f.category != "security" or (f.file, f.line) not in places
    ]
    for hit in secrets:
        article = "an" if hit.kind[0] in "AEIOU" else "a"
        result.line_text[hit.path, hit.line] = hit.line_text
        result.findings.append(
            Finding(
                file=hit.path,
                line=hit.line,
                severity="high",
                category="security",
                message=f"This line looks like it holds {article} {hit.kind}. Anyone who can "
                "read the repository can read it, also after a later commit removes it.",
                suggested_fix="Revoke it, then load the new value from a secret store or an "
                "environment variable.",
                confidence=1.0,
            )
        )


def run_review(
    provider: LLMProvider,
    plan: DiffPlan,
    config: Config | None = None,
    system: str | None = None,
    log: RunLog | None = None,
) -> ReviewResult:
    """Send the chunks to the LLM, a few at a time, inside the cost and time limits.

    Chunks still running when time is up are reported as skipped. Their threads cannot
    be stopped, so `main` ends the process without waiting for them.
    """
    config = config or Config()
    log = log or RunLog()
    prompt = system if system is not None else load_prompt()
    budget = Budget(config.limits.max_cost_usd)
    result = ReviewResult()

    def work(chunk: Chunk) -> ChunkOutcome:
        start = time.monotonic()
        outcome = review_chunk(provider, prompt, chunk, budget, config.llm)
        log.event(
            "chunk_done",
            chunk=chunk.label,
            attempts=outcome.attempts,
            findings=len(outcome.findings),
            dropped=outcome.dropped,
            skipped=outcome.skipped,
            input_tokens=outcome.input_tokens,
            output_tokens=outcome.output_tokens,
            seconds=round(time.monotonic() - start, 2),
        )
        return outcome

    pool = ThreadPoolExecutor(max_workers=config.llm.concurrency)
    futures = [pool.submit(work, chunk) for chunk in plan.chunks]
    wait(futures, timeout=max(config.limits.max_seconds - log.seconds, 0))
    budget.close()
    pool.shutdown(wait=False, cancel_futures=True)

    for chunk, future in zip(plan.chunks, futures, strict=True):  # plan order, not finish order
        if not future.done() or future.cancelled():
            result.skipped.append(Skipped(chunk.label, "the run's time limit was reached"))
            continue
        outcome = future.result()
        result.input_tokens += outcome.input_tokens
        result.output_tokens += outcome.output_tokens
        result.dropped += outcome.dropped
        result.model = outcome.model or result.model
        if outcome.skipped:
            result.skipped.append(Skipped(chunk.label, outcome.skipped))
            continue
        result.chunks_reviewed += 1
        result.findings += outcome.findings
        text = added_line_text(chunk)
        result.line_text.update({(f.file, f.line): text[f.line] for f in outcome.findings})
    add_secret_findings(result, plan.secrets)
    for item in result.skipped:
        log.problem("chunk_skipped", f"Skipped {item.path}: {item.reason}.")
    return result
