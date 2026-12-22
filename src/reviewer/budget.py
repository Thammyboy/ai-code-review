"""A spending limit shared by the requests of one run (N9).

Before each request the bot reserves the most it could cost: the counted input tokens
plus a full-length answer. After the answer it swaps that for the real cost. So several
requests can run at once and together still not pass the limit.
"""

from __future__ import annotations

import threading


class Budget:
    def __init__(self, limit_usd: float) -> None:
        self._limit = limit_usd
        self._spent = 0.0
        self._reserved = 0.0
        self._closed = False
        self._changed = threading.Condition()

    def reserve(self, amount: float) -> bool:
        """Set `amount` aside. False means it does not fit and never will.

        If it only fails to fit because of requests still running, wait for them:
        their real cost is usually far below what they reserved.
        """
        with self._changed:
            while not self._closed:
                if self._spent + self._reserved + amount <= self._limit:
                    self._reserved += amount
                    return True
                if self._spent + amount > self._limit:
                    return False
                self._changed.wait()
            return False

    def settle(self, reserved: float, cost: float) -> None:
        with self._changed:
            self._reserved -= reserved
            self._spent += cost
            self._changed.notify_all()

    def close(self) -> None:
        """Refuse everything from now on and wake up whoever is waiting."""
        with self._changed:
            self._closed = True
            self._changed.notify_all()
