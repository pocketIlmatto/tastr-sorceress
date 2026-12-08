"""Exponential backoff with jitter, so a flaky site is never hammered."""

from __future__ import annotations

import random


class Backoff:
    def __init__(self, base: float = 5.0, cap: float = 300.0, rng: random.Random | None = None):
        self.base = base
        self.cap = cap
        self.failures = 0
        self._rng = rng or random.Random()

    def next_delay(self) -> float:
        delay = min(self.cap, self.base * (2 ** min(self.failures, 20)))
        self.failures += 1
        # Between 75% and 100% of the delay, so many helpers don't retry in lockstep.
        return delay * (0.75 + 0.25 * self._rng.random())

    def reset(self) -> None:
        self.failures = 0


# The Tastr app on this machine is closed whenever the person quits it, and they expect the helper to notice soon
# after they open it again. A try against a closed local port costs nothing, so the wait is capped low.
LOCAL_APP_CAP = 15.0


def for_site(local_app: bool) -> Backoff:
    """The backoff for calls that can't reach the site: up to 5 minutes for a site, 15 s for the app on this machine."""
    return Backoff(cap=LOCAL_APP_CAP) if local_app else Backoff()


def cant_reach(url: str, local_app: bool) -> str:
    """How a log line names what couldn't be reached."""
    return f"the Tastr app at {url} (is it open?)" if local_app else url
