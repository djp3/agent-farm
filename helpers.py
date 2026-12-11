"""Small helpers the collector and the platform modules share.

They live apart from the collector so that a platform module (mac_desktop, linux_desktop) never
imports it: the collector asks the platform where the app keeps its logs while it is still
loading, and a platform module that imported the collector then would get it half-made.
"""
from __future__ import annotations

import time
from typing import Optional


class Debounce:
    """Remember when a key was last logged so per-tick failures don't flood the log."""
    def __init__(self, every_s: float = 60.0):
        self.every_s = every_s
        self._seen: dict = {}

    def ok(self, key) -> bool:
        now = time.time()
        if now - self._seen.get(key, 0) >= self.every_s:
            self._seen[key] = now
            return True
        return False


def fmt_age(ts: Optional[float], now: Optional[float] = None) -> str:
    if not ts:
        return "—"
    d = int((now or time.time()) - ts)
    if d < 0:
        d = 0
    if d < 60:
        return f"{d}s"
    if d < 3600:
        return f"{d // 60}m{d % 60:02d}s"
    if d < 86400:
        return f"{d // 3600}h{(d % 3600) // 60:02d}m"
    return f"{d // 86400}d{(d % 86400) // 3600}h"
