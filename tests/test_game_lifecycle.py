"""用真实 Scheduler/Session 验证早到帧、断线、关机与重连的生命周期。"""
import asyncio
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch

from mod.game import mod as game
from mod.game.logs import GameLogBuffer
from world.engine import World
from world.scheduler import Scheduler


def picture(text="下一张画面", **fields):
    return dict({"type": "frame", "text": text, "awaiting_input": True,
                 "decision_round": "round-2"}, **fields)


class TestGameLifecycle(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.saved = game.STATE.copy()
        self.fallback = dict(game.FALLBACK_STATE)
        self.world = SimpleNamespace(
            cfg=SimpleNamespace(tick_minutes=60, sleep_start=23, sleep_end=8),
            state=SimpleNamespace(data={}), trace=SimpleNamespace(note=lambda text: None))
        self.scheduler = Scheduler(self.world)
        self.world.scheduler = self.scheduler
        self.world.mods = SimpleNamespace(
            notify=lambda hook, payload: game.on_session_finished(payload) if hook == "on_session_finished" else None)
        self.created = []
        self.runner = None

        def create(job, scheduler, **ids):
            session = game.create_session(self.world, job, scheduler, **ids)
            self.created.append(session)
            session.runner = self.runner
            return session

        self.world.create_session = create
        self.socket = SimpleNamespace(send_str=AsyncMock(), close=AsyncMock())
        game.STATE.update(world=self.world, ws=self.socket, session=None, session_obj=None,
                          recv_task=None, processor_task=None, recovery_task=None, start_task=None,
                          game="test", connection_id=10, waiting=None, seq=0, pending_notify=None,
                          inbox=asyncio.Queue(), logs=GameLogBuffer())
        game.FALLBACK_STATE.reset()
        game.FALLBACK_STATE.update(status="running", frame=picture("初始画面"))
        self.inbox = game.STATE["inbox"]
        self.processor = asyncio.create_task(game._processor_loop())
        game.STATE["processor_task"] = self.processor
        self.scheduler._tasks.append(asyncio.create_task(self.scheduler._pump()))
        self.cfg = patch.object(game, "_cfg", return_value={"games": []})
        self.cfg.start()

    async def asyncTearDown(self):
        await game._close()
        await self.scheduler.stop()
        if not self.processor.done():
            self.processor.cancel()
        await asyncio.gather(self.processor, return_exceptions=True)
        self.cfg.stop()
        game.STATE.clear()
        game.STATE.update(self.saved)
        game.FALLBACK_STATE.clear()
        game.FALLBACK_STATE.update(self.fallback)

    async def until(self, predicate):
        async def poll():
            while not predicate():
                await asyncio.sleep(0.001)
        await asyncio.wait_for(poll(), 1)

    def submit(self):
        self.assertTrue(self.scheduler.schedule("game", {}, coalesce="game"))

    @staticmethod
    def context(session):
        return SimpleNamespace(toolbox=SimpleNamespace(control=session.control))

    async def test_frame_before_tool_return_and_speech_is_consumed_after_wait_registration(self):
        speaking, release, resumed = asyncio.Event(), asyncio.Event(), asyncio.Event()

        async def send(payload):
            self.inbox.put_nowait({"type": "result", "status": "hang", "job_id": payload["job_id"]})
            self.inbox.put_nowait(picture(job_id=payload["job_id"]))

        # 模拟同批的慢发言，用消息列表检查登记等待后消费的恢复内容。
        notes = []
        async def run_with_notes(session):
            await game.console(self.context(session), {}, {"op": "input", "input": {"action": "act"}})
            speaking.set()
            await release.wait()
            await World._handle_signal(self.world, notes, session.control)
            game._mark_round_ended()
            resumed.set()

        self.runner = run_with_notes
        with patch.object(game, "_send", side_effect=send):
            self.submit()
            await asyncio.wait_for(speaking.wait(), 1)
            self.assertEqual(self.world.sessions.waiting, {})
            self.assertTrue(self.world.sessions.pending)
            release.set()
            await asyncio.wait_for(resumed.wait(), 1)
            await asyncio.wait_for(self.created[0].done.wait(), 1)
        self.assertIn("下一张画面", notes[-1]["content"])
        self.assertEqual(self.world.sessions.pending, {})
        self.assertEqual(self.world.sessions.waiting, {})

    async def test_end_then_frame_before_console_consumes_result_starts_next_session(self):
        first_returned, release, second_started = asyncio.Event(), asyncio.Event(), asyncio.Event()

        async def send(payload):
            self.inbox.put_nowait({"type": "result", "status": "end", "job_id": payload["job_id"]})
            self.inbox.put_nowait(picture("新决策画面"))

        async def run(session):
            if len(self.created) == 1:
                result = await game.console(self.context(session), {}, {"op": "input", "input": {"action": "act"}})
                self.assertEqual(result["result"], game.END_RESULT)
                first_returned.set()
                await release.wait()
            else:
                self.assertEqual(session.mod_state["game"]["frame"]["text"], "新决策画面")
                game._mark_round_ended()
                second_started.set()

        self.runner = run
        with patch.object(game, "_send", side_effect=send):
            self.submit()
            await asyncio.wait_for(first_returned.wait(), 1)
            self.assertEqual(game.STATE["pending_notify"]["frame"]["text"], "新决策画面")
            release.set()
            await asyncio.wait_for(second_started.wait(), 1)
            await asyncio.wait_for(self.created[-1].done.wait(), 1)
        self.assertEqual(len(self.created), 2)

    async def park(self, token="lost-frame"):
        async def run(session):
            if session.mod_state["game"]["status"] != "running":
                return  # 终止通知只报告原因，不再等待游戏帧。
            session.control.wait_for_event(token, "等待游戏下一帧")
            await World._handle_signal(self.world, [], session.control)
        self.runner = run
        self.submit()
        await self.until(lambda: token in self.world.sessions.waiting)
        return self.created[-1]

    async def test_stop_cancels_parked_session_and_releases_coalesce(self):
        old = await self.park()
        await game.console(None, {}, {"op": "stop"})
        await asyncio.wait_for(old.done.wait(), 1)
        self.assertEqual(old.phase, "finished")
        self.assertEqual(self.world.sessions.waiting, {})
        self.assertEqual(self.world.sessions.pending, {})
        self.socket.send_str.assert_awaited_once()
        self.assertTrue(self.scheduler.schedule("game", {}, coalesce="game"))

    async def test_socket_disconnect_and_game_end_cancel_wait_before_notifying(self):
        for message in (None, {"type": "end", "reason": "游戏已结束"}):
            with self.subTest(message=message):
                old = await self.park()
                self.inbox.put_nowait(message)
                await asyncio.wait_for(self.processor, 1)
                await asyncio.wait_for(old.done.wait(), 1)
                self.assertEqual(self.world.sessions.waiting, {})
                self.assertNotIn(old.job_id, self.scheduler._sessions)
                self.assertEqual(game._job_state()["status"], "idle")
                # 第二个分支重新建立测试连接，不启动额外游戏进程。
                self.scheduler.cancel("game")
                if message is None:
                    game.STATE.update(ws=self.socket, session_obj=None, inbox=asyncio.Queue())
                    game.FALLBACK_STATE.update(status="running", frame=picture())
                    self.inbox = game.STATE["inbox"]
                    self.processor = asyncio.create_task(game._processor_loop())
                    game.STATE["processor_task"] = self.processor

    async def test_self_stop_returns_result_without_cancelling_own_tool(self):
        returned = asyncio.Future()
        async def run(session):
            result = await game.console(self.context(session), {}, {"op": "stop"})
            returned.set_result(result)
        self.runner = run
        self.submit()
        result = await asyncio.wait_for(returned, 1)
        self.assertIn("已关机", result["result"])
        await asyncio.wait_for(self.created[0].done.wait(), 1)
        self.assertFalse(self.created[0].task.cancelled())

    async def test_close_before_wait_registration_removes_early_resume(self):
        speaking = asyncio.Event()
        async def run(session):
            session.control.wait_for_event("early-token")
            self.world.sessions.resume("early-token", "提前画面", session.job_id)
            speaking.set()
            await asyncio.Event().wait()
        self.runner = run
        self.submit()
        await asyncio.wait_for(speaking.wait(), 1)
        old = self.created[0]
        await game._close()
        await asyncio.wait_for(old.done.wait(), 1)
        self.assertEqual(self.world.sessions.pending, {})
        self.assertEqual(self.world.sessions.waiting, {})

    async def test_old_processor_and_close_cannot_modify_new_connection(self):
        old_id = game.STATE["connection_id"]
        game.STATE["processor_task"] = None  # 模拟旧任务已脱离当前连接引用，但迟到返回。
        await game._close()
        new_socket = SimpleNamespace(close=AsyncMock())
        game.STATE.update(ws=new_socket, inbox=asyncio.Queue())
        game.FALLBACK_STATE.update(status="connecting", frame=None)
        self.inbox.put_nowait(picture("旧连接迟到帧"))
        await asyncio.wait_for(self.processor, 1)
        await game._close(expected_id=old_id)
        self.assertIs(game.STATE["ws"], new_socket)
        self.assertEqual(game._job_state()["status"], "connecting")
        self.assertIsNone(game._job_state()["frame"])
        new_socket.close.assert_not_awaited()

    async def test_old_session_cannot_send_inputs_into_reconnected_game(self):
        old = await self.park()
        await game._close()
        game.STATE["ws"] = self.socket
        game.FALLBACK_STATE.update(status="running", frame=picture())
        with patch.object(game, "_send", new_callable=AsyncMock) as send:
            result = await game.console(self.context(old), {}, {"op": "input", "input": {"action": "old"}})
        self.assertIn("已结束", result["error"])
        send.assert_not_awaited()

    async def test_old_finish_callback_cannot_rewrite_new_round_pending(self):
        old = await self.park()
        await game._close()
        game.STATE["ws"] = self.socket
        game.FALLBACK_STATE.update(status="running", frame=picture())
        from world.jobs import Job
        current = game.create_session(self.world, Job("game"), self.scheduler, job_id="new-game")
        current.mod_state["game"]["round_ended"] = True
        pending = {"text": "新连接的下一轮", "connection_id": game.STATE["connection_id"]}
        game.STATE["pending_notify"] = pending
        game.on_session_finished({"session": old})
        self.assertTrue(current.mod_state["game"]["round_ended"])
        self.assertIs(game.STATE["pending_notify"], pending)
