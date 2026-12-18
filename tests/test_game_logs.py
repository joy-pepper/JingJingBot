# -*- coding: utf-8 -*-
"""独立日志的排序、时间、局隔离，以及不干扰决策轮的回归测试。"""
import asyncio
import copy
import json
import types
import unittest
from datetime import timedelta
from pathlib import Path
from unittest.mock import AsyncMock, patch

from mod.game import mod as game
from mod.game.frame import render_frame, render_logs, MAX_LOG_SECTION
from mod.game.logs import GameLogBuffer, timestamp
from mod.game.state import GameState
from world.stack import Session


def frame(text="当前画面", run_id="run-a"):
    return {"type": "frame", "text": text, "run_id": run_id,
            "timestamp": "2026-11-25T18:20:02.300+08:00", "awaiting_input": True,
            "controls": ['{"button":"continue"}']}


def log(i=1, run_id="run-a", **kwargs):
    return dict({"type": "log", "run_id": run_id, "text": "实际事件%s" % i,
                 "timestamp": "2026-11-25T18:20:%02d.120+08:00" % i}, **kwargs)


def buffer_with_logs():
    buffer = GameLogBuffer()
    for i in range(1, 4):
        buffer.add(log(i))
    return buffer


class TestGameLogBuffer(unittest.TestCase):
    def test_chronological_sort_and_receive_order_ties_across_timezones(self):
        buffer = GameLogBuffer()
        buffer.add(log(3))
        buffer.add(log(1))
        buffer.add(log(2, timestamp="2026-11-25T10:20:01.120Z"))
        self.assertEqual([row.text for row in buffer.records], ["实际事件1", "实际事件2", "实际事件3"])
        self.assertEqual([row.seq for row in buffer.records], [2, 3, 1])

    def test_duplicate_text_is_not_dropped(self):
        buffer = GameLogBuffer()
        buffer.add(log())
        buffer.add(log())
        self.assertEqual(len(buffer.records), 2)
        self.assertNotEqual(buffer.records[0].seq, buffer.records[1].seq)

    def test_missing_or_invalid_time_uses_labeled_fixed_receive_time(self):
        for bad_time in (None, "bad", "2026-11-25T18:20:01", 12):
            buffer = GameLogBuffer()
            buffer.add(log(timestamp=bad_time, _received_at="2026-11-25T10:20:01.500Z"))
            first = render_logs(buffer.records)
            self.assertIn("2026-11-25 10:20:01.500+00:00（接收时间）", first)
            self.assertEqual(first, render_logs(buffer.records))

    def test_timestamp_supports_dotnet_precision_and_utc_suffix(self):
        dt = timestamp("2026-11-25T18:20:01.1234567+08:00")
        self.assertEqual(dt.microsecond, 123456)
        self.assertEqual(dt.utcoffset(), timedelta(hours=8))
        self.assertEqual(timestamp("2026-11-25T10:20:01.1Z").microsecond, 100000)

    def test_bad_text_does_not_clear_run_or_stop_valid_events(self):
        buffer = buffer_with_logs()
        for text in (None, [], {}, "   "):
            buffer.add(log(run_id="run-b", text=text))
        self.assertEqual(buffer.run_id, "run-a")
        self.assertEqual(len(buffer.records), 3)
        buffer.add(log(4, text="真实\n事件"))
        self.assertEqual(buffer.records[-1].text, "真实 事件")

    def test_buffer_and_text_are_bounded_and_keep_newest_events(self):
        buffer = GameLogBuffer()
        for i in range(150):
            buffer.add(log(text="长" * 600 + "tail", timestamp="2026-11-25T18:20:01+08:00"))
        self.assertEqual(len(buffer.records), 100)
        self.assertEqual(buffer.records[0].seq, 51)
        self.assertEqual(buffer.records[-1].seq, 150)
        self.assertLessEqual(len(buffer.records[-1].text), 200)
        self.assertNotIn("tail", buffer.records[-1].text)
        buffer.add(log(text="迟到的旧事件", timestamp="2026-11-24T18:20:01Z"))
        self.assertNotIn("迟到的旧事件", [row.text for row in buffer.records])

    def test_new_run_clears_and_late_old_run_cannot_switch_back(self):
        buffer = buffer_with_logs()
        old = buffer.prepare_frame(frame())
        buffer.add(log(4, run_id="run-b"))
        buffer.add(log(5, run_id="run-a"))
        self.assertEqual(buffer.run_id, "run-b")
        self.assertEqual([row.text for row in buffer.records], ["实际事件4"])
        self.assertIsNone(buffer.prepare_frame(frame()))
        self.assertEqual(buffer.for_frame(old), [])

    def test_frame_can_announce_new_run_before_any_log(self):
        buffer = buffer_with_logs()
        buffer.prepare_frame(frame(run_id="run-b"))
        self.assertEqual(buffer.run_id, "run-b")
        self.assertEqual(buffer.records, [])
        buffer.add(log(4, run_id="run-b"))
        self.assertEqual(len(buffer.records), 1)

    def test_optional_run_id_and_timestamp_need_no_game_side_sequencing(self):
        buffer = GameLogBuffer()
        message = {"type": "log", "text": "最简日志", "_received_at": "2026-11-25T10:20:00Z"}
        buffer.add(message)
        picture = buffer.prepare_frame({"text": "旧游戏画面"})
        self.assertEqual(buffer.for_frame(picture)[0].text, "最简日志")
        self.assertNotIn("seq", message)


