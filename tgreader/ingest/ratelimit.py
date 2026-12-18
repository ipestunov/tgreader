"""Telegram flood-safety: rate limiter + FloodWait bookkeeping.

The account behind this is a real personal one. A mass-follow replay is the fastest way to get it
restricted, so every add goes through this module and flood waits are PERSISTED
-- a restart must never reset the penalty box.
"""

from __future__ import annotations

import json
import random
import time
from dataclasses import dataclass
from pathlib import Path

# Conservative. Telegram's actual limits depend on account age; this is the
# rate that never tripped FloodWait during Phase 0 probing.
DEFAULT_MIN_INTERVAL = 2.0
DEFAULT_JITTER = 3.0


@dataclass
class RateLimiter:
    min_interval: float = DEFAULT_MIN_INTERVAL
    jitter: float = DEFAULT_JITTER
    # None, not 0.0 -- a falsy-zero sentinel silently skips pacing when the
    # first call lands on clock zero (caught by test_spaces_calls_apart).
    _last_call: float | None = None

    def wait(self, time_fn=time.monotonic, sleep_fn=time.sleep) -> None:
        now = time_fn()
        target = self.min_interval + random.uniform(0, self.jitter)
        if self._last_call is not None:
            elapsed = now - self._last_call
            if elapsed < target:
                sleep_fn(target - elapsed)
        self._last_call = time_fn()


class FloodWaitLedger:
    """Records flood waits to disk so they survive a process restart."""

    def __init__(self, path: Path):
        self.path = path
        self._data: dict[str, float] = {}
        if path.exists():
            try:
                self._data = json.loads(path.read_text(encoding="utf-8"))
            except (json.JSONDecodeError, OSError):
                self._data = {}

    def cooldown_until(self) -> float:
        """Epoch seconds until which no add may be attempted."""
        return max(self._data.values(), default=0.0)

    def record(self, seconds: float) -> None:
        until = time.time() + seconds
        self._data[f"wait_{int(time.time())}"] = until
        self._persist()

    def _persist(self) -> None:
        # Only keep recent entries; stale cooldowns are noise.
        cutoff = time.time() - 7 * 24 * 3600
        self._data = {k: v for k, v in self._data.items() if v > cutoff}
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.path.write_text(json.dumps(self._data, indent=2), encoding="utf-8")
        self.path.chmod(0o600)

    def clear_expired(self) -> None:
        self._persist()