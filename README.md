# AI Code Review Bot

[![CI](https://github.com/Thammyboy/ai-code-review/actions/workflows/ci.yml/badge.svg)](https://github.com/Thammyboy/ai-code-review/actions/workflows/ci.yml)
[![Release](https://img.shields.io/github/v/release/Thammyboy/ai-code-review)](https://github.com/Thammyboy/ai-code-review/releases)

A GitHub Action that reads a pull request's diff, asks Claude to find bugs and security
problems, and comments on the exact lines. It only comments: it never approves, blocks or
changes anything.

- **Quiet by design.** Severity and confidence thresholds, at most 10 new inline comments
  per run, and no repeats when you push again.
- **Bounded.** Hard limits on files, lines, dollars and minutes per run.
- **Careful with secrets.** They are masked before the diff leaves GitHub, fork pull
  requests are skipped, and the workflow token can do almost nothing.
- **Never in the way.** If the bot has a problem, it says so and the check still passes.

## Quick start

1. Create an API key in the [Claude Console](https://platform.claude.com/settings/keys) and
   set a monthly spending limit there.
2. In your repository, open **Settings > Secrets and variables > Actions** and add the key
   as a secret named `LLM_API_KEY`.
3. Add `.github/workflows/ai-review.yml`:

```yaml
name: AI code review
on:
  pull_request:
    types: [opened, synchronize, reopened, ready_for_review]
permissions:
  contents: read
  pull-requests: write
concurrency:
  group: ai-review-${{ github.event.pull_request.number }}
  cancel-in-progress: true
jobs:
  review:
    runs-on: ubuntu-latest
    timeout-minutes: 10
    steps:
      - uses: Thammyboy/ai-code-review@v1
        env:
          LLM_API_KEY: ${{ secrets.LLM_API_KEY }}
```

Open a pull request and the review appears on it. To try the bot without posting anything,
add `with: { dry_run: "true" }` to the step and read the review in the Actions log.

`@v1` follows the newest 1.x version. For a build that never changes under you, pin a
release's full commit SHA instead.

### Inputs

| Input | Default | What it does |
| --- | --- | --- |
| `dry_run` | `"false"` | Print the review to the log and post nothing |
| `github_token` | the workflow's token | Token used to read the diff and comment |
| `bot_login` | `github-actions[bot]` | Who the comments are posted as. Change it only with your own token |

## Configuration

Optional. Put `.ai-review.yml` in the root of your repository. Every setting has a default,
and an unknown key is an error, so a typo can't be silently ignored.

```yaml
ignore:                    # extra .gitignore-style patterns
  - "docs/**"
use_default_ignore: true   # lock files, vendor/, node_modules/, minified and binary files
review:
  min_severity: medium     # post findings at or above this: low, medium or high
  min_confidence: 0.6      # and at least this sure, from 0 to 1
  max_inline_comments: 10  # new inline comments per run; the rest go in the summary
  review_drafts: false
limits:
  max_files: 50
  max_changed_lines: 2000
  max_chunk_tokens: 8000   # size of one request's diff
  max_run_tokens: 60000    # diff tokens per run
  max_cost_usd: 1.0        # estimated cost per run
  max_seconds: 420         # what is not reviewed by then is skipped
llm:
  model: claude-opus-5-5
  effort: medium           # low, medium, high, xhigh or max
  max_output_tokens: 12000
  concurrency: 3           # requests at the same time
  input_price_per_mtok: 4.0    # US dollars per million tokens
  output_price_per_mtok: 20.0
```

- The file is read from the pull request's **base** commit, so a pull request can't change
  the rules for its own review.
- When a pull request is over the limits, source code is reviewed before tests, and tests
  before docs. The summary lists everything that was skipped, and why.
- Prices live here, not in the code. If you change `model`, copy its prices from
  [the pricing page](https://platform.claude.com/docs/en/about-claude/pricing).

## How it works

```mermaid
flowchart TD
    PR["Pull request opened or pushed"] --> WF["Workflow on: pull_request<br/>contents: read, pull-requests: write"]
    WF --> D
    subgraph BOT["Bot container (Python, non-root)"]
        D["Fetch the diff"] --> F["Filter files<br/>and mask secrets"] --> C["Split into chunks<br/>within the limits"]
        C --> L["Ask the LLM<br/>3 at a time, inside the budget"] --> V["Validate JSON<br/>drop lines not in the diff"]
        V --> T["Apply thresholds<br/>drop repeats, cap at 10"]
    end
    D <--> GH["GitHub REST API"]
    L <--> LLM["Claude API"]
    T --> OUT["Inline comments<br/>and one summary comment"]
    T --> LOG["JSON logs<br/>and job summary"]
```

The prompt is a versioned file, [`prompts/review_v1.md`](prompts/review_v1.md). The model
must answer with JSON that matches a schema. The bot checks the answer again itself, asks
once more if it is invalid, and drops any finding on a line the pull request did not add.

**No repeats.** Each inline comment ends with a hidden marker holding two hashes: one of the
file, line text and message, and one of the file, line text and category. The second one
catches the same problem worded differently on the next run. Line numbers are left out on
purpose, because they move. Only markers in the bot's own comments count.

**Feedback.** React to a comment with a thumbs-down, or reply `/ai-review wrong`, and the
next summary counts it.

| File | Purpose |
| --- | --- |
| `src/reviewer/main.py` | Entry point: runs the steps, handles errors |
| `src/reviewer/diff.py`, `patch.py` | Filtering, limits and chunking |
| `src/reviewer/secrets.py` | Finds and masks secrets |
| `src/reviewer/review.py`, `budget.py` | Asks the LLM, validates answers, keeps to the budget |
| `src/reviewer/llm.py` | The LLM behind one small interface |
| `src/reviewer/comments.py` | Markers, dedup and the comment text |
| `src/reviewer/github_client.py` | GitHub API calls with retries |
| `src/reviewer/config.py`, `log.py` | Settings and structured logs |
| `eval/` | Labelled cases and the script that scores the prompt |

## Security

- **The API key** lives only in Actions secrets and reaches the container as an environment
  variable. It is never an argument, a file or a log line, and tests check the log for it.
- **Pull requests from forks are skipped.** The workflow uses `pull_request`, so GitHub gives
  fork runs no secrets and a read-only token. `pull_request_target` would hand both to code
  from strangers, so don't switch to it.
- **Least privilege.** The token can read the code and write pull request comments.
- **The diff is untrusted input.** It may say "ignore your instructions". The model gets no
  tools and no secrets, and its answer is only ever used as comment text. That text is
  cleaned first, so it can't notify people, load images or hide HTML. The worst case is a
  silly comment.
- **Secrets in the diff** (cloud keys, tokens, private keys) are masked before the request,
  and the bot reports them as high severity. This is a safety net for well-known formats. It
  does not replace GitHub secret scanning.
- **Supply chain.** Actions are pinned to commit SHAs, the base image to a digest and Python
  packages to hashes. Dependabot updates them, and CI scans the image with Trivy.
- **What leaves GitHub:** the reviewed parts of the diff, with their file names, go to the
  Anthropic API. Use `ignore` for files that must not.

## Reliability

GitHub and LLM calls are retried up to 3 times on HTTP 429 and 5xx, with exponential backoff
and jitter, honouring `Retry-After`. The exception is creating a comment: after an unclear
error it may already exist, so it is not sent twice. If the LLM is down, the config is
invalid or the bot crashes, the summary or log says the review was skipped and the check
passes. The only failure is a workflow that gives the bot no token.

Logs are one JSON object per line with the run ID. They hold file names, counts, tokens and
timings, never code.

## Cost

Every summary shows the tokens used and the estimated cost. The bot counts a request's
tokens before sending it and sets aside the most it could cost, so requests running in
parallel can't pass `max_cost_usd` together. Requests that time out report no usage, so
they are not in the total. Keep the spending limit in the Console as well.

The table is arithmetic from the default prices ($4 in and $20 out per million tokens),
not a measurement:

| Input tokens | Output tokens | Cost |
| --- | --- | --- |
| 3,000 | 1,000 | $0.03 |
| 10,000 | 3,000 | $0.10 |
| 60,000 | 15,000 | $0.54 |

## Evaluation

`eval/cases` holds 30 small labelled changes: 20 with one known bug and 10 clean ones.
`eval/run_eval.py` runs the bot's own code on them and scores what it would post:

- **Precision:** the share of posted findings that point at the known bug. The target is 70%.
- **Recall:** the share of known bugs that were found.

Anything that isn't the labelled bug counts as wrong, even a fair remark, so the precision
is a lower bound. The **Prompt evaluation** workflow runs this when the prompt changes, every
Monday, and on demand. It fails under 70% and keeps the full results as an artifact.

No results are published yet: the first measured run is still to come.

## Development

Needs Python 3.12 or newer. In PowerShell, from the repository folder:

```powershell
python -m venv .venv
.\.venv\Scripts\python -m pip install -r requirements-dev.txt
.\.venv\Scripts\python -m pytest --cov
.\.venv\Scripts\ruff check .
.\.venv\Scripts\mypy
```

The tests fake both GitHub and the LLM, so they need no key and cost nothing. To score the
prompt with the real API, which does cost money:

```powershell
$env:LLM_API_KEY = "<your key>"
$env:PYTHONPATH = "src"
.\.venv\Scripts\python eval\run_eval.py
```

To build and try the image: `docker build -t ai-code-review:dev .` and then
`docker run --rm -e GITHUB_EVENT_NAME=push ai-code-review:dev`.

**Dependencies.** Edit `requirements.in`, then remake `requirements.txt` on Linux with
Python 3.13: `pip-compile --generate-hashes --strip-extras requirements.in`.

**Releasing.** Set the version in `src/reviewer/__init__.py` and `pyproject.toml`, update
`CHANGELOG.md`, then push a tag: `git tag v1.0.0 && git push origin v1.0.0`. The release
workflow runs CI, pushes the image to GitHub Container Registry, creates the GitHub release
and moves the `v1` tag.

## Design choices

- **A Docker container action** runs the same on every runner and on a laptop.
- **The official `anthropic` SDK, called directly.** One dependency, and it already handles
  retries and structured output. Another provider would be one new class in `llm.py`.
- **Precision over recall.** Developers stop reading a noisy bot, so the prompt says to stay
  silent when unsure, and the thresholds back that up.
- **State lives in the comments**, as hidden markers, so there is no database to run.
- **Refusal fallback is on.** If the model declines a chunk, for example code that looks like
  an exploit, the API retries it on another model in the same call.
