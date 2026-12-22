"""Turn a pull request's changed files into chunks an LLM can review.

Four steps, each a pure function so it is easy to unit test:

1. `filter_files`  drops files that should not be reviewed (F3): the ignore list,
                   deleted files, binary files and minified or generated code.
2. `mask_secrets`  hides secret-looking strings and records where they were (N6).
3. `apply_limits`  keeps the run inside the file and changed-line limits (N7),
                   reviewing source code before tests and docs.
4. `make_chunks`   splits what is left into chunks that fit a token budget: one
                   file per chunk, split by hunk for big files (F4, N8), and stops
                   when the run's token budget is used up (N7).

Every file or chunk that is left out is recorded as a `Skipped` with a reason,
so the summary comment can say exactly what was not reviewed.
"""

from __future__ import annotations

import math
import re
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from typing import Any

from reviewer.config import Config
from reviewer.patch import HUNK_HEADER
from reviewer.secrets import SecretHit, mask_patch

# Built-in ignore list (F3). Patterns follow .gitignore rules: a pattern without
# a "/" matches the file name in any folder, and "name/" matches a folder anywhere.
DEFAULT_IGNORE: tuple[str, ...] = (
    # Lock files
    "package-lock.json",
    "npm-shrinkwrap.json",
    "yarn.lock",
    "pnpm-lock.yaml",
    "bun.lockb",
    "poetry.lock",
    "Pipfile.lock",
    "uv.lock",
    "Cargo.lock",
    "go.sum",
    "composer.lock",
    "Gemfile.lock",
    "packages.lock.json",
    # Vendored and installed dependencies
    "vendor/",
    "node_modules/",
    # Minified and generated files
    "*.min.js",
    "*.min.css",
    "*.map",
    "*.pb.go",
    "*_pb2.py",
    # Binary files (GitHub sends no patch for these, but skip them by name too)
    "*.png",
    "*.jpg",
    "*.jpeg",
    "*.gif",
    "*.ico",
    "*.webp",
    "*.pdf",
    "*.zip",
    "*.gz",
    "*.tar",
    "*.jar",
    "*.exe",
    "*.dll",
    "*.so",
    "*.dylib",
    "*.woff",
    "*.woff2",
    "*.ttf",
    "*.eot",
    "*.mp4",
    "*.mp3",
)

# A changed line longer than this is a sign of minified or generated code.
MINIFIED_LINE_LENGTH = 1000

# Rough token count: about 4 characters per token for code and English. Good
# enough for chunking; the cost budget uses the provider's own counter (N9).
CHARS_PER_TOKEN = 4

DOC_EXTENSIONS = (".md", ".rst", ".txt", ".adoc")
TEST_PATTERNS = (
    "test/",
    "tests/",
    "__tests__/",
    "spec/",
    "test_*",
    "*_test.*",
    "*.test.*",
    "*.spec.*",
)


@dataclass(frozen=True)
class ChangedFile:
    """One file from GET /repos/{repo}/pulls/{n}/files."""

    path: str
    status: str  # added, modified, removed, renamed, copied, changed, unchanged
    additions: int
    deletions: int
    patch: str | None  # GitHub leaves this out for binary files and very large diffs
    previous_path: str | None = None

    @property
    def changed_lines(self) -> int:
        return self.additions + self.deletions

    @classmethod
    def from_api(cls, data: Mapping[str, Any]) -> ChangedFile:
        return cls(
            path=str(data["filename"]),
            status=str(data.get("status", "modified")),
            additions=int(data.get("additions", 0)),
            deletions=int(data.get("deletions", 0)),
            patch=data.get("patch"),
            previous_path=data.get("previous_filename"),
        )


@dataclass(frozen=True)
class Skipped:
    path: str
    reason: str


@dataclass(frozen=True)
class Hunk:
    """One `@@ ... @@` block of a unified diff."""

    old_start: int
    old_count: int
    new_start: int
    new_count: int
    lines: tuple[str, ...]  # body lines, each starting with " ", "+", "-" or "\\"
    section: str = ""  # text after the second @@, often the enclosing function

    @property
    def header(self) -> str:
        return (
            f"@@ -{self.old_start},{self.old_count} "
            f"+{self.new_start},{self.new_count} @@{self.section}"
        )

    def text(self) -> str:
        return "\n".join((self.header, *self.lines))


@dataclass(frozen=True)
class Chunk:
    """Part of the diff to send to the LLM in one request."""

    path: str
    hunks: tuple[Hunk, ...]
    part: int = 1  # 1-based; big files are split into several parts
    total_parts: int = 1

    def text(self) -> str:
        body = "\n".join(hunk.text() for hunk in self.hunks)
        return f"--- a/{self.path}\n+++ b/{self.path}\n{body}"

    @property
    def tokens(self) -> int:
        return estimate_tokens(self.text())

    @property
    def label(self) -> str:
        if self.total_parts == 1:
            return self.path
        return f"{self.path} (part {self.part} of {self.total_parts})"


