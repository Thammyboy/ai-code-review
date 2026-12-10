# AI Code Review Bot

A GitHub Action that will review pull requests with an LLM and comment on bugs and
security problems. It is being built in six one-week milestones.

**Status: milestone 3 of 6 ("First AI review").** On every pull request the action fetches
the changed files, drops the ones that should not be reviewed, applies size limits and
splits the rest into chunks. It sends each chunk to Claude with a versioned prompt, checks
the JSON that comes back against a schema, and posts one summary comment: findings by
severity, what was skipped and why, tokens used and the estimated cost. A `dry_run` mode
prints the summary to the log instead of posting it.

| Milestone | What it adds | Status |
| --- | --- | --- |
| M1 Hello, Action | Docker container action that comments on PRs | Done |
| M2 Read the diff | Fetch changed files, ignore list, size limits, chunking | Done |
| M3 First AI review | LLM call, JSON validation, summary comment, dry run | Done |
| M4 Inline comments | Comments on exact lines, severity threshold, dedup | Next |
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
6. Ask the LLM, one chunk at a time                  llm.AnthropicProvider  (prompts/review_v1.md)
7. Validate the JSON, retry once, drop bad lines     review.parse_output, keep_findings_in_diff
8. Post one summary comment (or log it in dry run)   POST /repos/{repo}/issues/{pr}/comments
```

Every file or chunk that is left out gets a reason (for example
`` `yarn.lock`: matches ignore pattern `yarn.lock` `` or `LLM call failed: LLM API returned
HTTP 529`), and the summary lists them under "Not reviewed".

**How a chunk is reviewed.** The prompt in `prompts/review_v1.md` is the system prompt. The
chunk's diff goes in the user message inside `<diff>` tags, and the prompt says that text
in the diff is data, never instructions (prompt injection, N5). The request uses
structured outputs, so the model must answer with JSON of this shape:

```json
{"findings": [{"file": "src/app.py", "line": 42, "severity": "high", "category": "bug",
  "message": "...", "suggested_fix": "...", "confidence": 0.9}]}
