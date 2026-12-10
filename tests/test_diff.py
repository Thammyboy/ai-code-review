"""Tests for filtering, limits and chunking of the diff (F3, F4, N7, N8)."""

from __future__ import annotations

import pytest

from reviewer.config import Config, Limits
from reviewer.diff import (
    ChangedFile,
    Chunk,
    apply_limits,
    chunk_file,
    estimate_tokens,
    file_priority,
    filter_files,
    make_chunks,
    matches_any,
    parse_hunks,
    plan_review,
    split_hunk,
)

SMALL_PATCH = "@@ -1,3 +1,3 @@ def main():\n import os\n-x = 1\n+x = 2\n print(x)"


def changed(
    path: str,
    patch: str | None = SMALL_PATCH,
    additions: int = 1,
    deletions: int = 1,
    status: str = "modified",
) -> ChangedFile:
    return ChangedFile(path, status, additions, deletions, patch)


def big_patch(hunks: int, lines_per_hunk: int, width: int = 60) -> str:
    """A patch with `hunks` hunks, each adding `lines_per_hunk` lines."""
    parts = []
    for h in range(hunks):
        start = h * 1000 + 1
        parts.append(f"@@ -{start},0 +{start},{lines_per_hunk} @@")
        parts += [f"+line {h}-{i} " + "x" * width for i in range(lines_per_hunk)]
    return "\n".join(parts)


def config(**limits: int) -> Config:
    return Config(limits=Limits(**limits))


# --- Pattern matching -------------------------------------------------------


@pytest.mark.parametrize(
    ("path", "pattern"),
    [
        ("package-lock.json", "package-lock.json"),
        ("web/package-lock.json", "package-lock.json"),  # name matches in any folder
        ("vendor/lib/a.go", "vendor/"),
        ("services/api/vendor/lib/a.go", "vendor/"),  # folder matches anywhere
        ("node_modules/x/index.js", "node_modules/"),
        ("static/app.min.js", "*.min.js"),
        ("docs/guide/intro.md", "docs/**"),
        ("src/gen/a_pb2.py", "src/gen/*.py"),
        ("a/b/c/generated.ts", "**/generated.ts"),
    ],
)
def test_patterns_that_match(path: str, pattern: str) -> None:
    assert matches_any(path, [pattern]) == pattern


@pytest.mark.parametrize(
    ("path", "pattern"),
    [
        ("src/vendors.py", "vendor/"),  # similar name is not the folder
        ("src/app.js", "*.min.js"),
        ("lib/src/gen/a.py", "src/gen/*.py"),  # a pattern with "/" is anchored at the root
        ("src/gen/sub/a.py", "src/gen/*.py"),  # "*" does not cross folders
        ("mydocs/a.md", "docs/**"),
    ],
)
def test_patterns_that_do_not_match(path: str, pattern: str) -> None:
    assert matches_any(path, [pattern]) is None


# --- Filtering --------------------------------------------------------------


def test_filter_skips_default_ignores_with_reasons() -> None:
    files = [
        changed("src/app.py"),
        changed("yarn.lock"),
        changed("vendor/x.go"),
        changed("node_modules/a/b.js"),
        changed("dist/app.min.js"),
        changed("img/logo.png", patch=None, additions=0, deletions=0, status="added"),
    ]
    kept, skipped = filter_files(files, Config())

    assert [f.path for f in kept] == ["src/app.py"]
    reasons = {s.path: s.reason for s in skipped}
    assert reasons["yarn.lock"] == "matches ignore pattern `yarn.lock`"
    assert reasons["vendor/x.go"] == "matches ignore pattern `vendor/`"
    assert set(reasons) == {f.path for f in files[1:]}


def test_filter_adds_repo_patterns_to_defaults() -> None:
    files = [changed("docs/a.md"), changed("go.sum"), changed("src/a.go")]
    kept, _ = filter_files(files, Config(ignore=["docs/"]))
    assert [f.path for f in kept] == ["src/a.go"]


