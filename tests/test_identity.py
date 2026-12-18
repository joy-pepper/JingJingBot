# -*- coding: utf-8 -*-
"""全局身份和群成员身份必须合并，不能互相覆盖。"""
from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from world.state import Relationships  # noqa: E402
from world.tools import Toolbox  # noqa: E402


class FakeIds:
    def person_code(self, uid):
        return "#0001"

    def user_of(self, query):
        return None


class TestIdentityMerge(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="dsh-id-"))
        self.uid = "9D69"
        self.gid = "88FA"
        self.r = Relationships(self.tmp / "relations.json")
        self.r.owner = self.uid
        self.r.items = [{
            "user_id": self.uid, "nickname": "爸爸",
            "tags": ["爸爸", "温和"], "closeness": 99, "trust": 84,
            "notes": ["鲸鲸的爸爸"], "permissions": ["all"],
        }]
        self.r.members = {self.gid: {
            self.uid: {
                "user_id": self.uid, "nickname": "Fenger",
                "first_seen": "", "last_seen": "", "msg_count": 9,
                "familiarity": 9, "notes": [], "role": "",
            },
        }}

    def test_group_touch_keeps_global_identity(self):
        out = self.r.touch(self.uid, "Fenger", "group", gid=self.gid)
        self.assertEqual(out["nickname"], "爸爸")
        self.assertEqual(out["group_nickname"], "Fenger")
        self.assertTrue(out["is_member"])
        self.assertEqual(out["familiarity"], 10)

    def test_who_is_group_nickname_resolves_global(self):
        toolbox = Toolbox.__new__(Toolbox)
        toolbox.relations = self.r
        toolbox.ids = FakeIds()
        toolbox.ctx = {"conversation": "group:" + self.gid}
        text = toolbox._who_is("Fenger")
        self.assertIn("爸爸", text)
        self.assertIn("Fenger", text)
        self.assertIn("爸爸", text)


if __name__ == "__main__":
    unittest.main(verbosity=2)
