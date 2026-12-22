"""Settings a repository can put in `.ai-review.yml` (F1, F3, F5, F9, N7 to N10, N18).

Every field has a default, so a repository with no config file gets sensible
behaviour. Unknown keys are rejected, so a typo such as `max_file` gives a
clear error instead of being silently ignored.

Example `.ai-review.yml`:

    ignore:              # extra glob patterns, added to the built-in defaults
      - "docs/**"
      - "*.generated.ts"
    use_default_ignore: true
    limits:
      max_files: 50
      max_changed_lines: 2000
      max_chunk_tokens: 8000
      max_run_tokens: 60000
      max_cost_usd: 1.0            # stop sending when the run could pass this
      max_seconds: 420             # skip what is not reviewed by then
    review:
      min_severity: medium         # post findings at or above this: low, medium or high
      min_confidence: 0.6          # and at least this sure, from 0 to 1
      max_inline_comments: 10      # new inline comments per run; the rest go in the summary
      review_drafts: false
    llm:
      model: claude-opus-5-5
      effort: medium
      max_output_tokens: 12000
      concurrency: 3               # requests at the same time
      input_price_per_mtok: 4.0    # US dollars per million input tokens
      output_price_per_mtok: 20.0  # US dollars per million output tokens
"""

from __future__ import annotations

from typing import Any, Literal

import yaml
from pydantic import BaseModel, ConfigDict, Field, ValidationError

CONFIG_PATH = ".ai-review.yml"


class Limits(BaseModel):
    """Hard limits per run (N7) and per chunk (N8)."""

    model_config = ConfigDict(extra="forbid")

    max_files: int = Field(default=50, ge=1)
    max_changed_lines: int = Field(default=2000, ge=1)
    # N8: room for the model's context minus the prompt and the answer.
    max_chunk_tokens: int = Field(default=8000, ge=1000)
    # N7: total diff tokens sent in one run. Chunks past this are skipped.
    max_run_tokens: int = Field(default=60000, ge=1000)
    # N9: estimated US dollars per run, from the prices in `llm`.
    max_cost_usd: float = Field(default=1.0, gt=0)
    # N14: finish before the workflow's 10-minute timeout would fail the check.
    max_seconds: int = Field(default=420, ge=30, le=540)


class ReviewSettings(BaseModel):
    """Which findings reach the pull request (F1, F9, N15, N16, N18)."""

    model_config = ConfigDict(extra="forbid")

    min_severity: Literal["low", "medium", "high"] = "medium"
    min_confidence: float = Field(default=0.6, ge=0, le=1)
    max_inline_comments: int = Field(default=10, ge=0, le=50)
    review_drafts: bool = False


class LLMSettings(BaseModel):
    """Which model reviews the diff, and its price for the cost estimate (F5, N9, N10).

    Prices live here, not in the code, so a price change is a config change.
    The defaults match Anthropic's published price for the default model; check
    https://platform.claude.com/docs/en/about-claude/pricing when you change model.
    """

    model_config = ConfigDict(extra="forbid")

    provider: Literal["anthropic"] = "anthropic"
    model: str = Field(default="claude-opus-5-5", min_length=1)
    effort: Literal["low", "medium", "high", "xhigh", "max"] = "medium"
    max_output_tokens: int = Field(default=12000, ge=1000)
    concurrency: int = Field(default=3, ge=1, le=10)
    input_price_per_mtok: float = Field(default=4.0, ge=0)
    output_price_per_mtok: float = Field(default=20.0, ge=0)


class Config(BaseModel):
    model_config = ConfigDict(extra="forbid")

    ignore: list[str] = Field(default_factory=list)
    use_default_ignore: bool = True
    limits: Limits = Field(default_factory=Limits)
    review: ReviewSettings = Field(default_factory=ReviewSettings)
    llm: LLMSettings = Field(default_factory=LLMSettings)


class ConfigError(ValueError):
    """The repository's `.ai-review.yml` is not valid. The message says why."""


def parse_config(text: str | None) -> Config:
    """Build a Config from the YAML text of `.ai-review.yml` (None means no file)."""
    if text is None or not text.strip():
        return Config()
    try:
        data: Any = yaml.safe_load(text)
    except yaml.YAMLError as error:
        raise ConfigError(f"{CONFIG_PATH} is not valid YAML: {error}") from error
    if data is None:
        return Config()
    if not isinstance(data, dict):
        raise ConfigError(f"{CONFIG_PATH} must be a mapping of settings, not a list or value.")
    try:
        return Config.model_validate(data)
    except ValidationError as error:
        problems = "; ".join(
            f"{'.'.join(str(part) for part in issue['loc'])}: {issue['msg']}"
            for issue in error.errors()
        )
        raise ConfigError(f"{CONFIG_PATH} has invalid settings: {problems}") from error