def test_filter_can_turn_off_defaults() -> None:
    kept, _ = filter_files([changed("go.sum")], Config(use_default_ignore=False))
    assert [f.path for f in kept] == ["go.sum"]


def test_filter_skips_deleted_binary_and_minified_files() -> None:
    minified = "@@ -0,0 +1 @@\n+" + "a" * 5000
    files = [
        changed("old.py", status="removed", additions=0, deletions=10),
        changed("data.bin", patch=None, additions=0, deletions=0),
        changed("huge.sql", patch=None, additions=40000, deletions=0),
        changed("bundle.js", patch=minified),
    ]
    kept, skipped = filter_files(files, Config())

    assert kept == []
    reasons = [s.reason for s in skipped]
    assert reasons == [
        "file was deleted",
        "no line changes (renamed or mode change)",
        "no diff from GitHub (binary or too large)",
        "looks minified or generated (very long lines)",
    ]


def test_changed_file_from_api() -> None:
    file = ChangedFile.from_api(
        {
            "filename": "b.py",
            "previous_filename": "a.py",
            "status": "renamed",
            "additions": 2,
            "deletions": 1,
            "patch": SMALL_PATCH,
        }
    )
    assert file == ChangedFile("b.py", "renamed", 2, 1, SMALL_PATCH, "a.py")
    assert file.changed_lines == 3


# --- Limits -----------------------------------------------------------------


@pytest.mark.parametrize(
    ("path", "priority"),
    [
        ("src/app.py", 0),
        ("Dockerfile", 0),
        ("tests/test_app.py", 1),
        ("pkg/app_test.go", 1),
        ("web/app.spec.ts", 1),
        ("README.md", 2),
        ("docs/setup.py", 2),
    ],
)
def test_file_priority(path: str, priority: int) -> None:
    assert file_priority(path) == priority


def test_limits_keep_source_before_tests_and_docs() -> None:
    files = [changed("README.md"), changed("tests/test_a.py"), changed("src/a.py")]
    kept, skipped = apply_limits(files, config(max_files=2))

    assert [f.path for f in kept] == ["src/a.py", "tests/test_a.py"]
    assert [(s.path, s.reason) for s in skipped] == [("README.md", "over the 2-file limit")]


def test_limits_on_changed_lines_skip_big_files_but_keep_smaller_ones() -> None:
    files = [
        changed("src/a.py", additions=60, deletions=0),
        changed("src/big.py", additions=50, deletions=0),
        changed("src/c.py", additions=40, deletions=0),
    ]
    kept, skipped = apply_limits(files, config(max_changed_lines=100))

    assert [f.path for f in kept] == ["src/a.py", "src/c.py"]
    assert [(s.path, s.reason) for s in skipped] == [
        ("src/big.py", "over the 100 changed-line limit")
    ]


def test_limits_default_is_50_files() -> None:
    files = [changed(f"src/f{i}.py") for i in range(60)]
    kept, skipped = apply_limits(files, Config())
    assert len(kept) == 50
    assert len(skipped) == 10


# --- Hunks and chunks -------------------------------------------------------


def test_parse_hunks() -> None:
    patch = (
        "@@ -1,3 +1,4 @@ class A:\n a\n+b\n c\n d\n"
        "@@ -10 +11,2 @@\n x\n+y\n\\ No newline at end of file"
    )
    first, second = parse_hunks(patch)

    assert (first.old_start, first.old_count, first.new_start, first.new_count) == (1, 3, 1, 4)
    assert first.section == " class A:"
    assert first.lines == (" a", "+b", " c", " d")
    assert (second.old_start, second.old_count, second.new_start, second.new_count) == (
        10,
        1,
        11,
        2,
    )
    assert second.lines[-1] == "\\ No newline at end of file"


