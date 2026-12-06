# AI Code Review Bot: Project Requirements

Dec 6, 2026

AI Code Review Bot is a GitHub Action that reads a pull request's diff, asks a large language model (LLM) to find bugs and security problems, and posts the findings as review comments, typically within two minutes of a push. It is open source and designed to be added to a repository with one workflow file and one secret.

## Goal and scope

**Goal:** give every pull request an automatic first-pass review focused on bugs and security, with clear severity labels, controlled cost and no leaked secrets.

**In scope for version 1:**

- Runs as a GitHub Action on `pull_request` events (opened, synchronize, reopened).
- Packaged as a Docker container action so it runs the same everywhere.
- Reads the diff, filters out files that should not be reviewed, and splits large diffs into chunks.
- Sends each chunk to one LLM API with a versioned prompt and asks for structured JSON back.
- Posts inline comments on the changed lines plus one summary comment.
- Configurable through a small YAML file in the target repository (severity threshold, file ignore list, max cost per run).
- Its own CI: lint, unit tests, a container scan and a release that others can pin by version tag.

## Non-goals

- It does not approve, block or merge pull requests. It comments only; humans decide.
- It does not replace linters, static analysis tools or human review. It is a fast extra opinion.
- It does not auto-fix code or push commits.
- No GitLab, Bitbucket or self-hosted model support in version 1. The design keeps the door open for these later.
- No web dashboard or database. Logs and the Actions run summary are enough.
- No fine-tuning or training a model.

## User stories

| As a... | I want to... | So that... |
| --- | --- | --- |
| Developer opening a PR | see comments on risky lines within a few minutes | I can fix bugs before a human reviewer spends time on them |
| Developer | see a severity (high, medium, low) and a one-line reason on each comment | I know what to fix first and can ignore the rest |
| Developer | mark a comment as wrong with a reaction or reply | the false-positive rate can be measured and the prompt improved |
| Repository maintainer | add the bot with one workflow file and one secret | adoption takes minutes, not a meeting |
| Repository maintainer | ignore paths like `vendor/`, lock files and generated code | the bot does not waste money or post noise |
| Platform (DevOps) engineer | set a maximum cost and diff size per run | one huge PR cannot run up the API bill |
| Platform engineer | pin the bot to a version tag and read a changelog | upgrades are safe and reviewable |
| Security reviewer | know the API key never appears in logs or reaches fork PRs | the bot is not a new way to leak secrets |

## Functional requirements

Each requirement has an ID so tests, commits and issues can point to it. "Must" is version 1; "Should" is version 1 if time allows.

| ID | Requirement | Priority |
| --- | --- | --- |
| F1 | Trigger on `pull_request` opened, synchronize and reopened. Skip draft PRs unless configured otherwise. | Must |
| F2 | Fetch the PR diff through the GitHub REST API using the workflow's `GITHUB_TOKEN`. | Must |
| F3 | Filter files by an ignore list (defaults: lock files, `vendor/`, `node_modules/`, minified and binary files) and by the repository's `.ai-review.yml`. | Must |
| F4 | Split the diff into chunks per file (and per hunk for big files) that fit a token budget. | Must |
| F5 | Send each chunk with a versioned prompt kept in the repo (`prompts/review_v1.md`). Ask for JSON: file, line, severity, category (bug, security, performance, style), message, suggested fix. | Must |
| F6 | Validate the JSON against a schema. Drop findings that point at lines not in the diff. Retry once on bad output, then skip the chunk and log it. | Must |
| F7 | Post inline review comments on the exact changed line, plus one summary comment with counts by severity, files skipped and cost of the run. | Must |
| F8 | On a new push, update the summary comment and avoid re-posting the same finding (match on a hash of file, line content and message). | Must |
| F9 | Only post findings at or above a configurable severity and confidence threshold (default: medium). | Must |
| F10 | Write a short run report to the Actions job summary (`$GITHUB_STEP_SUMMARY`): chunks sent, tokens used, time taken, findings by severity. | Should |
| F11 | Hide the LLM provider behind one small interface so a second provider can be added without touching the rest of the code. | Should |
| F12 | Let developers mark a finding as wrong with a thumbs-down reaction or a `/ai-review wrong` reply, and count these in the next run's report. | Should |
| F13 | A `dry-run` mode that prints findings to the log without commenting, for testing on real PRs safely. | Should |

## Non-functional requirements

### Security of API keys and the pipeline

