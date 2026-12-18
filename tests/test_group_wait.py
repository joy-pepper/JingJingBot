# -*- coding: utf-8 -*-
"""群聊跟进在队列中的重排、终止和取消。"""
from __future__ import annotations

import asyncio
import sys
import types
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from world.group_followup import GroupFollowup  # noqa: E402
from world.jobs import JOB_WAIT  # noqa: E402
from world.scheduler import IncomingMessage, Scheduler  # noqa: E402
from world.stack import Control  # noqa: E402


class FakeWorld:
    def __init__(self, action="stop"):
        self.cfg = types.SimpleNamespace(tick_minutes=60, sleep_start=23, sleep_end=8)
        self.state = types.SimpleNamespace(data={})
        self.control = Control()
        self.action = action
        self.followups = 0
        self.routes = []
        self.group_followup = GroupFollowup()

    async def on_group_followup(self, gid, count, stops, *, conversation, reply_to):
        self.routes.append((gid, conversation, reply_to))
        self.followups += 1
        return {"action": self.action, "count": count, "waits": stops}


class TestGroupWait(unittest.IsolatedAsyncioTestCase):
    async def test_three_failures_are_bounded_and_end_is_logged(self):
        world = FakeWorld("failed")
        sched = Scheduler(world, interval_seconds=3600)
        world.group_followup.WAITS = (0.02, 0.02, 0.02)
        with self.assertLogs("world.session", level="INFO") as logs:
            await sched.start()
            try:
                world.group_followup.schedule(sched, "g1", conversation="group:g1", reply_to="test:g1")
                await asyncio.sleep(0.35)
            finally:
                await sched.stop()
        self.assertEqual(world.followups, 3)
        self.assertNotIn("group:g1", world.group_followup.topic)
        self.assertTrue(any("判断失败" in line for line in logs.output))
        self.assertTrue(any("群跟进结束" in line and "failed" in line for line in logs.output))

    async def test_three_stops_end_topic(self):
        world = FakeWorld("stop")
        sched = Scheduler(world, interval_seconds=3600)
        world.group_followup.WAITS = (0.05, 0.05, 0.05)
        await sched.start()
        world.group_followup.schedule(sched, "g1", conversation="group:g1", reply_to="other:group:g1")
        await asyncio.sleep(0.8)
        await sched.stop()
        self.assertGreaterEqual(world.followups, 3)
        self.assertNotIn("group:g1", world.group_followup.topic, "3 次 stop 之后应该结束话题")

    async def test_continue_resets(self):
        world = FakeWorld("continue")
        sched = Scheduler(world, interval_seconds=3600)
        world.group_followup.WAITS = (0.05, 0.05, 0.05)
        await sched.start()
        world.group_followup.schedule(sched, "g1", conversation="group:g1", reply_to="other:group:g1")
        await asyncio.sleep(0.25)
        await sched.stop()
        self.assertGreaterEqual(world.followups, 2, "continue 之后还要继续跟进")
        self.assertEqual(set(world.routes), {("g1", "group:g1", "other:group:g1")})

    async def test_new_group_batch_cancels_only_its_queued_followup(self):
        world = FakeWorld()
        followup = world.group_followup
        sched = Scheduler(world, on_new_batch=followup.on_new_batch)
        for gid in ("g1", "g2"):
            followup.schedule(sched, gid, conversation="group:" + gid, reply_to="test:" + gid)
        followup.topic["group:g1"] = 2
        message = IncomingMessage("reader", "新消息", scene="group", conversation="group:g1")
        await sched.submit(message)
        queued = [job.coalesce for job in sched.queue.pending() if job.kind == JOB_WAIT]
        self.assertEqual(queued, ["wait:group:g2"])
        self.assertEqual(followup.topic["group:g1"], 2)

    async def test_buffered_group_message_leaves_followup_queued(self):
        world = FakeWorld()
        followup = world.group_followup
        sched = Scheduler(world, on_new_batch=followup.on_new_batch)
        followup.schedule(sched, "g1", conversation="group:g1", reply_to="test:g1")
        sched._conversations["group:g1"] = object()
        message = IncomingMessage("reader", "新消息", scene="group", conversation="group:g1")
        await sched.submit(message)
        self.assertEqual(sched.queue.pending()[0].kind, JOB_WAIT)
        self.assertEqual(sched._drain("group:g1"), [message])


if __name__ == "__main__":
    unittest.main(verbosity=2)
