from __future__ import annotations

import tempfile
import threading
import unittest
from datetime import datetime
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient

import zoom_kb.app as app_module
from zoom_kb.auto_sync import AutoSync
from zoom_kb.db import Database


class AutoSyncTests(unittest.TestCase):
    def setUp(self):
        self.folder = tempfile.TemporaryDirectory()
        self.db = Database(Path(self.folder.name) / "auto.db")
        self.db.initialize()
        self.now = datetime(2026, 12, 18, 5, 0)
        self.runs = []
        self.auto = AutoSync(self.db, self.fake_sync, clock=lambda: self.now)

    def tearDown(self):
        self.folder.cleanup()

    def fake_sync(self):
        self.runs.append(self.now)
        return "completed: 1 channels, 0 new or changed messages"

    def at(self, hour, minute=0, day=18):
        self.now = datetime(2026, 12, day, hour, minute)
        return self.auto.tick()

    def test_off_by_default(self):
        self.assertFalse(self.auto.settings()["enabled"])
        self.assertFalse(self.at(7))

    def test_runs_once_a_day_at_the_set_time(self):
        self.auto.update(True, "06:00")
        self.assertFalse(self.at(5, 59))
        self.assertTrue(self.at(6, 0))
        self.assertFalse(self.at(6, 1))
        self.assertFalse(self.at(23, 59))
        self.assertTrue(self.at(6, 0, day=19))
        self.assertEqual(len(self.runs), 2)
        settings = self.auto.settings()
        self.assertEqual(settings["next_run"], "2026-12-20T06:00")
        self.assertTrue(settings["last_status"].startswith("completed"))

    def test_saving_a_past_time_starts_tomorrow(self):
        self.now = datetime(2026, 12, 18, 15, 0)
        self.assertEqual(self.auto.update(True, "06:00")["next_run"], "2026-12-19T06:00")
        self.assertFalse(self.at(15, 1))
        self.assertTrue(self.at(6, 0, day=19))

    def test_missed_time_runs_when_service_is_back_the_same_day(self):
        self.auto.update(True, "06:00")
        self.assertTrue(self.at(9, 30))  # computer was off at 06:00

    def test_turning_off_stops_runs(self):
        self.auto.update(True, "06:00")
        self.auto.update(False, "06:00")
        self.assertFalse(self.at(6, 0))
        self.assertIsNone(self.auto.settings()["next_run"])

    def test_failure_is_recorded_and_does_not_retry_the_same_day(self):
        self.auto.run = lambda: 1 / 0
        self.auto.update(True, "06:00")
        self.assertTrue(self.at(6))
        self.assertIn("ZeroDivisionError", self.auto.settings()["last_status"])
        self.assertFalse(self.at(7))

    def test_invalid_time_is_rejected(self):
        for value in ("6:00", "24:00", "06:60", ""):
            with self.subTest(value=value), self.assertRaises(ValueError):
                self.auto.update(True, value)

    def test_settings_api(self):
        auto = AutoSync(self.db, self.fake_sync, clock=lambda: self.now)
        with patch.object(app_module, "auto_sync", auto):
            client = TestClient(app_module.app)
            self.assertEqual(client.put("/api/settings/auto-sync", json={"enabled": True, "time": "25:00"}).status_code, 400)
            body = client.put("/api/settings/auto-sync", json={"enabled": True, "time": "06:30"}).json()
            self.assertEqual((body["enabled"], body["next_run"]), (True, "2026-12-18T06:30"))
            self.assertEqual(client.get("/api/settings/auto-sync").json()["time"], "06:30")

    def test_manual_sync_is_refused_while_one_is_running(self):
        with patch.object(app_module.tokens, "exists", return_value=True), \
                patch.object(app_module, "sync_lock", threading.Lock()) as lock:
            lock.acquire()
            response = TestClient(app_module.app).post("/api/sync-runs")
            self.assertEqual(response.status_code, 409)
            self.assertEqual(app_module._auto_sync_once(), "skipped: a sync was already running")


if __name__ == "__main__":
    unittest.main()