@dataclass
class DiffPlan:
    """What the run will review and what it skipped, with the reasons."""

    chunks: list[Chunk] = field(default_factory=list)
    skipped: list[Skipped] = field(default_factory=list)
    total_files: int = 0
    secrets: list[SecretHit] = field(default_factory=list)

    @property
    def tokens(self) -> int:
        return sum(chunk.tokens for chunk in self.chunks)

    @property
    def files(self) -> list[str]:
        return list(dict.fromkeys(chunk.path for chunk in self.chunks))


# --- Pattern matching -------------------------------------------------------


def _glob_to_regex(pattern: str) -> re.Pattern[str]:
    """Compile a .gitignore-style glob into a regex over a "/"-separated path."""
    directory = pattern.endswith("/")
    body = pattern.strip("/")
    anchored = "/" in body  # "src/gen/*.py" is relative to the repo root

    out = []
    i = 0
    while i < len(body):
        char = body[i]
        if body.startswith("**/", i):
            out.append("(?:.*/)?")
            i += 3
        elif body.startswith("**", i):
            out.append(".*")
            i += 2
        elif char == "*":
            out.append("[^/]*")
            i += 1
        elif char == "?":
            out.append("[^/]")
            i += 1
        else:
            out.append(re.escape(char))
            i += 1
    regex = "".join(out)

    prefix = "^" if anchored else "^(?:.*/)?"
    # A folder pattern matches everything inside it; a file pattern matches the
    # path itself, or a folder of that name and everything inside it.
    suffix = "/.*$" if directory else "(?:/.*)?$"
    return re.compile(prefix + regex + suffix)


def matches_any(path: str, patterns: Iterable[str]) -> str | None:
    """Return the first pattern that matches `path`, or None."""
    for pattern in patterns:
        if pattern.strip() and _glob_to_regex(pattern.strip()).match(path):
            return pattern
    return None


# --- Step 1: filter ---------------------------------------------------------


def looks_minified(patch: str) -> bool:
    return any(
        len(line) > MINIFIED_LINE_LENGTH for line in patch.splitlines() if line.startswith("+")
    )


def filter_files(
    files: Sequence[ChangedFile], config: Config
) -> tuple[list[ChangedFile], list[Skipped]]:
    """Split files into those worth reviewing and those skipped, with reasons (F3)."""
    patterns = [*(DEFAULT_IGNORE if config.use_default_ignore else ()), *config.ignore]
    kept: list[ChangedFile] = []
    skipped: list[Skipped] = []
    for file in files:
        pattern = matches_any(file.path, patterns)
        if pattern is not None:
            skipped.append(Skipped(file.path, f"matches ignore pattern `{pattern}`"))
        elif file.status == "removed":
            skipped.append(Skipped(file.path, "file was deleted"))
        elif not file.patch:
            if file.changed_lines == 0:
                skipped.append(Skipped(file.path, "no line changes (renamed or mode change)"))
            else:
                skipped.append(Skipped(file.path, "no diff from GitHub (binary or too large)"))
        elif looks_minified(file.patch):
            skipped.append(Skipped(file.path, "looks minified or generated (very long lines)"))
        else:
            kept.append(file)
    return kept, skipped


# --- Step 2: mask secrets ---------------------------------------------------


def mask_secrets(files: Sequence[ChangedFile]) -> tuple[list[ChangedFile], list[SecretHit]]:
    masked: list[ChangedFile] = []
    hits: list[SecretHit] = []
    for file in files:
        patch, found = mask_patch(file.path, file.patch or "")
        masked.append(replace(file, patch=patch))
        hits += found
    return masked, hits


# --- Step 3: limits ---------------------------------------------------------


def file_priority(path: str) -> int:
    """Lower is more important: 0 source code, 1 tests, 2 docs (N7)."""
    lower = path.lower()
    if lower.endswith(DOC_EXTENSIONS) or matches_any(lower, ("docs/", "doc/")):
        return 2
    if matches_any(lower, TEST_PATTERNS):
        return 1
    return 0


def apply_limits(
    files: Sequence[ChangedFile], config: Config
) -> tuple[list[ChangedFile], list[Skipped]]:
    """Keep at most `max_files` files and `max_changed_lines` changed lines (N7).

    Source code goes first, then tests, then docs; within a group, the order
    GitHub returned. A file too big for the lines that are left is skipped,
    and smaller files after it can still fit.
    """
    limits = config.limits
    ordered = sorted(files, key=lambda file: file_priority(file.path))  # stable sort
    kept: list[ChangedFile] = []
    skipped: list[Skipped] = []
    lines_used = 0
    for file in ordered:
        if len(kept) >= limits.max_files:
            skipped.append(Skipped(file.path, f"over the {limits.max_files}-file limit"))
        elif lines_used + file.changed_lines > limits.max_changed_lines:
            skipped.append(
                Skipped(file.path, f"over the {limits.max_changed_lines:,} changed-line limit")
            )
        else:
            kept.append(file)
            lines_used += file.changed_lines
    return kept, skipped


