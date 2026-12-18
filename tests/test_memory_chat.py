# -*- coding: utf-8 -*-
"""chat_log 按容量取历史，不按 24 小时截断。"""
from __future__ import annotations

import shutil
import sys
import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from world.memory import Memory  # noqa: E402


class TestChatLogCapacity(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="dsh-mem-"))
        self.mem = Memory(self.tmp)
        self.conv = "u1"
        base = datetime(2026, 11, 1, 12, 0, 0).astimezone()
        for i in range(8):
            dt = base + timedelta(days=i)
            self.mem.log("msg", "m%d" % i,
                         {"conversation": self.conv, "who": "爸爸"}, dt=dt)
            self.mem.log("say", "s%d" % i,
                         {"conversation": self.conv}, dt=dt)

    def tearDown(self):
        self.mem.close()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_reads_across_days_by_capacity(self):
        rows = self.mem.chat_log(self.conv, limit=6)
        self.assertEqual(len(rows), 6)
        self.assertEqual([r["text"] for r in rows],
                         ["m5", "s5", "m6", "s6", "m7", "s7"])

    def test_limit_one_returns_latest(self):
        rows = self.mem.chat_log(self.conv, limit=1)
        self.assertEqual([r["text"] for r in rows], ["s7"])

    def test_unknown_conversation_empty(self):
        self.assertEqual(self.mem.chat_log("nope", limit=5), [])


if __name__ == "__main__":
    unittest.main(verbosity=2)