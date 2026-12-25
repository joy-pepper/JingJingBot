"""真实 Scheduler / Engine 链路：协作抢占、流式片段、提示词刷新和因果时间。"""
import asyncio
import json
from copy import deepcopy
from datetime import datetime
from pathlib import Path
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import httpx

from world.config import WorldConfig
from world.engine import World
from world.jobs import Job
from world.prompt import build_messages
from world.scheduler import Scheduler
from world.stack import Session
from world.tools import Toolbox


def call(name, ident):
    return {"id": ident, "type": "function",
            "function": {"name": name, "arguments": "{}"}}


class PreemptionTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        cfg = WorldConfig(root / "brain", root / "room", root / "image", root / "audio", "", "", "")
        self.world = World(cfg, mod_root=root / "mod")
        self.addAsyncCleanup(self.world.close)
        self.scheduler = Scheduler(self.world, merge_quiet=0)
        self.world.scheduler = self.scheduler
        self.created = []
        self.runners = {}

        def factory(job, scheduler, **ids):
            session = Session(job, scheduler=scheduler, runner=self.runners[job.kind], **ids)
            self.created.append(session)
            return session

        self.world.create_session = factory
        self.scheduler._tasks.append(asyncio.create_task(self.scheduler._pump()))
        self.addAsyncCleanup(self.scheduler.stop)

    async def engine(self, session):
        messages = build_messages(
            self.world.cfg, self.world.persona, self.world.state, self.world.relations,
            self.world.memory, self.world.room, datetime.now().astimezone(),
            scene="test", incoming="仅此一次的原始任务", conversation="test",
            groups=self.world.groups, ids=self.world.ids,
            mod_status=self.world.mod_status_lines())
        result, toolbox, spoke = await self.world._run(
            messages, ctx={"scene": "test"}, session=session,
            rounds=4, allow_tools_last=True)
        return {"tools": len(toolbox.log), "spoke": spoke}

    async def test_stream_interrupt_retains_fragments_and_refreshes_world(self):
        started = asyncio.Event()
        cancelled = asyncio.Event()
        requests = []
        status = ["角色未在直播"]
        self.world.mod_status_lines = lambda: list(status)
        prefix = ["抢占前顶部提示"]
        self.world.mods.mods["top_test"] = SimpleNamespace(
            prompt_prefix=lambda scene: prefix[0])

        async def stream(payload, on_reasoning, progress):
            requests.append(deepcopy(payload["messages"]))
            if len(requests) == 1:
                progress.update(content=["已经生成的半句话"], reasoning=["已生成推理片段"],
                                calls={0: call("never_execute", "fragment")}, usage={})
                progress["calls"][0]["function"]["arguments"] = '{"partial":'
                started.set()
                try:
                    await asyncio.Event().wait()
                finally:
                    cancelled.set()
            return {"content": "重新观察后完成", "tool_calls": [], "usage": {}}

        async def urgent(session):
            status[:] = ["角色正在直播；最近切换：2026-11-26T12:00:00+08:00"]
            prefix[:] = ["抢占后顶部提示"]
            self.world.persona = dict(self.world.persona, traits=["刷新后的人物偏好"])
            self.world.memory.remember("中断期间新增记忆")
            self.world.memory.log("say", "中断期间新增聊天", {"conversation": "test"})
            return {"resume_note": "先处理左边"}

        self.runners.update(task=self.engine, urgent=urgent)
        self.world.llm._stream = stream
        self.scheduler.schedule("task", {}, priority=2, coalesce="task")
        await asyncio.wait_for(started.wait(), 2)
        original = self.created[0]
        self.scheduler.schedule("urgent", {}, priority=0)
        await asyncio.wait_for(original.done.wait(), 3)
        self.assertTrue(cancelled.is_set())
        self.assertFalse(original.task.cancelled())
        self.assertEqual(len([s for s in self.created if s.job.kind == "task"]), 1)
        fragment = original.interrupted_generations[0]
        self.assertEqual(fragment["reasoning"], "已生成推理片段")
        self.assertEqual(fragment["tool_calls"][0]["function"]["arguments"], '{"partial":')
        prompt = "\n".join(m["content"] for m in requests[1] if m["role"] == "system")
        for text in ("角色正在直播", "刷新后的人物偏好", "中断期间新增记忆", "中断期间新增聊天"):
            self.assertIn(text, prompt)
        self.assertNotIn("角色未在直播", prompt)
        self.assertIn("抢占前顶部提示", requests[0][0]["content"])
        self.assertLess(prompt.index("抢占后顶部提示"), prompt.index("【人设】"))
        self.assertEqual(prompt.count("抢占后顶部提示"), 1)
        self.assertNotIn("抢占前顶部提示", prompt)
        self.assertNotIn("抢占前顶部提示", "\n".join(m["content"] for m in original.messages))
        self.assertNotIn("仅此一次的原始任务", prompt)
        first_context = next(m for m in requests[0] if "【Session 上下文开始】" in m["content"])
        resumed_context = next(m for m in requests[1] if "【Session 上下文开始】" in m["content"])
        self.assertEqual(first_context, resumed_context)
        self.assertIn(original.context_started_at, resumed_context["content"])
        self.assertIn(original.prompt_updated_at, prompt)
        self.assertEqual(prompt.splitlines()[-2], "【提示词更新时间：" + original.prompt_updated_at + "】")
        self.assertTrue(all(m["role"] != "system" for m in original.messages))
        context = "\n".join(m["content"] for m in original.messages)
        for text in ("已经生成的半句话", "先处理左边", "中断/挂起时间", "恢复时间"):
            self.assertIn(text, context)
        self.assertFalse(any(m.get("tool_calls") for m in original.messages))

    async def test_preempt_after_committed_tool_skips_remaining_calls(self):
        executed = []
        requests = []
        urgent_done = asyncio.Event()

        async def turn(messages, **kwargs):
            requests.append(deepcopy(messages))
            if len(requests) == 1:
                return {"tool_calls": [call("committed", "one"), call("stale", "two")]}
            return {"content": "完成", "tool_calls": []}

        async def execute(toolbox, name, args):
            executed.append(name)
            self.scheduler.schedule("urgent", {}, priority=0)
            await self.created[0].interrupt_event.wait()
            return "已提交成功，不得重放"

        async def urgent(session):
            urgent_done.set()
            return {"resume_note": "改变目标"}

        self.runners.update(task=self.engine, urgent=urgent)
        self.world.llm.turn = turn
        with patch.object(Toolbox, "execute", execute):
            self.scheduler.schedule("task", {}, priority=2)
            await asyncio.wait_for(urgent_done.wait(), 2)
            original = self.created[0]
            await asyncio.wait_for(original.done.wait(), 2)
        self.assertEqual(executed, ["committed"])
        rows = requests[1]
        start = next(i for i, row in enumerate(rows) if row.get("tool_calls"))
        self.assertEqual([m["role"] for m in rows[start:start + 3]], ["assistant", "tool", "tool"])
        self.assertIn("已提交成功", rows[start + 1]["content"])
        self.assertIn("未执行", rows[start + 2]["content"])
        self.assertIn("开始时间", rows[start + 1]["content"])
        self.assertIn("工具完成时间", rows[start + 1]["content"])

    async def test_event_resume_uses_queue_and_preserves_event_timestamp(self):
        parked = asyncio.Event()
        busy = asyncio.Event()
        release = asyncio.Event()
        completed = asyncio.Event()
        order = []
        context = []

        async def task(session):
            session.control.wait_for_event("frame")
            parked.set()
            await self.world._handle_signal(context, session.control)
            order.append("resumed")
            completed.set()

        async def blocker(session):
            busy.set()
            await release.wait()

        async def middle(session):
            order.append("middle")

        self.runners.update(task=task, blocker=blocker, middle=middle)
        self.scheduler.schedule("task", {}, priority=2)
        await asyncio.wait_for(parked.wait(), 1)
        self.scheduler.schedule("blocker", {}, priority=0)
        await asyncio.wait_for(busy.wait(), 1)
        self.world.sessions.resume("frame", "新画面", self.created[0].job_id,
                                   at="2026-11-25T23:59:58+08:00")
        self.scheduler.schedule("middle", {}, priority=1)
        release.set()
        await asyncio.wait_for(completed.wait(), 1)
        self.assertEqual(order, ["middle", "resumed"])
        self.assertIn("2026-11-25T23:59:58+08:00", context[0]["content"])
        self.assertTrue(self.created[0].resumed_at)

    async def test_event_wait_rebuilds_the_same_sessions_top_prompt(self):
        mod = SimpleNamespace(
            PROMPT_SECTIONS=[{"scene": "test", "position": "top", "text": "挂起前顶部提示"}])
        self.world.mods.mods["top_test"] = mod
        parked = asyncio.Event()
        requests = []

        async def turn(messages, **kwargs):
            requests.append(deepcopy(messages))
            if len(requests) == 1:
                return {"tool_calls": [call("await_frame", "frame-call")]}
            return {"content": "完成", "tool_calls": []}

        async def execute(toolbox, name, args):
            toolbox.control.wait_for_event("top-frame")
            parked.set()
            return "操作已提交"

        self.runners["task"] = self.engine
        self.world.llm.turn = turn
        with patch.object(Toolbox, "execute", execute):
            self.scheduler.schedule("task", None)
            await asyncio.wait_for(parked.wait(), 2)
            session = self.created[0]
            mod.PROMPT_SECTIONS[0]["text"] = "挂起后顶部提示"
            self.world.sessions.resume("top-frame", "收到新画面", session.job_id)
            await asyncio.wait_for(session.done.wait(), 2)

        self.assertEqual(len(self.created), 1)
        self.assertEqual(len(requests), 2)
        self.assertIn("挂起前顶部提示", requests[0][0]["content"])
        prompt = requests[1][0]["content"]
        self.assertLess(prompt.index("挂起后顶部提示"), prompt.index("【人设】"))
        self.assertEqual(prompt.count("挂起后顶部提示"), 1)
        self.assertNotIn("挂起前顶部提示", prompt)
        self.assertIn("收到新画面", "\n".join(m["content"] for m in session.messages))
        self.assertTrue(all(m["role"] != "system" for m in session.messages))

    async def test_same_priority_does_not_interrupt(self):
        ready = asyncio.Event()
        release = asyncio.Event()
        done = asyncio.Event()

        async def first(session):
            ready.set()
            await release.wait()
            self.assertFalse(session.interrupt_event.is_set())

        async def second(session):
            done.set()

        self.runners.update(first=first, second=second)
        self.scheduler.schedule("first", {}, priority=0)
        await asyncio.wait_for(ready.wait(), 1)
        self.scheduler.schedule("second", {}, priority=0)
        await asyncio.sleep(0)
        self.assertFalse(done.is_set())
        release.set()
        await asyncio.wait_for(done.wait(), 1)

    async def test_nested_priority_interruptions_keep_each_session(self):
        started = asyncio.Event()
        middle_started = asyncio.Event()
        finished = asyncio.Event()
        order = []

        async def low(session):
            started.set()
            await session.interrupt_event.wait()
            await session.checkpoint()
            order.append("low")
            self.assertIn("中层结果", str(session.drain_inbox()))
            finished.set()

        async def middle(session):
            middle_started.set()
            await session.interrupt_event.wait()
            await session.checkpoint()
            order.append("middle")
            self.assertIn("最高层结果", str(session.drain_inbox()))
            return {"resume_note": "中层结果"}

        async def highest(session):
            order.append("highest")
            return {"resume_note": "最高层结果"}

        self.runners.update(low=low, middle=middle, highest=highest)
        self.scheduler.schedule("low", {}, priority=2)
        await asyncio.wait_for(started.wait(), 1)
        self.scheduler.schedule("middle", {}, priority=0)
        await asyncio.wait_for(middle_started.wait(), 1)
        self.scheduler.schedule("highest", {}, priority=-1)
        await asyncio.wait_for(finished.wait(), 1)
        self.assertEqual(order, ["highest", "middle", "low"])
        self.assertEqual(len(self.created), 3)
        self.assertTrue(all(not s.task.cancelled() for s in self.created))

    async def test_active_child_pauses_root_and_receives_handoff(self):
        started = asyncio.Event()
        finished = asyncio.Event()
        children = []

        async def child_runner(child):
            children.append(child)
            started.set()
            await child.root().interrupt_event.wait()
            await child.checkpoint()
            self.assertIn("子任务新要求", str(child.drain_inbox()))
            return "child-result"

        async def parent(session):
            child = Session(Job("child"), job_id="child-1")
            result = await session.run_child(child, child_runner)
            self.assertEqual(result, "child-result")
            self.assertEqual(session.resume_version, 1)
            finished.set()

        async def urgent(session):
            return {"resume_note": "子任务新要求"}

        self.runners.update(parent=parent, urgent=urgent)
        self.scheduler.schedule("parent", {}, priority=2)
        await asyncio.wait_for(started.wait(), 1)
        self.scheduler.schedule("urgent", {}, priority=0)
        await asyncio.wait_for(finished.wait(), 1)
        self.assertEqual(children[0].resume_version, 1)
        self.assertEqual(self.created[0].active_child, None)

    async def test_cancel_preempted_root_does_not_release_other_slot(self):
        started = asyncio.Event()
        busy = asyncio.Event()
        release = asyncio.Event()

        async def task(session):
            started.set()
            await session.interrupt_event.wait()
            await session.checkpoint()
            self.fail("已经终止的任务不能恢复")

        async def urgent(session):
            busy.set()
            await release.wait()

        self.runners.update(task=task, urgent=urgent)
        self.scheduler.schedule("task", {}, priority=2)
        await asyncio.wait_for(started.wait(), 1)
        original = self.created[0]
        self.scheduler.schedule("urgent", {}, priority=0)
        await asyncio.wait_for(busy.wait(), 1)
        await original.cancel("外部服务关闭")
        self.assertIs(self.scheduler._running, self.created[1])
        self.assertFalse(any(j.resume_session is original for j in self.scheduler.queue.pending()))
        release.set()

    async def test_sse_parser_preserves_partial_tool_json_and_closes_stream(self):
        ready = asyncio.Event()
        closed = asyncio.Event()

        class Bytes(httpx.AsyncByteStream):
            async def __aiter__(self):
                yield b'data: {"choices":[{"delta":{"content":"partial","reasoning_content":"reason","tool_calls":[{"index":0,"id":"one","function":{"name":"test","arguments":"{\\\"x\\\":"}}]}}]}\n\n'
                ready.set()
                await asyncio.Event().wait()

            async def aclose(self):
                closed.set()

        self.world.cfg.base_url = "https://example.invalid"
        self.world.llm._client = httpx.AsyncClient(transport=httpx.MockTransport(
            lambda request: httpx.Response(200, stream=Bytes())))
        event = asyncio.Event()
        request = asyncio.create_task(self.world.llm.turn([], interrupt_event=event))
        await asyncio.wait_for(ready.wait(), 1)
        event.set()
        result = await asyncio.wait_for(request, 1)
        self.assertEqual(result["finish"], "interrupted")
        self.assertEqual(result["content"], "partial")
        self.assertEqual(result["reasoning"], "reason")
        self.assertEqual(result["tool_calls"][0]["function"]["arguments"], '{"x":')
        self.assertTrue(closed.is_set())

    async def test_live_switch_timestamp_survives_status_queries(self):
        from mod.live import mod as live
        path = self.world.cfg.brain_dir / "live-test.json"
        path.write_text('{"mode":"on"}', encoding="utf-8")
        with patch.object(live, "_config_path", return_value=path), patch.dict(live.STATE):
            live.set_mode("off")
            first = json.loads(path.read_text(encoding="utf-8"))["mode_changed_at"]
            live.set_mode("off")
            live.set_mode("status")
            self.assertEqual(first, json.loads(path.read_text(encoding="utf-8"))["mode_changed_at"])
            self.assertIn(first, live.status_lines()[0])

    async def test_live_does_not_enable_itself_without_valid_mode(self):
        from mod.live import mod as live
        path = self.world.cfg.brain_dir / "missing-live-settings.json"
        with patch.object(live, "_config_path", return_value=path), patch.dict(live.STATE):
            self.assertFalse(live.is_active())
            path.write_text("{}", encoding="utf-8")
            self.assertFalse(live.is_active())
            path.write_text("{", encoding="utf-8")
            with self.assertLogs(live.log, level="WARNING") as messages:
                live.SETUP(self.world)
            self.assertIn("直播模式为关闭", messages.output[0])
            self.assertFalse(live.is_active())

    async def test_game_status_timestamp_tracks_changes_not_observations(self):
        from mod.game import mod as game
        state = {"status": "idle"}
        with patch.dict(game.STATE), patch.object(game, "_job_state", return_value=state):
            game._set_status("connecting")
            first = game.STATE["status_changed_at"]
            game._set_status("connecting")
            self.assertEqual(first, game.STATE["status_changed_at"])
            self.assertIn(first, game.status_lines()[0])
            game._set_status("idle")
            self.assertEqual(game.STATE["last_status"], "idle")
            self.assertIn("关闭", game.status_lines()[0])

    async def test_outgoing_receipt_has_actual_send_time_in_context(self):
        finished = asyncio.Event()
        send = call("send_message", "send-one")
        send["function"]["arguments"] = json.dumps({"text": "测试发送"})
        self.world.llm.turn = AsyncMock(side_effect=[
            {"tool_calls": [send]}, {"content": "完成", "tool_calls": []}])
        self.world.emitter = AsyncMock()

        async def task(session):
            await self.world._run(
                [{"role": "system", "content": "测试发送"},
                 {"role": "user", "content": "开始"}],
                ctx={"scene": "test", "conversation": "test", "reply_to": "web:u1"},
                session=session, rounds=3)
            finished.set()

        self.runners["task"] = task
        self.scheduler.schedule("task", {})
        await asyncio.wait_for(finished.wait(), 2)
        self.world.emitter.assert_awaited_once_with("web:u1", "测试发送")
        context = "\n".join(m["content"] for m in self.created[0].messages)
        self.assertIn("发送时间：", context)
        self.assertIn("消息已发送至 web:u1", context)
        self.assertIn("工具完成时间", context)
