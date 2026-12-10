# AI Code Review Bot

A GitHub Action that will review pull requests with an LLM and comment on bugs and
security problems. It is being built in six one-week milestones.

**Status: milestone 2 of 6 ("Read the diff").** On every pull request the action fetches
the changed files, drops the ones that should not be reviewed, applies size limits, splits
the rest into chunks that fit a token budget, and posts a comment listing what it would
send to the LLM and what it skipped and why. No LLM yet; that is milestone 3.

| Milestone | What it adds | Status |
| --- | --- | --- |
| M1 Hello, Action | Docker container action that comments on PRs | Done |
| M2 Read the diff | Fetch changed files, ignore list, size limits, chunking | Done |
| M3 First AI review | LLM call, JSON validation, summary comment, dry run | Next |
| M4 Inline comments | Comments on exact lines, severity threshold, dedup | |
| M5 Production hardening | Retries, cost budget, fork handling, scans, pinned actions | |
| M6 Ship it | v1.0.0 release to GHCR, docs, demo | |

## How it works

```
pull request opened / pushed
        │
        ▼
.github/workflows/hello-bot.yml   (permissions: contents read, pull-requests write)
        │  uses: ./
        ▼
action.yml  ──builds──▶  Dockerfile  ──runs──▶  python -m reviewer.main
                                                    │
        ┌───────────────────────────────────────────┘
        ▼
1. Read .ai-review.yml from the PR's base commit     GET /repos/{repo}/contents/.ai-review.yml
2. List the PR's changed files (all pages)           GET /repos/{repo}/pulls/{pr}/files
3. Filter: ignore list, deleted, binary, minified    diff.filter_files
4. Limits: 50 files, 2,000 changed lines             diff.apply_limits  (source > tests > docs)
5. Chunk: per file, per hunk if big; token budget    diff.make_chunks
6. Post the plan as a PR comment                     POST /repos/{repo}/issues/{pr}/comments
```

Every file or chunk that is left out gets a reason (for example
`` `yarn.lock`: matches ignore pattern `yarn.lock` ``), which milestone 3 will put in the
review summary.

| File | Purpose |
| --- | --- |
| `action.yml` | Declares this repo as a Docker container action and its `github_token` input. |
| `Dockerfile` | Slim Python image, dependencies, non-root user, entry point. |
| `src/reviewer/main.py` | Reads the event, runs the steps above and posts the comment. |
| `src/reviewer/github_client.py` | A tiny GitHub REST API client: changed files, file contents, comments. |
| `src/reviewer/config.py` | Reads and validates `.ai-review.yml` with `pydantic`. |
| `src/reviewer/diff.py` | Filtering, limits, hunk parsing and chunking. Pure functions, no network. |
| `.github/workflows/hello-bot.yml` | Runs the action on this repo's own pull requests. |
| `tests/` | Unit tests; GitHub is faked, so no token or network is needed. |

## Configuration: `.ai-review.yml`

Optional. Put it in the root of the repository being reviewed. Every setting has a default,
and unknown keys are an error, so a typo fails loudly instead of being ignored.

```yaml
ignore:                 # extra .gitignore-style patterns, added to the built-in list
  - "docs/**"
  - "*.generated.ts"
use_default_ignore: true  # false turns the built-in list off
limits:
  max_files: 50           # files reviewed per run
  max_changed_lines: 2000 # added + deleted lines reviewed per run
  max_chunk_tokens: 8000  # size of one request's diff (min 1000)
  max_run_tokens: 60000   # total diff tokens per run (min 1000)
```

- **Built-in ignore list:** lock files (`package-lock.json`, `yarn.lock`, `poetry.lock`,
  `go.sum` and others), `vendor/`, `node_modules/`, `*.min.js`, `*.min.css`, source maps,
  generated protobuf code, and common binary types (images, fonts, archives). Files are also
  skipped when they were deleted, when GitHub sends no diff (binary or too large), or when
  a changed line is over 1,000 characters (minified or generated).
- **Patterns:** `name` matches a file or folder of that name anywhere, `folder/` matches a
  folder anywhere, a pattern with a `/` in the middle is relative to the repo root, `*`
  stays inside one folder and `**` crosses folders.
