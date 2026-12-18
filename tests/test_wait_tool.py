# -*- coding: utf-8 -*-
"""模型工具 wait / hang 会正确设置控制信号。"""
import asyncio
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from world.stack import HANG, WAIT, Control  # noqa: E402
from world.state import Relationships, State  # noqa: E402
from world.memory import Memory  # noqa: E402
from world.room import Room  # noqa: E402
from world.tools import Toolbox  # noqa: E402
import tempfile  # noqa: E402


class TestWaitTool(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        self.state = State(root / "world.json"); self.state.load()
        (root / "brain").mkdir(parents=True, exist_ok=True)
        self.memory = Memory(root / "brain")
        (root / "room").mkdir(parents=True, exist_ok=True)
        self.room = Room(root / "room")
        self.relations = Relationships(root / "relations.json"); self.relations.load()

    def tearDown(self):
        self.memory.close()
        self.tmp.cleanup()

    async def test_wait_sets_signal(self):
        control = Control()
        tb = Toolbox(self.state, self.room, self.memory, self.relations,
                     ctx={"user_id": "u1", "conversation": "u1"})
        tb.control = control
        out = await tb.execute("system_wait", {"seconds": 5, "reason": "停顿"})
        self.assertEqual(control.signal, WAIT)
        self.assertAlmostEqual(control.seconds, 5.0)
        self.assertIn("5", out)

    async def test_wait_clamped(self):
        control = Control()
        tb = Toolbox(self.state, self.room, self.memory, self.relations,
                     ctx={"user_id": "u1", "conversation": "u1"})
        tb.control = control
        await tb.execute("system_wait", {"seconds": 999})
        self.assertAlmostEqual(control.seconds, 60.0)

    async def test_ten_per_turn(self):
        control = Control()
        tb = Toolbox(self.state, self.room, self.memory, self.relations,
                     ctx={"user_id": "u1", "conversation": "u1"})
        tb.control = control
        for _ in range(10):
            control.reset()
            await tb.execute("system_wait", {"seconds": 1})
        control.reset()
        out = await tb.execute("system_wait", {"seconds": 1})
        self.assertIn("够多了", out)
        self.assertEqual(control.signal, "")

    async def test_tick_blocked(self):
        control = Control()
        tb = Toolbox(self.state, self.room, self.memory, self.relations,
                     ctx={"user_id": "u1", "scene": "tick"})
        tb.control = control
        out = await tb.execute("system_wait", {"seconds": 5})
        self.assertIn("没人可以等", out)
        self.assertEqual(control.signal, "")


    async def test_send_and_defer_keep_address_separate_from_history_key(self):
        from world.transport import TransportRouter

        router = TransportRouter()
        router.register("qq", None)
        ctx = {"user_id": "reader", "conversation": "group:42",
               "scene": "group", "reply_to": "qq:group:42"}
        tb = Toolbox(self.state, self.room, self.memory, self.relations, ctx=ctx)
        tb.validate_target = router.validate_target
        out = await tb.execute("send_message", {"who": "group:42", "text": "旧地址"})
        self.assertIn("无效渠道「group」", out)
        self.assertEqual(tb.outbox, [])
        await tb.execute("send_message", {"who": "群里", "text": "发回群"})
        self.assertEqual(tb.outbox, [("qq:group:42", "发回群")])
        await tb.execute("defer_reply", {"minutes": 1})
        deferred = self.state.data["pending"]["deferred"][0]
        self.assertEqual(deferred["conversation"], "group:42")
        self.assertEqual(deferred["reply_to"], "qq:group:42")


if __name__ == "__main__":
    unittest.main(verbosity=2)