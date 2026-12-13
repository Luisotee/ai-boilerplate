"""Fixed-window, per-IP budget for failed shared-key checks.

``APIKeyMiddleware`` answers 401 on a bad ``X-API-Key``, and some paths it guards
(``/metrics``, the exempt health routes) never reach the SlowAPI limiter, so a
guess against the one shared key would otherwise be unbounded. This mirrors the
TypeScript clients' ``unauth-budget.ts``: in-process, per IP, one-minute windows,
pruned as new entries arrive so spoofed sources cannot grow the map forever.
"""

from __future__ import annotations

import time

#: Failed key checks allowed per IP per minute.
FAILED_AUTH_PER_MINUTE = 20

_WINDOW_SECONDS = 60.0
#: Cap on tracked addresses; at the cap the oldest live entries are dropped,
#: which still bounds work.
_MAX_TRACKED_KEYS = 10_000

# key -> (window start, failures in that window)
_windows: dict[str, tuple[float, int]] = {}


def _prune(now: float) -> None:
    if len(_windows) < _MAX_TRACKED_KEYS:
        return
    for key, (started, _count) in list(_windows.items()):
        if now - started >= _WINDOW_SECONDS:
            del _windows[key]
    # Still full of live entries: drop oldest first until under the cap.
    for key in list(_windows)[: len(_windows) - _MAX_TRACKED_KEYS + 1]:
        del _windows[key]


def failed_auth_blocked(ip: str, now: float | None = None) -> bool:
    """True when ``ip`` has spent its failed-key budget for this minute."""
    now = time.monotonic() if now is None else now
    started, count = _windows.get(ip, (now, 0))
    if now - started >= _WINDOW_SECONDS:
        return False
    return count >= FAILED_AUTH_PER_MINUTE


def record_failed_auth(ip: str, now: float | None = None) -> None:
    """Count one failed key check for ``ip``."""
    now = time.monotonic() if now is None else now
    _prune(now)
    started, count = _windows.get(ip, (now, 0))
    if now - started >= _WINDOW_SECONDS:
        started, count = now, 0
    _windows[ip] = (started, count + 1)
