# -*- coding: utf-8 -*-
"""调度器行为测试：用假世界，不花 token。"""
from __future__ import annotations

import asyncio
import sys
import types
import unittest
from pathlib import Path
from unittest.mock import Mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from world.engine import World  # noqa: E402
from world.deferred_replies import DeferredReplies  # noqa: E402
from world.jobs import JOB_MESSAGE, JOB_TICK  # noqa: E402
from world.scheduler import IncomingMessage, Scheduler  # noqa: E402
from world.stack import Session  # noqa: E402


class FakeWorld:
    def __init__(self, tick_delay: float = 3.0):
        self.cfg = types.SimpleNamespace(tick_minutes=60, sleep_start=23, sleep_end=8)
        self.state = types.SimpleNamespace(data={})
        self.tick_delay = tick_delay
        self.events = []
        self.started = asyncio.Event()

    async def tick(self, now=None, force=False, session=None):
        self.events.append("tick-start")
        self.started.set()
        remaining = self.tick_delay
        while remaining > 0:
            await asyncio.sleep(min(remaining, 0.01))
            remaining -= 0.01
            if session is not None:
                await session.checkpoint()
        self.events.append("tick-end")
        return {"spoke": 1}

    async def night(self, now=None):
        self.events.append("night")
        return {}

    async def on_batch(self, batch, drain=None, now=None, session=None):
        for item in batch:
            self.events.append("msg:" + item.text)
        self.events.append("batch:%d" % len(batch))
        return {"spoke": 1}

    async def on_message(self, uid, text, nickname="", scene="c2c"):
        return await self.on_batch([IncomingMessage(uid, text, nickname, scene)])

    async def on_defer(self, uid, note="", session=None, *, reply_to="", conversation=""):
        self.events.append(("defer", uid, conversation, reply_to))
        return {"spoke": 1}


class TestPendingCoalesce(unittest.IsolatedAsyncioTestCase):
    async def test_pending_coalesce_suppresses(self):
        from world.scheduler import Scheduler
        sched = Scheduler(FakeWorld(), interval_seconds=3600)
        sched._pending_coalesce = "game"
        self.assertFalse(sched.schedule("game", {}, coalesce="game"))
        self.assertEqual(sched.queue.qsize(), 0)
        sched._pending_coalesce = ""
        self.assertTrue(sched.schedule("game", {}, coalesce="game"))
        self.assertEqual(sched.queue.qsize(), 1)


class TestScheduleBeforePump(unittest.IsolatedAsyncioTestCase):
    async def test_schedule_before_pump_does_not_raise(self):
        sched = Scheduler(FakeWorld(), interval_seconds=3600)
        self.assertTrue(sched.schedule("game", {}, coalesce="game"))
        self.assertEqual(sched.queue.qsize(), 1)


