# -*- coding: utf-8 -*-
"""hourly 群来源标签：群名 + 群短 ID。"""
from __future__ import annotations

import sys
import types
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from world.hourly import Hourly  # noqa: E402


class FakeGroups:
    data = {"g1": {"name": "水友交流群", "privacy": "private"}}

    def name_of(self, gid):
        return self.data.get(gid, {}).get("name") or gid[:8]


class FakeIds:
    def group_code(self, gid):
        return "#g0002"


class TestHourlyGroupTag(unittest.TestCase):
    def test_group_tag_has_name_and_code(self):
        h = Hourly.__new__(Hourly)
        h.groups = FakeGroups()
        h.ids = FakeIds()
        h.relations = None
        tag, private = h._source_tag({
            "meta": {"scene": "group", "conversation": "group:g1", "who": "小宇"}})
        self.assertIn("水友交流群", tag)
        self.assertIn("#g0002", tag)
        self.assertIn("[私密]", tag)
        self.assertTrue(private)

    def test_c2c_private_tag(self):
        class R:
            def get(self, uid):
                return {"privacy": "private"}

        h = Hourly.__new__(Hourly)
        h.groups = None
        h.ids = FakeIds()
        h.relations = R()
        tag, private = h._source_tag({
            "meta": {"scene": "c2c", "user_id": "u1"}})
        self.assertIn("[私密]", tag)
        self.assertTrue(private)


if __name__ == "__main__":
    unittest.main(verbosity=2)