# --- Step 4: chunk ----------------------------------------------------------


def estimate_tokens(text: str) -> int:
    return math.ceil(len(text) / CHARS_PER_TOKEN)


def parse_hunks(patch: str) -> list[Hunk]:
    """Parse GitHub's `patch` field (hunks only, no file headers) into Hunks."""
    hunks: list[Hunk] = []
    header: re.Match[str] | None = None
    body: list[str] = []

    def close() -> None:
        if header is not None:
            old_start, old_count, new_start, new_count, section = header.groups()
            hunks.append(
                Hunk(
                    old_start=int(old_start),
                    old_count=1 if old_count is None else int(old_count),
                    new_start=int(new_start),
                    new_count=1 if new_count is None else int(new_count),
                    lines=tuple(body),
                    section=section,
                )
            )

    for line in patch.splitlines():
        match = HUNK_HEADER.match(line)
        if match:
            close()
            header, body = match, []
        elif header is not None:
            body.append(line)
    close()
    return hunks


def split_hunk(hunk: Hunk, max_chars: int) -> list[Hunk]:
    """Split one hunk into pieces of at most `max_chars` body characters.

    Each piece gets a correct `@@` header, so line numbers stay right. A piece
    always holds at least one line, and a "\\ No newline" marker stays with the
    line before it.
    """
    pieces: list[Hunk] = []
    old_line, new_line = hunk.old_start, hunk.new_start
    lines: list[str] = []
    start_old, start_new = old_line, new_line
    old_count = new_count = 0
    size = 0

    def close() -> None:
        if lines:
            pieces.append(
                Hunk(start_old, old_count, start_new, new_count, tuple(lines), hunk.section)
            )

    for line in hunk.lines:
        if lines and size + len(line) + 1 > max_chars and not line.startswith("\\"):
            close()
            lines, size = [], 0
            start_old, start_new = old_line, new_line
            old_count = new_count = 0
        lines.append(line)
        size += len(line) + 1
        if line.startswith("-"):
            old_line += 1
            old_count += 1
        elif line.startswith("+"):
            new_line += 1
            new_count += 1
        elif not line.startswith("\\"):  # context line; "\ No newline" counts as neither
            old_line += 1
            new_line += 1
            old_count += 1
            new_count += 1
    close()
    return pieces


def chunk_file(file: ChangedFile, max_tokens: int) -> list[Chunk]:
    """One chunk for the whole file if it fits, otherwise group hunks to fit (F4)."""
    hunks = parse_hunks(file.patch or "")
    whole = Chunk(file.path, tuple(hunks))
    if whole.tokens <= max_tokens:
        return [whole]

    # Room for the file and hunk headers that Chunk.text() adds around the lines.
    overhead = len(Chunk(file.path, ()).text()) + 100
    max_chars = max_tokens * CHARS_PER_TOKEN - overhead
    groups: list[list[Hunk]] = []
    current: list[Hunk] = []
    for hunk in hunks:
        if Chunk(file.path, (hunk,)).tokens <= max_tokens:
            pieces = [hunk]
        else:
            pieces = split_hunk(hunk, max_chars)
        for piece in pieces:
            if current and Chunk(file.path, (*current, piece)).tokens > max_tokens:
                groups.append(current)
                current = []
            current.append(piece)
    if current:
        groups.append(current)

    total = len(groups)
    return [
        Chunk(file.path, tuple(group), part=index, total_parts=total)
        for index, group in enumerate(groups, start=1)
    ]


def make_chunks(files: Sequence[ChangedFile], config: Config) -> tuple[list[Chunk], list[Skipped]]:
    """Chunk every file and stop adding chunks once the run's token budget is used (N7)."""
    limits = config.limits
    chunks: list[Chunk] = []
    skipped: list[Skipped] = []
    used = 0
    for file in files:
        for chunk in chunk_file(file, limits.max_chunk_tokens):
            if used + chunk.tokens > limits.max_run_tokens:
                skipped.append(
                    Skipped(chunk.label, f"over the {limits.max_run_tokens:,}-token run budget")
                )
            else:
                chunks.append(chunk)
                used += chunk.tokens
    return chunks, skipped


def plan_review(files: Sequence[ChangedFile], config: Config) -> DiffPlan:
    """Run all four steps and return the chunks to send plus everything skipped."""
    reviewable, skipped_filter = filter_files(files, config)
    masked, secrets = mask_secrets(reviewable)
    within_limits, skipped_limits = apply_limits(masked, config)
    chunks, skipped_budget = make_chunks(within_limits, config)
    return DiffPlan(
        chunks=chunks,
        skipped=[*skipped_filter, *skipped_limits, *skipped_budget],
        total_files=len(files),
        secrets=secrets,
    )
