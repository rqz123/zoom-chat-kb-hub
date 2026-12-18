"""Daily automatic sync, switched on and timed from Settings.

The time is the computer's local time. If the computer was off or the service stopped at the set
time, the day's sync runs as soon as the service is running again that day.
"""
from __future__ import annotations

import re
import threading
from datetime import datetime, time, timedelta, timezone
from typing import Any, Callable

from .db import Database

DEFAULT_TIME = "06:00"
_TIME = re.compile(r"^([01]\d|2[0-3]):([0-5]\d)$")


def parse_time(value: str) -> time:
    match = _TIME.match(value or "")
    if not match:
        raise ValueError("Time must be HH:MM in 24-hour format.")
    return time(int(match[1]), int(match[2]))


class AutoSync:
    def __init__(self, db: Database, run: Callable[[], str], clock: Callable[[], datetime] = datetime.now):
        """`run` performs one sync and returns a short status line; `clock` returns local naive time."""
        self.db, self.run, self.clock = db, run, clock
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    def _get(self, key: str, default: str = "") -> str:
        return self.db.get_setting(f"auto_sync_{key}") or default

    def _set(self, key: str, value: str) -> None:
        self.db.set_setting(f"auto_sync_{key}", value)

    def settings(self) -> dict[str, Any]:
        enabled, at = self._get("enabled") == "1", self._get("time", DEFAULT_TIME)
        next_run = None
        if enabled:
            now = self.clock()
            day = now.date() if self._get("done_date") != now.date().isoformat() else now.date() + timedelta(days=1)
            next_run = datetime.combine(day, parse_time(at)).isoformat(timespec="minutes")
            if datetime.fromisoformat(next_run) < now:
                next_run = now.isoformat(timespec="minutes")  # missed today: runs at the next check
        return {
            "enabled": enabled, "time": at, "timezone": datetime.now().astimezone().tzname(),
            "next_run": next_run, "last_run_at": self._get("last_at") or None,
            "last_status": self._get("last_status") or None,
        }

    def update(self, enabled: bool, at: str) -> dict[str, Any]:
        parse_time(at)
        now = self.clock()
        self._set("enabled", "1" if enabled else "0")
        self._set("time", at)
        # A time already past today starts tomorrow, so saving never starts a sync by surprise.
        self._set("done_date", now.date().isoformat() if now.time() >= parse_time(at) else "")
        return self.settings()

    def due(self) -> bool:
        if self._get("enabled") != "1":
            return False
        now = self.clock()
        return now.time() >= parse_time(self._get("time", DEFAULT_TIME)) and self._get("done_date") != now.date().isoformat()

    def tick(self) -> bool:
        if not self.due():
            return False
        self._set("done_date", self.clock().date().isoformat())
        try:
            status = self.run()
        except Exception as error:  # the loop must survive any failure
            status = f"failed: {type(error).__name__}: {str(error)[:200]}"
        self._set("last_at", datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z"))
        self._set("last_status", status)
        return True

    def start(self, interval: float = 30.0) -> None:
        if self._thread:
            return
        self._stop.clear()

        def loop() -> None:
            while not self._stop.wait(interval):
                self.tick()

        self._thread = threading.Thread(target=loop, name="auto-sync", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        if self._thread:
            self._thread.join(timeout=5)
            self._thread = None
