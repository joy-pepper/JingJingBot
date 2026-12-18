# -*- coding: utf-8 -*-
"""整理时间窗口：睡眠关闭时 0-8 点仍补整理。"""
import sys
import types
import unittest
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from world.memory_maintenance import MemoryMaintenance  # noqa: E402


class FakeWorld:
    def __init__(self, sleep_enabled=True):
        self.cfg = types.SimpleNamespace(tick_minutes=60, sleep_start=23, sleep_end=8)
        self.state = types.SimpleNamespace(data={})
        self._sleep = sleep_enabled

    def sleep_enabled(self):
        return self._sleep


class TestNightWindow(unittest.TestCase):
    def _at(self, hour, minute=5):
        return datetime(2026, 10, 31, hour, minute).astimezone()

    def test_sleeping_consolidates_today(self):
        service = MemoryMaintenance(FakeWorld(True))
        target = service.night_target(self._at(23))
        self.assertEqual(target.strftime("%Y-%m-%d"), "2026-10-31")

    def test_sleeping_early_morning_targets_yesterday(self):
        service = MemoryMaintenance(FakeWorld(True))
        target = service.night_target(self._at(3))
        self.assertEqual(target.strftime("%Y-%m-%d"), "2026-10-30")

    def test_sleep_off_night_still_consolidates(self):
        service = MemoryMaintenance(FakeWorld(False))
        target = service.night_target(self._at(0, 30))
        self.assertEqual(target.strftime("%Y-%m-%d"), "2026-10-30")

    def test_sleep_off_day_no_consolidation(self):
        service = MemoryMaintenance(FakeWorld(False))
        self.assertIsNone(service.night_target(self._at(14)))


if __name__ == "__main__":
    unittest.main(verbosity=2)
