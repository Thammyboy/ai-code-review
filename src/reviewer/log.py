"""Structured logs: one JSON object per line, each with the run ID (N20).

Log what happened (file names, counts, tokens, seconds), never what the code says:
no diff text, no findings and no secrets. The one exception is dry-run mode, whose
whole point is to print the review.
"""

from __future__ import annotations

import json
import time
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any


class RunLog:
    def __init__(
        self,
        run_id: str = "local",
        write: Callable[[str], None] | None = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.run_id = run_id
        self._write = write or (lambda line: print(line, flush=True))
        self._clock = clock
        self._start = clock()

    @property
    def seconds(self) -> float:
        """Time since the run started."""
        return self._clock() - self._start

    def event(self, name: str, level: str = "info", **fields: Any) -> None:
        record = {
            "time": datetime.now(UTC).isoformat(timespec="milliseconds"),
            "level": level,
            "run_id": self.run_id,
            "event": name,
            **fields,
        }
        self._write(json.dumps(record))

    def problem(self, name: str, message: str, level: str = "warning", **fields: Any) -> None:
        """Log an event and also show it on the workflow run's page as an annotation."""
        self.event(name, level=level, message=message, **fields)
        # GitHub's escapes for workflow commands, so a message always stays one command.
        text = message.replace("%", "%25").replace("\r", "%0D").replace("\n", "%0A")
        self._write(f"::{level}::{text}")
