"""Tests for reading `.ai-review.yml`."""

from __future__ import annotations

import pytest

from reviewer.config import Config, ConfigError, parse_config


@pytest.mark.parametrize("text", [None, "", "   \n", "# only a comment\n"])
def test_missing_or_empty_file_gives_defaults(text: str | None) -> None:
    config = parse_config(text)
    assert config == Config()
    assert config.limits.max_files == 50
    assert config.limits.max_changed_lines == 2000
    assert config.use_default_ignore is True


def test_reads_all_settings() -> None:
    config = parse_config(
        """
ignore:
  - "docs/**"
use_default_ignore: false
limits:
  max_files: 10
  max_changed_lines: 500
  max_chunk_tokens: 4000
  max_run_tokens: 20000
"""
    )
    assert config.ignore == ["docs/**"]
    assert config.use_default_ignore is False
    assert config.limits.max_files == 10
    assert config.limits.max_changed_lines == 500
    assert config.limits.max_chunk_tokens == 4000
    assert config.limits.max_run_tokens == 20000


def test_partial_limits_keep_other_defaults() -> None:
    config = parse_config("limits:\n  max_files: 5\n")
    assert config.limits.max_files == 5
    assert config.limits.max_changed_lines == 2000


@pytest.mark.parametrize(
    ("text", "message"),
    [
        ("max_file: 3\n", "max_file"),  # typo, unknown key
        ("limits:\n  max_files: 0\n", "limits.max_files"),  # below the minimum
        ("limits:\n  max_files: lots\n", "limits.max_files"),  # wrong type
        ("ignore: [unclosed\n", "not valid YAML"),
        ("- a\n- b\n", "must be a mapping"),
    ],
)
def test_bad_config_gives_a_clear_error(text: str, message: str) -> None:
    with pytest.raises(ConfigError, match=message.replace(".", r"\.")):
        parse_config(text)


def test_llm_settings_default_and_override() -> None:
    assert parse_config(None).llm.model == "claude-opus-5-5"
    config = parse_config(
        "llm:\n  model: claude-haiku-5-5\n  effort: low\n"
        "  input_price_per_mtok: 0.1\n  output_price_per_mtok: 0.5\n"
    )
    assert config.llm.model == "claude-haiku-5-5"
    assert config.llm.effort == "low"
    assert config.llm.input_price_per_mtok == 0.1
    assert config.limits.max_files == 50  # other sections keep their defaults


@pytest.mark.parametrize(
    ("text", "message"),
    [
        ("llm:\n  effort: extreme\n", "llm.effort"),
        ("llm:\n  provider: openai\n", "llm.provider"),
        ("llm:\n  input_price_per_mtok: -1\n", "llm.input_price_per_mtok"),
        ("llm:\n  api_key: sk-123\n", "llm.api_key"),  # keys never go in the config file
    ],
)
def test_bad_llm_settings_give_a_clear_error(text: str, message: str) -> None:
    with pytest.raises(ConfigError, match=message.replace(".", r"\.")):
        parse_config(text)
