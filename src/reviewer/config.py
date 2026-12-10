"""Settings a repository can put in `.ai-review.yml` (F3, N7, N8).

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
"""

from __future__ import annotations

from typing import Any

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


class Config(BaseModel):
    model_config = ConfigDict(extra="forbid")

    ignore: list[str] = Field(default_factory=list)
    use_default_ignore: bool = True
    limits: Limits = Field(default_factory=Limits)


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