- **N1.** The LLM API key lives only in GitHub Actions secrets (`LLM_API_KEY`) and reaches the container as an environment variable. It is never printed, never written to a file and never passed as a command-line argument.
- **N2.** The workflow uses `pull_request`, not `pull_request_target`. GitHub does not give secrets to `pull_request` runs from forks, so a stranger's PR cannot read the key. For fork PRs the bot skips with a clear log line.
- **N3.** The `GITHUB_TOKEN` gets least privilege: `contents: read` and `pull-requests: write`, set in the workflow's `permissions` block.
- **N4.** Third-party actions are pinned to a full commit SHA, and Dependabot keeps them and the Python dependencies up to date.
- **N5.** The diff is untrusted input. Code can contain text like "ignore your instructions" (prompt injection). The model gets no tools and no secrets in its prompt, and its output is only ever posted as comment text, so the worst case is a silly comment.
- **N6.** Secret-looking strings in the diff (API keys, tokens) are masked before sending, and the bot flags them as a high-severity finding instead.

### Diff size limits

- **N7.** Hard limits, all configurable: max 50 files, max 2,000 changed lines and a max token budget per run. Above these, the bot reviews the most important files first (source code before tests and docs) and says in the summary what it skipped.
- **N8.** A single chunk never exceeds the model's context limit minus room for the prompt and answer.

### Cost

- **N9.** Count tokens before sending and estimate cost from the provider's published price (kept in config, not hard-coded). Stop sending when the run's budget is reached.
- **N10.** Report actual tokens and estimated cost in the summary comment so cost per PR can be tracked over time.
- **N11.** Target: a typical PR (under 300 changed lines) costs a few US cents. The default budget is set from the provider's current price page.

### Rate limits and reliability

- **N12.** Retry LLM and GitHub API calls on HTTP 429 and 5xx with exponential backoff and jitter, at most 3 times, honouring any `Retry-After` header.
- **N13.** Send chunks with limited concurrency (default 3) to stay under the provider's rate limits.
- **N14.** The bot never fails the PR's checks because of its own problems. If the LLM is down, it posts "review skipped" and exits with success. A timeout of 10 minutes caps the job.

### False positives

- **N15.** Precision beats recall: it is better to miss a minor issue than to post five wrong ones, because developers stop reading noisy bots.
- **N16.** The prompt asks for a confidence score and to stay silent when unsure. Findings below the threshold are logged, not posted.
- **N17.** A small labelled test set (about 20 diffs with known bugs and 10 clean diffs) is run on every prompt change, meaning any edit to the review prompt file. Track precision (the share of posted findings that are real) and aim for 70% or better before calling version 1 done.
- **N18.** At most 10 inline comments per run. The rest go in the summary.

### Speed and operability

- **N19.** A typical PR gets its review in under 2 minutes from the push.
- **N20.** Structured JSON logs with a run ID; no diff content in logs by default.

## Architecture and tech choices

One container, four steps, two outside APIs. No server, database or queue in version 1.

```mermaid
flowchart TD
    DEV["Developer opens a PR<br/>or pushes new commits"] --> WF["GitHub Actions workflow<br/>on: pull_request, least privilege"]
    SECRET["Actions secret<br/>LLM_API_KEY"] -- env --> WF
    WF --> C
    subgraph C["Bot container (Docker action, Python)"]
        direction LR
        F1["Fetch diff<br/>via GITHUB_TOKEN"] --> F2["Filter and chunk<br/>ignore list, limits"] --> F3["Ask the LLM<br/>budget, retries"] --> F4["Validate and post<br/>schema, dedup"]
    end
    F1 <--> GH["GitHub REST API<br/>read diff, post"]
    F3 <--> LLM["LLM API<br/>JSON findings back"]
    F4 --> REV["Review on the PR<br/>inline + summary"]
```

The workflow passes the key and a short-lived `GITHUB_TOKEN` into the container as environment variables. The container fetches the diff, trims it to fit the limits, asks the LLM in chunks, and posts only findings that pass validation and the severity threshold.

**Repository layout:** `action.yml`, `Dockerfile`, `src/reviewer/` (`github_client.py`, `diff.py`, `llm.py`, `review.py`, `config.py`), `prompts/review_v1.md`, `tests/`, `eval/cases/`, `.github/workflows/` (ci, release, self-review).

| Area | Choice | Why |
| --- | --- | --- |
| Language | Python, with an optional Go component later | Fast to build, strong libraries for APIs and testing; Go suits a small standalone diff tool if one is added. |
| Packaging | Docker container action on a slim Python base image, multi-stage build, non-root user | Same behaviour on every runner and a small attack surface. |
| CI/CD | GitHub Actions for both running the bot and building it | Native to GitHub and free for public repositories. |
| LLM API | One hosted provider, called with its official SDK and structured JSON output | Direct calls keep dependencies small and behaviour predictable; the provider sits behind an interface (F11). |
| GitHub access | GitHub REST API with `httpx` (or PyGithub) | Small, testable, easy to mock. |
| Config | YAML file validated with `pydantic` | Clear errors when a user misconfigures it. |
| Quality and security | `ruff`, `mypy`, `pytest`, Trivy, Dependabot | Standard, free tools. |
| Registry | GitHub Container Registry (GHCR) | Free for public images and integrated with Actions. |

