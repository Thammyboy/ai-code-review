"""Turn findings into pull request comments without repeating them (F7, F8, F12, N18).

Every comment the bot writes ends with a hidden HTML marker, so the next run can
recognise its own work with no database:

* The summary carries `SUMMARY_MARKER`. It is edited on each push, not posted again.
* Each inline comment carries two hashes. `id` covers the file, the text of the line
  and the message. An LLM words the same problem differently from run to run, so
  `place` covers the file, the text of the line and the category instead. A finding
  that matches either hash is not posted again. Neither hash uses the line number,
  because lines move when code is added above them.

Anyone can type a marker into a comment, so only comments by the bot's own login count.
"""

from __future__ import annotations

import hashlib
import re
from collections import Counter
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

from reviewer.config import LLMSettings
from reviewer.diff import DiffPlan, Skipped
from reviewer.review import PROMPT_VERSION, SEVERITIES, Finding, ReviewResult

SUMMARY_TITLE = "### AI code review"
SUMMARY_MARKER = "<!-- ai-review:summary -->"
FINDING_MARKER = re.compile(r"<!-- ai-review:finding id=([0-9a-f]{16}) place=([0-9a-f]{16}) -->")
WRONG_REPLY = re.compile(r"^\s*/ai-review\s+wrong\b", re.IGNORECASE)
MAX_FINDINGS_IN_SUMMARY = 50
CODE = re.compile(r"(```.*?```|`[^`\n]+`)", re.DOTALL)


# --- Recognising earlier comments ---------------------------------------------


def _hash(*parts: str) -> str:
    return hashlib.sha256("\0".join(parts).encode()).hexdigest()[:16]


def finding_id(finding: Finding, line_text: str) -> str:
    message = " ".join(finding.message.lower().split())
    return _hash(finding.file, line_text.strip(), message)


def finding_place(finding: Finding, line_text: str) -> str:
    return _hash(finding.file, line_text.strip(), finding.category)


@dataclass
class Earlier:
    """What the bot's inline comments from earlier runs say."""

    ids: set[str] = field(default_factory=set)
    places: set[str] = field(default_factory=set)
    comments: int = 0
    marked_wrong: int = 0

    def has(self, finding: Finding, line_text: str) -> bool:
        return (
            finding_id(finding, line_text) in self.ids
            or finding_place(finding, line_text) in self.places
        )


def _login(comment: Mapping[str, Any]) -> str:
    return str((comment.get("user") or {}).get("login", ""))


def read_earlier(comments: Sequence[Mapping[str, Any]], bot_login: str) -> Earlier:
    """Find the bot's own findings and how many people marked as wrong (F8, F12)."""
    earlier = Earlier()
    ours: set[int] = set()
    wrong: set[int] = set()
    for comment in comments:
        match = FINDING_MARKER.search(str(comment.get("body") or ""))
        if match and _login(comment) == bot_login:
            ours.add(comment["id"])
            earlier.ids.add(match[1])
            earlier.places.add(match[2])
            if (comment.get("reactions") or {}).get("-1", 0):
                wrong.add(comment["id"])
    for comment in comments:
        parent = comment.get("in_reply_to_id")
        if parent in ours and WRONG_REPLY.match(str(comment.get("body") or "")):
            wrong.add(parent)
    earlier.comments = len(ours)
    earlier.marked_wrong = len(wrong)
    return earlier


def find_summary(comments: Sequence[Mapping[str, Any]], bot_login: str) -> int | None:
    """The id of the bot's summary comment on this pull request, if there is one."""
    for comment in comments:
        if SUMMARY_MARKER in str(comment.get("body") or "") and _login(comment) == bot_login:
            return int(comment["id"])
    return None


# --- What goes where ------------------------------------------------------------


@dataclass
class Placement:
    """Where each finding of this run ends up."""

    inline: list[Finding] = field(default_factory=list)
    summary_only: list[Finding] = field(default_factory=list)  # over the cap (N18)
    repeated: list[Finding] = field(default_factory=list)  # commented on an earlier push (F8)
    below: int = 0  # under the severity or confidence threshold (F9)

    @property
    def posted(self) -> list[Finding]:
        return [*self.inline, *self.summary_only, *self.repeated]


def place_findings(
    findings: Sequence[Finding], result: ReviewResult, earlier: Earlier, max_inline: int
) -> Placement:
    """Drop repeats, then keep the first `max_inline` findings as inline comments."""
    placement = Placement()
    for finding in findings:
        if earlier.has(finding, result.line_text[finding.file, finding.line]):
            placement.repeated.append(finding)
        elif len(placement.inline) < max_inline:
            placement.inline.append(finding)
        else:
            placement.summary_only.append(finding)
    return placement


# --- Markdown ---------------------------------------------------------------------


