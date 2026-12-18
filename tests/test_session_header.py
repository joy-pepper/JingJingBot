# -*- coding: utf-8 -*-
"""session 头部格式。"""
from __future__ import annotations

import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from world.session_header import with_session  # noqa: E402


class TestSessionHeader(unittest.TestCase):
    def test_header(self):
        self.assertEqual(with_session("group", "正文"),
                         "【当前session】：group\n正文")

    def test_empty_name(self):
        self.assertEqual(with_session("", "正文"), "正文")


if __name__ == "__main__":
    unittest.main(verbosity=2)