class TestGameLogRendering(unittest.TestCase):
    def test_latest_window_and_frame_times_are_read_only(self):
        buffer = buffer_with_logs()
        picture = frame()
        before = copy.deepcopy(picture)
        view = render_frame(picture, 2, logs=buffer.for_frame(picture))
        self.assertNotIn("实际事件1", view)
        self.assertLess(view.index("实际事件2"), view.index("实际事件3"))
        self.assertIn("较早日志已省略", view)
        self.assertIn("【画面时间】2026-11-25 18:20:02.300+08:00", view)
        self.assertIn("2026-11-25 18:20:03.120+08:00", view)
        self.assertIn("操作方式：", view)
        self.assertEqual(picture, before)
        self.assertEqual(len(buffer.records), 3)
        buffer.add(log(4))
        self.assertNotIn("实际事件4", view)
        self.assertIn("实际事件4", render_frame(picture, logs=buffer.for_frame(picture)))

    def test_zero_hides_logs_and_legacy_frame_does_not_consume_buffer(self):
        buffer = buffer_with_logs()
        view = render_frame(frame(), 0, logs=buffer.records)
        self.assertNotIn("游戏日志", view)
        self.assertIn("当前画面", view)
        self.assertIn("画面时间】未知", render_frame({"text": "旧游戏"}))
        self.assertEqual(len(buffer.records), 3)

    def test_frame_missing_game_timestamp_preserves_receive_time(self):
        buffer = GameLogBuffer()
        picture = buffer.prepare_frame({"text": "旧游戏", "_received_at": "2026-11-25T10:20:00Z"})
        view = render_frame(picture)
        self.assertIn("2026-11-25 10:20:00.000+00:00（接收时间）", view)
        self.assertEqual(view, render_frame(picture))

    def test_long_section_does_not_hide_controls_or_newest_event(self):
        buffer = GameLogBuffer()
        for i in range(100):
            buffer.add(log(text="长" * 600, timestamp="2026-11-25T10:20:00Z"))
        buffer.add(log(text="最后一个事件", timestamp="2026-11-25T10:21:00Z"))
        view = render_logs(buffer.records, 10000)
        self.assertLessEqual(len(view), MAX_LOG_SECTION)
        self.assertIn("最后一个事件", view)
        self.assertIn("较早日志已省略", view)
        self.assertIn("操作方式：", render_frame(frame(), 10000, logs=buffer.records))
        self.assertIn("实际事件3", render_logs(buffer_with_logs().records, "bad config"))

    def test_schema_supports_independent_minimal_log_and_frame_metadata(self):
        path = Path(__file__).resolve().parents[1] / "mod/game/game_protocol.schema.json"
        schema = json.loads(path.read_text(encoding="utf-8"))
        self.assertIn({"$ref": "#/$defs/log"}, schema["oneOf"])
        self.assertEqual(set(schema["$defs"]["log"]["required"]), {"type", "text"})
        self.assertNotIn("logs", schema["$defs"]["frame"]["properties"])
        for props in (schema["$defs"]["frame"]["properties"],
                      schema["$defs"]["result"]["properties"]["frame"]["properties"]):
            self.assertIn("timestamp", props)
            self.assertIn("run_id", props)