- **Limits:** when a PR is over the limits, source files are kept first, then tests, then
  docs. A file too big for the lines that are left is skipped and smaller files after it
  can still fit.
- **Tokens** are estimated as 4 characters per token for now. Milestone 3 switches to the
  LLM provider's own count.

## Why these choices

- **Docker container action** instead of a JavaScript or composite action: the bot runs
  the same on every runner and on your laptop, and it shows Docker skills.
- **`python:3.13-slim` base image**: small and has everything Python needs. A multi-stage
  build and an image scan come in milestone 5.
- **Non-root user with UID 1001**: a bug in the bot can't act as root in the container.
  GitHub's docs warn that a container action's non-root user may not be able to write to
  the files GitHub mounts in. UID 1001 is the `runner` user on GitHub-hosted runners, so
  the files line up. If a later milestone hits a permission error there, this is why.
- **`httpx`** for HTTP: a small, modern client with a built-in `MockTransport`, so the
  tests can fake GitHub without extra libraries.
- **Config is read from the PR's base commit**, not from the PR's own branch, so a pull
  request can't change its own review settings (for example, to ignore the file it adds).
  The bot reads it through the API, so the workflow needs no checkout step.
- **The `/pulls/{pr}/files` endpoint** instead of the raw `.diff`: it gives each file's
  status and line counts, so filtering and limits need no diff parsing, and it pages
  cleanly (100 files a page).
- **Chunks split by hunk, with correct `@@` headers** even when one hunk is cut in pieces,
  so milestone 4 can map findings back to exact line numbers.
- **`pydantic` + `PyYAML`** for config: clear error messages for a bad setting.
- **`run(env, client)` takes its inputs as parameters**: tests pass a fake environment
  and a fake client instead of patching globals. Easier to read and to test.
- **Least-privilege token**: the workflow asks for `contents: read` and
  `pull-requests: write` only.
- **`pull_request`, not `pull_request_target`**: PRs from forks get a read-only token and
  no secrets, so a stranger can't misuse the bot. The side effect for now: on a fork PR
  the comment fails with HTTP 403. Milestone 5 turns that into a clean skip.

## Secrets

Milestones 1 and 2 need no secret of your own: it uses the `GITHUB_TOKEN` GitHub creates for each
workflow run. The token is only put in the request's `Authorization` header and is never
printed (a test checks this). From milestone 3 the LLM key will live only in GitHub Actions
secrets as `LLM_API_KEY`. Never write a key into a file in this repo; `.env` is in
`.gitignore` as a safety net.

## Run the tests locally

Needs Python 3.12 or newer. From the repo folder in PowerShell:

```powershell
python -m venv .venv
.\.venv\Scripts\python -m pip install -r requirements-dev.txt
.\.venv\Scripts\python -m pytest
.\.venv\Scripts\ruff check .
```

## Build the image locally

With Docker Desktop running:

```powershell
docker build -t ai-code-review:dev .
docker run --rm -e GITHUB_EVENT_NAME=push ai-code-review:dev
```

The second command should print `Event is 'push', not 'pull_request'. Nothing to do.`,
which proves the image starts and Python runs.

## Try it on GitHub

1. Push this folder to a new GitHub repository.
2. Create a branch, change any file, and open a pull request.
3. The **AI code review** workflow runs (Actions tab) and the bot comments a
   **diff plan**: the chunks it would send to the LLM, their estimated tokens, and the
   skipped files with reasons. Each new push adds another comment; milestone 4 replaces
   that with one updated summary comment.

## Use it from another repository

Add this workflow to the other repo (replace `OWNER/ai-code-review` with this repo):

```yaml
name: AI code review
on:
  pull_request:
    types: [opened, synchronize, reopened]
permissions:
  contents: read
  pull-requests: write
jobs:
  review:
    runs-on: ubuntu-latest
    timeout-minutes: 10
    steps:
      - uses: OWNER/ai-code-review@main
```

Milestone 6 adds version tags, so you can pin `@v1` instead of `@main`.

Test 2
