"""Find secret-looking strings in a diff and mask them before the LLM sees it (N6).

The bot reports each secret on an added line itself, as a high-severity finding, so
nothing depends on the model noticing. This is a safety net with a short list of
well-known formats, not a replacement for GitHub secret scanning.
"""

from __future__ import annotations

import math
import re
from collections import Counter
from dataclasses import dataclass

from reviewer.patch import HUNK_HEADER

PRIVATE_KEY = "private key"
KEY_BEGIN = re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY(?: BLOCK)?-----")
KEY_END = re.compile(r"-----END [A-Z ]*PRIVATE KEY(?: BLOCK)?-----")

KNOWN_FORMATS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("AWS access key", re.compile(r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b")),
    ("GitHub token", re.compile(r"\b(?:gh[pousr]_[A-Za-z0-9]{36,}|github_pat_[A-Za-z0-9_]{40,})")),
    ("Stripe live key", re.compile(r"\b[sr]k_live_[A-Za-z0-9]{16,}")),
    ("API key", re.compile(r"\bsk-[A-Za-z0-9_-]{20,}")),
    ("Google API key", re.compile(r"\bAIza[A-Za-z0-9_-]{35}")),
    ("Slack token", re.compile(r"\bxox[abeoprs]-[A-Za-z0-9-]{10,}")),
    ("JSON web token", re.compile(r"\beyJ[\w-]{10,}\.eyJ[\w-]{10,}\.[\w-]{10,}")),
)

# `api_key = "..."` and similar. The value must also look random (see MIN_ENTROPY),
# so that `password = "change-me-please"` is not reported.
ASSIGNMENT = re.compile(
    r"""(?i)(?:password|passwd|secret|token|api_?key|access_?key|private_?key)\w*["']?"""
    r"""\s*[:=]\s*["'](?P<value>[^"'\s]{20,})["']"""
)
MIN_ENTROPY = 3.8  # bits per character; words are lower, random keys are higher


@dataclass(frozen=True)
class SecretHit:
    path: str
    line: int  # in the new version of the file
    kind: str
    line_text: str  # already masked


def entropy(text: str) -> float:
    counts = Counter(text).values()
    return -sum(n / len(text) * math.log2(n / len(text)) for n in counts)


def mask_line(line: str) -> tuple[str, str | None]:
    """Mask the secrets in one line. Returns the new line and the first kind found."""
    kind: str | None = None
    for name, pattern in KNOWN_FORMATS:
        line, count = pattern.subn(f"[MASKED {name}]", line)
        if count and kind is None:
            kind = name
    match = ASSIGNMENT.search(line)
    if match and "MASKED" not in match["value"] and entropy(match["value"]) >= MIN_ENTROPY:
        start, end = match.span("value")
        line = f"{line[:start]}[MASKED secret]{line[end:]}"
        kind = kind or "hard-coded secret"
    return line, kind


def mask_patch(path: str, patch: str) -> tuple[str, list[SecretHit]]:
    """Mask every line of a patch, and report the secrets on added lines."""
    out: list[str] = []
    hits: list[SecretHit] = []
    number = 0
    in_key = False
    for line in patch.splitlines():
        header = HUNK_HEADER.match(line)
        if header:
            number, in_key = int(header[3]), False
            # The text after the second @@ is a line of code too.
            section = mask_line(header[5])[0]
            out.append(line[: len(line) - len(header[5])] + section)
            continue
        prefix, text = line[:1], line[1:]
        kind: str | None = None
        if in_key:
            in_key = not KEY_END.search(text)
            text = "[MASKED]"
        elif KEY_BEGIN.search(text):
            in_key = not KEY_END.search(text)
            text, kind = f"[MASKED {PRIVATE_KEY}]", PRIVATE_KEY
        else:
            text, kind = mask_line(text)
        out.append(prefix + text)
        if kind and prefix == "+":
            hits.append(SecretHit(path, number, kind, text))
        if prefix not in ("-", "\\"):
            number += 1
    return "\n".join(out), hits