class TestSchedulerLifecycle(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.world = FakeWorld()
        self.world.trace = types.SimpleNamespace(note=lambda text: None)
        self.runners = {}
        self.sched = Scheduler(self.world, merge_quiet=0)
        self.world.create_session = self._create_session
        self.sched._tasks.append(asyncio.create_task(self.sched._pump()))
        self.addAsyncCleanup(self.sched.stop)

    def _create_session(self, job, scheduler, **ids):
        return Session(job=job, scheduler=scheduler, runner=self.runners[job.kind], **ids)

    async def test_factory_failure_does_not_stop_dispatch(self):
        finished = asyncio.Future()
        hooks = []
        self.world.mods = types.SimpleNamespace(
            notify=lambda hook, payload: hooks.append((hook, payload["session"].job.kind)))

        async def normal(session):
            finished.set_result(session)

        self.runners["normal"] = normal
        with self.assertLogs("world.scheduler", level="ERROR") as messages:
            self.sched.schedule("missing", None, coalesce="first")
            self.sched.schedule("normal", None)
            session = await asyncio.wait_for(finished, 1)
        await asyncio.wait_for(session.done.wait(), 1)
        self.assertIn("kind=missing", messages.output[0])
        self.assertEqual(hooks, [("on_session_finished", "normal")])
        self.assertFalse(self.sched._tasks[0].done())

    async def test_cancel_parked_session_keeps_other_session_and_slot(self):
        parked = asyncio.Future()
        busy = asyncio.Future()
        later = asyncio.Event()
        release = asyncio.Event()
        order = []

        async def first(session):
            session.control.game_wait("first-token")
            parked.set_result(session)
            await World._handle_signal(self.world, [], session.control)

        async def second(session):
            busy.set_result(session)
            await release.wait()
            order.append("second finished")

        async def third(session):
            order.append("third started")
            later.set()

        self.runners.update(first=first, second=second, third=third)
        self.sched.schedule("first", None, coalesce="first")
        first_session = await asyncio.wait_for(parked, 1)
        self.sched.schedule("second", None, coalesce="second")
        second_session = await asyncio.wait_for(busy, 1)
        self.assertFalse(self.sched.schedule("first", None, coalesce="first"))

        self.sched.sessions.resume("early-first", "提前结果", first_session.job_id)
        await first_session.cancel("外部服务已关闭")
        await asyncio.wait_for(first_session.done.wait(), 1)
        self.assertIs(self.sched._running, second_session)
        self.assertFalse(self.sched.schedule("second", None, coalesce="second"))
        self.assertNotIn("first-token", self.sched.sessions.waiting)
        self.assertNotIn("early-first", self.sched.sessions.pending)
        self.assertEqual(first_session.wait_token, "")

        self.sched.schedule("third", None)
        await asyncio.sleep(0)
        self.assertFalse(later.is_set())
        release.set()
        await asyncio.wait_for(later.wait(), 1)
        self.assertEqual(order, ["second finished", "third started"])

    async def test_stop_joins_active_and_parked_sessions(self):
        parked = asyncio.Future()
        started = asyncio.Future()

        async def first(session):
            session.control.wait_for_event("stop-token")
            parked.set_result(session)
            await World._handle_signal(self.world, [], session.control)

        async def second(session):
            started.set_result(session)
            await asyncio.Event().wait()

        self.runners.update(first=first, second=second)
        self.sched.schedule("first", None)
        first_session = await asyncio.wait_for(parked, 1)
        self.sched.schedule("second", None)
        second_session = await asyncio.wait_for(started, 1)
        self.sched.resume_session("early-stop-token", "提前结果", first_session.job_id)
        await self.sched.stop()
        self.assertTrue(first_session.done.is_set())
        self.assertTrue(second_session.done.is_set())
        self.assertFalse(first_session.suspended.is_set())
        self.assertEqual(first_session.wait_token, "")
        self.assertEqual(self.sched.sessions.waiting, {})
        self.assertNotIn("early-stop-token", self.sched.sessions.pending)
        self.assertEqual(self.sched._sessions, {})
        self.assertIsNone(self.sched._running)

    async def test_completed_session_discards_its_unused_early_wait_result(self):
        finished = asyncio.Future()

        async def normal(session):
            self.sched.resume_session("unused-token", "本轮提前结果", session.job_id)
            self.sched.resume_session("unused-token", "另一轮结果", "other-job")
            finished.set_result(session)

        self.runners["normal"] = normal
        self.sched.schedule("normal", None)
        session = await asyncio.wait_for(finished, 1)
        await asyncio.wait_for(session.done.wait(), 1)
        self.assertEqual(self.sched.sessions.pending["unused-token"], {"other-job": "另一轮结果"})
        self.assertNotIn(session.job_id, self.sched.sessions.pending_at["unused-token"])

    async def test_cancel_before_runner_starts_releases_slot(self):
        cancelled = asyncio.Future()
        later = asyncio.Event()

        async def skipped(session):
            self.fail("已取消的 Session 不应开始执行")

        async def normal(session):
            later.set()

        def create_session(job, scheduler, **ids):
            session = self._create_session(job, scheduler, **ids)
            if job.kind == "skipped":
                def cancel():
                    session.task.cancel()
                    cancelled.set_result(session)
                asyncio.get_running_loop().call_soon(cancel)
            return session

        self.world.create_session = create_session
        self.runners.update(skipped=skipped, normal=normal)
        self.sched.schedule("skipped", None)
        self.sched.schedule("normal", None)
        session = await asyncio.wait_for(cancelled, 1)
        await asyncio.wait_for(later.wait(), 1)
        self.assertTrue(session.done.is_set())
        self.assertTrue(session.task.cancelled())

    async def test_child_resumes_only_after_root_can_reclaim_slot(self):
        child_parked = asyncio.Future()
        other_started = asyncio.Event()
        release_other = asyncio.Event()
        parent_finished = asyncio.Future()
        order = []

        async def child_runner(child):
            child.control.wait_for_event("child-token")
            child_parked.set_result(child)
            await World._handle_signal(self.world, [], child.control)
            order.append("child resumed")
            return "child result"

        async def parent_runner(parent):
            child = Session(job=types.SimpleNamespace(kind="child"), job_id="child")
            result = await parent.run_child(child, child_runner)
            order.append("parent resumed")
            parent_finished.set_result(result)

        async def other(session):
            other_started.set()
            await release_other.wait()
            order.append("other finished")

        self.runners.update(parent=parent_runner, other=other)
        self.sched.schedule("parent", None, coalesce="parent")
        child = await asyncio.wait_for(child_parked, 1)
        self.sched.schedule("other", None)
        await asyncio.wait_for(other_started.wait(), 1)
        self.assertIs(self.sched.sessions.waiting["child-token"], child)
        self.assertTrue(self.sched.resume_session("child-token", job_id=child.job_id))
        await asyncio.sleep(0)
        self.assertFalse(parent_finished.done())
        self.assertTrue(child.suspended.is_set())
        self.assertEqual(child.parent.resume_version, 0)
        self.assertFalse(self.sched.schedule("parent", None, coalesce="parent"))
        release_other.set()
        self.assertEqual(await asyncio.wait_for(parent_finished, 1), "child result")
        self.assertEqual(order, ["other finished", "child resumed", "parent resumed"])
        self.assertFalse(child.suspended.is_set())
        self.assertNotIn("child-token", self.sched.sessions.waiting)
        self.assertEqual(child.parent.resume_version, 1)

    async def test_stale_early_resume_leaves_session_waiting(self):
        parked = asyncio.Future()
        resumed = asyncio.Future()

        async def run(session):
            session.control.wait_for_event("token")
            parked.set_result(session)
            conv = []
            stop = await World._handle_signal(self.world, conv, session.control)
            resumed.set_result((stop, session.phase, session.control.signal, conv))

        self.runners["current"] = run
        self.sched.resume_session("token", "stale", job_id="old-job")
        self.sched.schedule("current", None)
        session = await asyncio.wait_for(parked, 1)
        self.assertTrue(session.suspended.is_set())
        self.assertFalse(resumed.done())
        self.assertTrue(self.sched.resume_session("token", "fresh", job_id=session.job_id))
        stop, phase, signal, conv = await asyncio.wait_for(resumed, 1)
        self.assertEqual((stop, phase, signal), (False, "running", ""))
        self.assertEqual(conv[0]["role"], "user")
        self.assertTrue(conv[0]["content"].endswith("fresh"))
        self.assertIn("事件接收时间", conv[0]["content"])

    async def test_message_preempts_tick_when_ordinary_job_is_queued(self):
        tick_started = asyncio.Event()
        message_finished = asyncio.Event()
        ordinary_finished = asyncio.Event()
        tick_finished = asyncio.Event()
        order = []

        async def tick(session):
            tick_started.set()
            try:
                await session.interrupt_event.wait()
                await session.checkpoint()
            finally:
                order.append("tick cleanup")
                tick_finished.set()

        async def ordinary(session):
            order.append("ordinary")
            ordinary_finished.set()

        async def message(session):
            order.append("message")
            message_finished.set()

        self.runners.update({JOB_TICK: tick, "ordinary": ordinary, JOB_MESSAGE: message})
        self.sched.schedule(JOB_TICK, None)
        await asyncio.wait_for(tick_started.wait(), 1)
        self.sched.schedule("ordinary", None, coalesce="ordinary")
        await asyncio.sleep(0)
        await self.sched.submit(IncomingMessage("u1", "抢占 tick"))
        await asyncio.wait_for(message_finished.wait(), 1)
        await asyncio.wait_for(ordinary_finished.wait(), 1)
        await asyncio.wait_for(tick_finished.wait(), 1)
        self.assertEqual(order, ["message", "ordinary", "tick cleanup"])
        self.assertEqual(self.sched.stats["preempted"], 1)

class TestScheduler(unittest.IsolatedAsyncioTestCase):
    async def test_message_preempts_tick(self):
        world = FakeWorld(tick_delay=0.3)
        sched = Scheduler(world, interval_seconds=3600, merge_quiet=0.05, merge_max=1)
        await sched.start()
        await sched.queue.put((JOB_TICK, None))
        await asyncio.wait_for(world.started.wait(), timeout=5)

        await sched.submit(IncomingMessage("u1", "你好"))
        await asyncio.sleep(1.2)
        await sched.stop()

        self.assertIn("tick-start", world.events)
        self.assertIn("tick-end", world.events, "tick 应暂停后继续完成")
        self.assertLess(world.events.index("msg:你好"), world.events.index("tick-end"))
        self.assertIn("msg:你好", world.events)
        self.assertEqual(sched.stats["preempted"], 1)

    async def test_tick_runs_when_alone(self):
        world = FakeWorld(tick_delay=0.01)
        sched = Scheduler(world, interval_seconds=3600, merge_quiet=0.05, merge_max=1)
        await sched.start()
        await sched.queue.put((JOB_TICK, None))
        await asyncio.sleep(0.4)
        await sched.stop()
        self.assertIn("tick-end", world.events)

    async def test_messages_are_serial(self):
        world = FakeWorld(tick_delay=0.01)
        sched = Scheduler(world, interval_seconds=3600, merge_quiet=0.05, merge_max=1)
        await sched.start()
        await sched.submit(IncomingMessage("u1", "第一句"))
        await sched.submit(IncomingMessage("u1", "第二句"))
        await asyncio.sleep(0.6)
        await sched.stop()
        self.assertLess(world.events.index("msg:第一句"), world.events.index("msg:第二句"))
        self.assertIn("batch:2", world.events, "同一会话连发应合并成一次处理")

    async def test_defer_fires_on_time(self):
        world = FakeWorld(tick_delay=0.01)
        world.state.data = {"pending": {"deferred": [
            {"id": "d1", "user_id": "u9", "at": "2020-01-01T00:00:00+08:00",
             "note": "回来问问", "status": "pending",
             "conversation": "group:42", "reply_to": "other:group:42"}
        ]}}
        world.state.save = Mock()
        deferred = DeferredReplies(world.state, poll_seconds=0.1)
        sched = Scheduler(world, interval_seconds=3600)
        await sched.start()
        deferred.start(sched.schedule)
        try:
            await asyncio.sleep(0.5)
        finally:
            await deferred.close()
            await sched.stop()
        self.assertIn(("defer", "u9", "group:42", "other:group:42"), world.events)
        self.assertEqual(world.state.data["pending"]["deferred"][0]["status"], "fired")
        world.state.save.assert_called_once_with()


if __name__ == "__main__":
    unittest.main(verbosity=2)