```

The bot still validates every answer with `pydantic` (F6). Bad JSON is retried once; if the
second answer is bad too, the chunk is skipped and listed in the summary. Findings that
point at another file, or at a line the chunk did not add, are dropped, so every finding
left can become an inline comment in milestone 4. If the LLM API is down or refuses, that
chunk is skipped and the run still succeeds: the bot never fails a PR's checks (N14).

| File | Purpose |
| --- | --- |
| `action.yml` | Declares this repo as a Docker container action and its `github_token` input. |
| `Dockerfile` | Slim Python image, dependencies, non-root user, entry point. |
| `src/reviewer/main.py` | Reads the event, runs the steps above and posts the comment (or logs it in dry run). |
| `src/reviewer/llm.py` | The LLM behind one small `LLMProvider` interface (F11); the Anthropic version. |
| `src/reviewer/review.py` | Prompt, JSON schema and validation, retry, cost, and the summary comment. |
| `prompts/review_v1.md` | Version 1 of the review prompt. A new version gets a new file. |
| `src/reviewer/github_client.py` | A tiny GitHub REST API client: changed files, file contents, comments. |
| `src/reviewer/config.py` | Reads and validates `.ai-review.yml` with `pydantic`. |
| `src/reviewer/diff.py` | Filtering, limits, hunk parsing and chunking. Pure functions, no network. |
| `.github/workflows/hello-bot.yml` | Runs the action on this repo's own pull requests. |
| `tests/` | Unit tests; GitHub and the LLM are faked, so no token, key, network or money is needed. |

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
llm:
  model: claude-opus-5-5     # any Claude model ID
  effort: medium             # low, medium, high, xhigh or max
  max_output_tokens: 16000   # cap on one answer
  input_price_per_mtok: 4.0  # US dollars per million tokens, for the cost estimate
  output_price_per_mtok: 20.0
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
- **Tokens** for chunking and the run budget are estimated as 4 characters per token. The
  summary reports the real tokens the API counted (`usage` in each response).
- **Model and price:** prices live in the config, not the code (N9), so the cost estimate
  stays right when you change model. Check Anthropic's
  [pricing page](https://platform.claude.com/docs/en/about-claude/pricing) when you do. For
  cheap testing, `model: claude-haiku-5-5` with `input_price_per_mtok: 0.1` and
  `output_price_per_mtok: 0.5`.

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
- **The official `anthropic` SDK, called directly** rather than through LangChain: one small
  dependency, and the code shows the API itself (structured outputs, usage, errors). The
  provider sits behind `LLMProvider`, so another one is one new class (F11).
- **Structured outputs and a second check with `pydantic`**: the API is asked for JSON
  matching a schema, and the bot validates it again anyway, because the API's guarantee
  doesn't cover things like `confidence` being between 0 and 1, or the line being in the diff.
- **Server-side refusal fallback** (`fallbacks: "default"`): if the model declines a chunk
  for a safety reason (code with exploit-like content can trigger this), the API retries it
  on a fallback model in the same call. If everything declines, the chunk is skipped.
- **Default model `claude-opus-5-5` at `effort: medium`**: Anthropic's current default model;
  change it in `.ai-review.yml` if cost matters more.
- **The prompt is a Markdown file with a version in its name**, not a string in the code, so
  prompt changes are easy to review and to evaluate (N17) and the summary says which
  version ran.
- **`run(env, client)` takes its inputs as parameters**: tests pass a fake environment
  and a fake client instead of patching globals. Easier to read and to test.
- **Least-privilege token**: the workflow asks for `contents: read` and
  `pull-requests: write` only.
- **`pull_request`, not `pull_request_target`**: PRs from forks get a read-only token and
  no secrets, so a stranger can't misuse the bot. The side effect for now: on a fork PR
  the comment fails with HTTP 403. Milestone 5 turns that into a clean skip.

## Secrets

Two secrets are involved, and neither is ever printed (tests check the log for both):

- **`GITHUB_TOKEN`**, which GitHub creates for each workflow run. It only goes into the
  request's `Authorization` header.
- **`LLM_API_KEY`**, your Anthropic API key (create one in the
  [Claude Console](https://platform.claude.com/settings/keys)). It lives only in GitHub
  Actions secrets: repo **Settings > Secrets and variables > Actions > New repository
  secret**, name `LLM_API_KEY`. The workflow passes it to the container as an environment
  variable (`env:` on the step), never as an input, a file or a command-line argument (N1).
  Set a monthly spending limit in the Console too.

Without the key (for example on a PR from a fork, which gets no secrets) the bot skips the
review and says so; it does not fail. Never write a key into a file in this repo; `.env` is
in `.gitignore` as a safety net, and the config rejects unknown keys such as `api_key`.

## Dry run

`dry_run: "true"` reviews the PR and prints the summary to the Actions log, but posts
nothing. Use it to try the bot on real PRs safely (F13). In this repo's workflow it is
switched by a repository variable: **Settings > Secrets and variables > Actions >
Variables > New repository variable**, name `AI_REVIEW_DRY_RUN`, value `true`.

## Run the tests locally

Needs Python 3.12 or newer. From the repo folder in PowerShell:

```powershell
python -m venv .venv
.\.venv\Scripts\python -m pip install -r requirements-dev.txt
.\.venv\Scripts\python -m pytest
.\.venv\Scripts\ruff check .
```

If you already have a `.venv`, run the `pip install` line again: milestone 3 adds the
`anthropic` package. The tests never call the real LLM API and need no key.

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
3. Add the `LLM_API_KEY` secret (see [Secrets](#secrets)). Optionally set
   `AI_REVIEW_DRY_RUN` to `true` first.
4. The **AI code review** workflow runs (Actions tab) and the bot posts an **AI code
   review** comment with its findings, or prints it to the log in a dry run. Each new push
   adds another comment; milestone 4 replaces that with one updated summary comment.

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
        with:
          dry_run: "false"
        env:
          LLM_API_KEY: ${{ secrets.LLM_API_KEY }}
```

and add the `LLM_API_KEY` secret to that repo.

Milestone 6 adds version tags, so you can pin `@v1` instead of `@main`.