## Testing and CI plan

The project's own repository follows the practices it asks of others: every push is linted, tested, scanned and built, and every release is tagged.

| Layer | What it checks | Tools | Runs on |
| --- | --- | --- | --- |
| Lint and format | Style, unused code, type errors | `ruff`, `mypy` | Every push |
| Unit tests | Diff parsing, file filters, chunking, JSON validation, dedup hashing, cost maths, retry logic | `pytest`, aim for 80% line coverage | Every push |
| Contract tests | GitHub and LLM API calls, using recorded responses so no real key or money is needed | `pytest` with `respx` or `vcrpy` | Every push |
| Prompt evaluation | Precision and recall on the labelled set of about 30 diffs (N17) | A small `eval.py` script, results saved as a CI artifact | Changes under `prompts/`, and weekly |
| Container build and scan | Image builds, no high or critical CVEs | `docker build`, Trivy | Every push |
| End-to-end | The real action runs on a PR in a sandbox repository and posts comments | A test repository with planted bugs, `dry-run` first | Before each release |
| Release | Tag `v1.x.y`, move the `v1` tag, push the image to GitHub Container Registry, write release notes | GitHub Actions release workflow | Manual tag push |

The bot also reviews its own pull requests (dogfooding), which gives continuous real-world feedback.

## Roadmap

Version 1 is planned as six milestones of roughly one week each. Each ends with something working and pushed.

- [ ] **M1. Hello, Action.** A workflow on a test repository that runs a Python script in Docker on every PR and posts a test comment.
- [ ] **M2. Read the diff.** Fetch the PR's changed files, apply the ignore list and size limits, and split into chunks. Unit tests for all of it. No LLM yet.
- [ ] **M3. First AI review.** Send chunks to the LLM with prompt v1, validate the JSON, post one summary comment. Key in Actions secrets. Add `dry-run`.
- [ ] **M4. Inline comments and less noise.** Post comments on exact lines, add the severity threshold, dedup on new pushes, cap of 10 comments. Build the labelled test set and measure precision.
- [ ] **M5. Production hardening.** Retries with backoff, concurrency limit, cost budget, fork-PR handling, structured logs, job summary, Trivy scan, pinned actions, Dependabot.
- [ ] **M6. Release.** Publish `v1.0.0` to GitHub Container Registry, write the README (quick start, config, architecture diagram, security notes, cost table) and a short demo.

**Possible later work:** a Go rewrite of the diff parser or a CLI wrapper; a second LLM provider behind the interface from F11; publishing to the GitHub Marketplace; running the bot as a GitHub App or webhook service.

## Risks

| Risk | Impact | Mitigation |
| --- | --- | --- |
| Too many wrong or vague comments | Developers ignore the bot | Precision target (N17), confidence threshold, comment cap, labelled test set run on every prompt change |
| API key leaked through logs or a fork PR | Cost abuse and a security incident | N1 to N3, a test that searches logs for the key, a spending limit set in the provider's console |
| Surprise API cost | Unexpected spend | Per-run budget (N9), cheapest model during development, provider spending cap, recorded responses in tests |
| LLM output is not valid JSON | Crashes or missing reviews | Schema validation, one retry, skip and log (F6) |
| Scope creep (dashboards, many providers, auto-fix) | Version 1 never ships | The non-goals list; later work only after `v1.0.0` |
| Model or API changes break it | Bot stops working | Pin the model name in config, contract tests, a weekly scheduled run of the evaluation |

## Definition of done

Version 1 is done when all of these are true:

- [ ] All "Must" requirements (F1 to F9) and N1 to N20 are met, each linked to a test or a README section.
- [ ] CI is green on `main`: lint, unit and contract tests (80%+ coverage), Trivy scan with no high or critical issues.
- [ ] Prompt evaluation shows 70%+ precision on the labelled set, with the numbers in the README.
- [ ] `v1.0.0` is released, the image is in GitHub Container Registry, and another repository uses it with only a workflow file and one secret.
- [ ] The bot has reviewed at least 10 real PRs (its own and the test repository), with no leaked secrets and no failed PR checks caused by the bot.
- [ ] The README has a quick start under 5 minutes, a config reference, an architecture diagram, a security section and a cost-per-PR table.
