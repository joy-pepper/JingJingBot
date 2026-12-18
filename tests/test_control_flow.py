# -*- coding: utf-8 -*-
"""wait / hang：帧挂起后协程原地恢复，不会重复处理。"""
from __future__ import annotations

import asyncio
import sys
import types
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from world.scheduler import IncomingMessage, Scheduler  # noqa: E402
from world.stack import Control  # noqa: E402


class FakeWorld:
    def __init__(self, mode="none"):
        self.cfg = types.SimpleNamespace(tick_minutes=60, sleep_start=23, sleep_end=8)
        self.state = types.SimpleNamespace(data={})
        self.control = Control()
        self.mode = mode
        self.events = []
        self.turns = 0

    async def tick(self, now=None, force=False, session=None):
        return {"spoke": 0}

    async def on_batch(self, batch, drain=None, now=None, session=None):
        self.turns += 1
        self.events.append("start")
        if self.mode == "wait":
            control = session.control if session is not None else self.control
            await control.waiter("wait", 0.05, "歇一下", batch[0].conv)
            self.events.append("resumed")
        elif self.mode == "hang":
            control = session.control if session is not None else self.control
            control.hang("等人", batch[0].conv)
        self.events.append("end")
        return {"spoke": 0}

    async def on_resume(self, conv, reason="", session=None):
        self.events.append("resume-job")
        return {"spoke": 0}


class TestFrameSuspend(unittest.IsolatedAsyncioTestCase):
    async def test_wait_resumes_same_frame(self):
        world = FakeWorld("wait")
        sched = Scheduler(world, interval_seconds=3600, merge_quiet=0.01, merge_max=0.02)
        await sched.start()
        await sched.submit(IncomingMessage("u1", "你好"))
        await asyncio.sleep(0.4)
        await sched.stop()
        self.assertEqual(world.events, ["start", "resumed", "end"])
        self.assertEqual(world.turns, 1, "挂起恢复不应该算新一轮")
        self.assertEqual(sched.stats["suspended"], 1)

    async def test_hang_ends_turn_and_next_message_starts_new(self):
        world = FakeWorld("hang")
        sched = Scheduler(world, interval_seconds=3600, merge_quiet=0.01, merge_max=0.02)
        await sched.start()
        await sched.submit(IncomingMessage("u1", "第一句"))
        await asyncio.sleep(0.2)
        self.assertIn("u1", world.sessions.hangs, "hang 应该登记在等谁")
        self.assertEqual(world.turns, 1)
        await sched.submit(IncomingMessage("u1", "第二句"))
        self.assertNotIn("u1", world.sessions.hangs)
        await asyncio.sleep(0.25)
        await sched.stop()
        self.assertEqual(world.turns, 2, "下一条消息应该开新的一轮")


if __name__ == "__main__":
    unittest.main(verbosity=2)