def safe_markdown(text: str) -> str:
    """Make model text harmless as a comment (N5).

    The model reads an untrusted diff, so its words could be steered. Outside code
    spans, this stops it from notifying people, loading images or hiding HTML.
    Comment markers are broken everywhere, so a finding can't forge one.
    """
    parts = CODE.split(text.replace("<!--", "<! --").strip())
    for index in range(0, len(parts), 2):  # odd items are the code spans
        part = parts[index].replace("<", "&lt;").replace("![", "!\\[")
        parts[index] = re.sub(r"@(?=[A-Za-z0-9])", "@\u200b", part)
    return "".join(parts)


def format_inline(finding: Finding, line_text: str) -> str:
    lines = [f"**{finding.severity}** ({finding.category}): {safe_markdown(finding.message)}"]
    if finding.suggested_fix.strip():
        lines += ["", f"**Suggested fix:** {safe_markdown(finding.suggested_fix)}"]
    lines += [
        "",
        "<sub>Wrong? React with \N{THUMBS DOWN SIGN} or reply `/ai-review wrong`.</sub>",
        f"<!-- ai-review:finding id={finding_id(finding, line_text)} "
        f"place={finding_place(finding, line_text)} -->",
    ]
    return "\n".join(lines)


def inline_payload(finding: Finding, line_text: str) -> dict[str, Any]:
    """One item of the GitHub review's `comments` list."""
    return {
        "path": finding.file,
        "line": finding.line,
        "side": "RIGHT",  # the new version of the file
        "body": format_inline(finding, line_text),
    }


def format_finding(finding: Finding) -> str:
    line = (
        f"- **{finding.severity}** {finding.category} in `{finding.file}` "
        f"line {finding.line}: {safe_markdown(finding.message)}"
    )
    if finding.suggested_fix.strip():
        line += f"\n  Suggested fix: {safe_markdown(' '.join(finding.suggested_fix.split()))}"
    return line


def _skipped_section(skipped: Sequence[Skipped]) -> list[str]:
    if not skipped:
        return []
    lines = ["", f"<details><summary>Not reviewed ({len(skipped)})</summary>", ""]
    lines += [f"- `{item.path}`: {item.reason}" for item in skipped]
    return [*lines, "", "</details>"]


def format_summary(
    plan: DiffPlan,
    result: ReviewResult,
    placement: Placement,
    settings: LLMSettings,
    earlier: Earlier | None = None,
    dry_run: bool = False,
) -> str:
    """Markdown for the one summary comment (F7, N10)."""
    earlier = earlier or Earlier()
    counts: Counter[str] = Counter(finding.severity for finding in placement.posted)
    lines = [
        SUMMARY_TITLE + (" (dry run)" if dry_run else ""),
        "",
        f"Reviewed **{result.chunks_reviewed}** of **{len(plan.chunks)}** chunk(s) "
        f"from **{len(plan.files)}** of **{plan.total_files}** changed file(s).",
        "",
        "| Severity | Findings |",
        "| --- | --- |",
        *(f"| {severity} | {counts.get(severity, 0)} |" for severity in SEVERITIES),
        "",
    ]
    if placement.posted:
        lines.append(
            f"New inline comments: **{len(placement.inline)}**. "
            f"Already commented on an earlier push: **{len(placement.repeated)}**."
        )
    elif result.chunks_reviewed:
        lines.append("No problems found in the reviewed code.")
    if placement.summary_only:
        shown = placement.summary_only[:MAX_FINDINGS_IN_SUMMARY]
        lines += ["", "#### More findings", "", *map(format_finding, shown)]
        if len(placement.summary_only) > len(shown):
            lines.append(f"- ...and {len(placement.summary_only) - len(shown)} more.")
    if placement.below:
        lines += ["", f"{placement.below} finding(s) below the threshold were not posted."]
    if earlier.comments:
        lines += [
            "",
            f"Marked wrong so far: **{earlier.marked_wrong}** of "
            f"**{earlier.comments}** earlier inline comment(s).",
        ]
    lines += _skipped_section([*plan.skipped, *result.skipped])
    lines += [
        "",
        f"<sub>Model `{result.model or settings.model}`, prompt `{PROMPT_VERSION}`. "
        f"Tokens: {result.input_tokens:,} in, {result.output_tokens:,} out. "
        f"Estimated cost: ${result.cost(settings):.4f}.</sub>",
        SUMMARY_MARKER,
    ]
    return "\n".join(lines)


def format_not_reviewed(reason: str, plan: DiffPlan | None = None) -> str:
    """Summary when the LLM review could not run at all (N14: skip, don't fail)."""
    lines = [SUMMARY_TITLE, "", f"Review skipped: {reason}"]
    if plan:
        lines += [
            "",
            f"Changed files: **{plan.total_files}**. Would have reviewed **{len(plan.files)}** "
            f"in **{len(plan.chunks)}** chunk(s).",
            *_skipped_section(plan.skipped),
        ]
    return "\n".join([*lines, "", SUMMARY_MARKER])
