# AI Code Review Bot

A GitHub Action that will review pull requests with an LLM and comment on bugs and
security problems. It is being built in six one-week milestones.

**Status: milestone 1 of 6 ("Hello, Action").** On every pull request the action runs a
Python script inside Docker and posts `Hello from the bot` as a comment. No LLM yet.

| Milestone | What it adds | Status |
| --- | --- | --- |
| M1 Hello, Action | Docker container action that comments on PRs | Done |
| M2 Read the diff | Fetch changed files, ignore list, size limits, chunking | Next |
| M3 First AI review | LLM call, JSON validation, summary comment, dry run | |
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
                                                    ▼
                                   POST /repos/{repo}/issues/{pr}/comments
```

| File | Purpose |
| --- | --- |
| `action.yml` | Declares this repo as a Docker container action and its `github_token` input. |
| `Dockerfile` | Slim Python image, dependencies, non-root user, entry point. |
| `src/reviewer/main.py` | Reads the event GitHub gives the container and posts the comment. |
| `src/reviewer/github_client.py` | A tiny GitHub REST API client (one method for now). |
| `.github/workflows/hello-bot.yml` | Runs the action on this repo's own pull requests. |
| `tests/` | Unit tests; GitHub is faked, so no token or network is needed. |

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
- **`run(env, client)` takes its inputs as parameters**: tests pass a fake environment
  and a fake client instead of patching globals. Easier to read and to test.
- **Least-privilege token**: the workflow asks for `contents: read` and
  `pull-requests: write` only.
- **`pull_request`, not `pull_request_target`**: PRs from forks get a read-only token and
  no secrets, so a stranger can't misuse the bot. The side effect for now: on a fork PR
  the comment fails with HTTP 403. Milestone 5 turns that into a clean skip.

## Secrets

Milestone 1 needs no secret of your own: it uses the `GITHUB_TOKEN` GitHub creates for each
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
3. The **AI code review** workflow runs (Actions tab) and the bot comments
   `Hello from the bot` on the PR. Each new push to the PR adds another hello;
   milestone 4 replaces that with one updated summary comment.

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

Test
