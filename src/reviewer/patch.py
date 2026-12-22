"""The one regex that both the chunker and the secret masker need."""

from __future__ import annotations

import re

# Groups: old start, old count, new start, new count, text after the second @@.
HUNK_HEADER = re.compile(r"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@(.*)$")