def test_parse_hunks_of_empty_patch() -> None:
    assert parse_hunks("") == []


def test_estimate_tokens_rounds_up() -> None:
    assert estimate_tokens("") == 0
    assert estimate_tokens("abcd") == 1
    assert estimate_tokens("abcde") == 2


def test_small_file_is_one_chunk_with_file_headers() -> None:
    [chunk] = chunk_file(changed("src/a.py"), max_tokens=1000)

    assert chunk.label == "src/a.py"
    assert chunk.text() == "--- a/src/a.py\n+++ b/src/a.py\n" + SMALL_PATCH


def test_big_file_is_split_by_hunk_and_every_chunk_fits() -> None:
    file = changed("src/big.py", patch=big_patch(hunks=6, lines_per_hunk=40))
    chunks = chunk_file(file, max_tokens=1000)

    assert len(chunks) > 1
    assert all(chunk.tokens <= 1000 for chunk in chunks)
    assert [c.label for c in chunks][0] == f"src/big.py (part 1 of {len(chunks)})"
    # No hunk is lost or duplicated.
    assert sum(len(c.hunks) for c in chunks) == 6


def test_one_huge_hunk_is_split_with_correct_line_numbers() -> None:
    patch = big_patch(hunks=1, lines_per_hunk=300)
    file = changed("src/huge.py", patch=patch)
    chunks = chunk_file(file, max_tokens=1000)

    assert len(chunks) > 1
    assert all(chunk.tokens <= 1000 for chunk in chunks)
    hunks = [hunk for chunk in chunks for hunk in chunk.hunks]
    # Each piece starts where the previous one ended, and all 300 lines are kept.
    assert hunks[0].new_start == 1
    for before, after in zip(hunks, hunks[1:], strict=False):
        assert after.new_start == before.new_start + before.new_count
    assert sum(h.new_count for h in hunks) == 300


def test_split_hunk_counts_context_and_removed_lines() -> None:
    [hunk] = parse_hunks("@@ -5,4 +5,3 @@\n a\n-b\n-c\n+d\n e")
    pieces = split_hunk(hunk, max_chars=1)  # tiny budget: one line per piece

    assert [(p.old_start, p.old_count, p.new_start, p.new_count) for p in pieces] == [
        (5, 1, 5, 1),  # " a"
        (6, 1, 6, 0),  # "-b"
        (7, 1, 6, 0),  # "-c"
        (8, 0, 6, 1),  # "+d"
        (8, 1, 7, 1),  # " e"
    ]


def test_no_newline_marker_stays_with_its_line() -> None:
    [hunk] = parse_hunks("@@ -1 +1 @@\n-a\n\\ No newline at end of file\n+b")
    pieces = split_hunk(hunk, max_chars=1)
    assert pieces[0].lines == ("-a", "\\ No newline at end of file")


def test_run_token_budget_skips_the_rest() -> None:
    files = [changed(f"src/f{i}.py", patch=big_patch(1, 40)) for i in range(5)]
    one = Chunk("src/f0.py", tuple(parse_hunks(big_patch(1, 40)))).tokens
    chunks, skipped = make_chunks(files, config(max_run_tokens=one * 2 + 10))

    assert [c.path for c in chunks] == ["src/f0.py", "src/f1.py"]
    assert len(skipped) == 3
    assert skipped[0].reason.startswith("over the ")
    assert skipped[0].reason.endswith("-token run budget")


def test_plan_review_puts_it_all_together() -> None:
    files = [
        changed("README.md"),
        changed("yarn.lock"),
        changed("src/app.py"),
        changed("tests/test_app.py"),
    ]
    plan = plan_review(files, config(max_files=2))

    assert plan.total_files == 4
    assert plan.files == ["src/app.py", "tests/test_app.py"]
    assert {s.path for s in plan.skipped} == {"README.md", "yarn.lock"}
    assert plan.tokens == sum(c.tokens for c in plan.chunks)
