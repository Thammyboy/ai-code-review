# Changelog

Versions follow [semantic versioning](https://semver.org). `v1` always points at the
newest `v1.x.y`.

## 1.0.0

First stable version.

- Reviews pull requests with Claude and posts inline comments plus one summary comment.
- Severity and confidence thresholds, and at most 10 new inline comments per run.
- A new push edits the summary and does not repeat earlier comments.
- Limits on files, lines, cost and time, all set in `.ai-review.yml`.
- Masks secrets in the diff before sending it, and reports them itself.
- Skips pull requests from forks, and never fails a check because of its own problems.
- Dry-run mode, JSON logs and a job summary.