class TestGameLogPaths(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.saved_state = game.STATE.copy()
        self.cfg = patch.object(game, "_cfg", return_value={"recent_log_count": 2})
        self.cfg.start()
        self.session = Session(job=types.SimpleNamespace(kind="game"), scene="game", job_id="job-a")
        self.session.mod_state = {"game": GameState(status="running", frame=frame(), input_log=[])}
        self.world = types.SimpleNamespace(scheduler=types.SimpleNamespace(schedule=lambda *a, **kw: True))
        game.STATE.update({"session_obj": self.session, "game": "test-game", "ws": types.SimpleNamespace(close=AsyncMock()),
                           "world": self.world, "waiting": None, "pending_notify": None,
                           "logs": buffer_with_logs(), "recv_task": None, "processor_task": None,
                           "recovery_task": None})
        self.ctx = types.SimpleNamespace(toolbox=types.SimpleNamespace(control=self.session.control))

    def tearDown(self):
        game.STATE.clear()
        game.STATE.update(self.saved_state)
        self.cfg.stop()

    def assert_recent_logs(self, view):
        self.assertIn("实际事件2", view)
        self.assertIn("实际事件3", view)
        self.assertNotIn("实际事件1", view)

    async def process(self, *messages):
        game.STATE["inbox"] = asyncio.Queue()
        task = asyncio.create_task(game._processor_loop())
        try:
            for message in messages:
                await game.STATE["inbox"].put(message)
            await asyncio.sleep(0)
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    async def test_status_and_hang_resume_show_latest_independent_logs(self):
        status = await game.console(self.ctx, None, {"op": "status"})
        self.assert_recent_logs(status["result"])
        self.assert_recent_logs(game._resume_note(frame()))
        await self.process(log(4))
        self.assertIn("实际事件4", game._resume_note(frame()))

    async def test_snapshot_keeps_time_and_uses_latest_logs(self):
        async def send(payload):
            game.STATE["logs"].add(log(4))
            game._resolve_waiting({"frame": frame("主动读取")})
        with patch.object(game, "_send", side_effect=send):
            result = await game.console(self.ctx, None, {"op": "snapshot"})
        self.assertIn("实际事件4", result["result"])
        self.assertIn("主动读取", result["result"])
        self.assertIn("18:20:02.300", result["result"])

    async def test_input_result_frame_is_shown_on_reject_and_success(self):
        for status in ("reject", "ok"):
            async def send(payload):
                game._resolve_waiting({"status": status, "reason": "目标已变化", "frame": frame()})
            with patch.object(game, "_send", side_effect=send):
                result = await game.console(self.ctx, None, {"op": "input", "input": {"button": "continue"}})
            self.assert_recent_logs(result.get("error") or result["result"])

    async def test_malformed_outer_input_lists_examples_without_sending(self):
        with patch.object(game, "_send") as send:
            for params in ({"action": "play", "frame_id": 19}, {"op": "play"}, {"op": "input", "input": []}):
                result = await game.console(self.ctx, None, params)
                self.assertIn('item_use("游戏机", {"op":"input","input":{"button":"continue"}})', result["error"])
            send.assert_not_called()
        self.assertIn("运行中", (await game.console(self.ctx, None, {}))["result"])

    async def test_configured_input_wait_and_rejection_use_latest_frame(self):
        latest = dict(frame(), controls=['{"action":"next_round","frame_id":20}'])

        async def send(payload):
            pending = await game.console(self.ctx, None, {"op": "snapshot"})
            self.assertIn("上一条请求", pending["error"])
            await self.process({"type": "result", "status": "reject", "reason": "画面已更新", "frame": latest})

        with patch.object(game, "_game", return_value={"input_timeout": 135}), \
             patch.object(game, "_send", side_effect=send), \
             patch.object(asyncio, "wait_for", wraps=asyncio.wait_for) as wait:
            result = await game.console(self.ctx, None, {"op": "input", "input": {"frame_id": 19}})
        self.assertEqual(wait.await_args.kwargs["timeout"], 135)
        self.assertIn('item_use("游戏机", {"op":"input","input":{"action":"next_round","frame_id":20}})',
                      result["error"])
        self.assertNotIn('"button":"continue"', result["error"])

    async def test_failed_input_end_reports_failure_instead_of_success(self):
        async def send(payload):
            await self.process({"type": "error", "message": "动作是否生效未知"})

        with patch.object(game, "_send", side_effect=send):
            result = await game.console(self.ctx, None, {"op": "input", "input": {"button": "continue"}})
        self.assertEqual(result["result"], "动作是否生效未知 " + game.END_TAIL)
        self.assertTrue(game._job_state()["round_ended"])

    async def test_socket_close_releases_wait_and_keeps_queued_result(self):
        for queued in ([], [{"type": "result", "status": "reject", "reason": "输入无效"}]):
            pending = asyncio.get_running_loop().create_future()
            game._set_waiting(pending)
            await self.process(*queued, None)
            self.assertEqual(game._job_state()["status"], "idle")
            self.assertEqual(pending.result()["status"], "reject" if queued else "end")

    async def test_end_and_hang_keep_original_lifecycle(self):
        for status in ("end", "hang"):
            self.session.mod_state["game"] = GameState(status="running", frame=frame(), input_log=[])
            async def send(payload):
                game._resolve_waiting({"status": status, "frame": frame()})
            with patch.object(game, "_send", side_effect=send):
                result = await game.console(self.ctx, None, {"op": "input", "input": {"button": "continue"}})
            self.assertNotIn("游戏日志", result["result"])
            if status == "end":
                self.assertEqual(result["result"], game.END_RESULT)
                self.assertTrue(game._job_state()["round_ended"])
            else:
                self.assertTrue(game._job_state()["wait_registered"])

    async def test_queued_frame_combines_latest_same_run_logs_at_build_time(self):
        calls = []
        self.world.scheduler.schedule = lambda kind, payload, **kw: calls.append(payload) or True
        game._notify("新决策点")
        payload = calls[0]
        game._job_state()["frame"] = frame("后来画面")
        game.STATE["logs"].add(log(4))
        for name in ("cfg", "persona", "state", "relations", "memory", "room", "groups", "ids"):
            setattr(self.world, name, None)
        self.world.mod_prompt_sections = lambda scene: []
        self.world.mod_status_lines = lambda: []
        with patch("world.prompt.build_messages", return_value=[]) as messages:
            game.build_job(self.world, payload)
        incoming = messages.call_args.kwargs["incoming"]
        self.assertIn("实际事件4", incoming)
        self.assertIn("当前画面", incoming)
        self.assertNotIn("后来画面", incoming)
        game.STATE["logs"].add(log(5))
        self.assertNotIn("实际事件5", incoming)

    async def test_recovery_frame_still_displays_latest_logs(self):
        calls = []
        self.world.scheduler.schedule = lambda kind, payload, **kw: calls.append(payload) or True
        with patch.object(game, "RECOVERY_DELAY", 0):
            game.on_session_finished({"session": self.session})
            game.STATE["logs"].add(log(4))
            await game.STATE["recovery_task"]
        self.assertIn("实际事件4", game._frame_view(calls[0]["frame"]))

    async def test_log_does_not_wake_hang_finish_input_or_schedule(self):
        calls = []
        self.world.scheduler.schedule = lambda *a, **kw: calls.append(a) or True
        state = game._job_state()
        state.update(hang_token="token", awaiting_hang=True, wait_registered=True)
        game.STATE["waiting"] = asyncio.get_running_loop().create_future()
        future = game.STATE["waiting"]
        self.session.control.wait_for_event("token")
        before = state.copy()
        await self.process(log(4), {"type": "log", "text": []}, log(5))
        self.assertEqual(calls, [])
        self.assertEqual(state, before)
        self.assertFalse(future.done())
        self.assertEqual(self.session.control.conv, "token")
        self.assertIn("实际事件5", game._summary())
        future.cancel()

    async def test_logs_survive_new_model_session_and_frame_without_logs(self):
        old_buffer = game.STATE["logs"]
        job = types.SimpleNamespace(kind="game", payload={}, coalesce="game")
        game.create_session(self.world, job, self.world.scheduler, job_id="job-b")
        self.assertIs(game.STATE["logs"], old_buffer)
        await self.process(frame())
        self.assert_recent_logs(game._summary())

    async def test_new_run_log_before_frame_clears_old_logs(self):
        await self.process(log(4, run_id="run-b"), frame(run_id="run-b"), log(5, run_id="run-a"))
        view = game._summary()
        self.assertIn("实际事件4", view)
        self.assertNotIn("实际事件3", view)
        self.assertNotIn("实际事件5", view)

    async def test_result_frame_and_nonready_frame_can_mark_new_run(self):
        await self.process({"type": "result", "status": "ok", "frame": frame(run_id="run-b")})
        self.assertEqual(game.STATE["logs"].run_id, "run-b")
        self.assertEqual(game.STATE["logs"].records, [])
        picture = frame(run_id="run-c")
        picture["awaiting_input"] = False
        await self.process(picture)
        self.assertEqual(game.STATE["logs"].run_id, "run-c")

    async def test_close_clears_connection_log_cache(self):
        game.STATE.update(ws=None, session=None)
        await game._close()
        self.assertEqual(game.STATE["logs"].records, [])
        self.assertEqual(game.STATE["logs"].run_id, "")

    async def test_receive_stamps_message_and_nested_frame_once(self):
        message = {"type": "result", "status": "ok", "frame": {"text": "画面"}}
        class FakeSocket:
            def __aiter__(self):
                async def items():
                    yield types.SimpleNamespace(type=game.aiohttp.WSMsgType.TEXT, data=json.dumps(message))
                return items()
        game.STATE["ws"] = FakeSocket()
        game.STATE["inbox"] = asyncio.Queue()
        with patch.object(game, "received_now", return_value="2026-11-25T10:20:00Z"):
            await game._recv_loop()
        result = game.STATE["inbox"].get_nowait()
        self.assertEqual(result["_received_at"], "2026-11-25T10:20:00Z")
        self.assertEqual(result["frame"]["_received_at"], result["_received_at"])


if __name__ == "__main__":
    unittest.main()
