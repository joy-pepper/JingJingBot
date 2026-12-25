"""不打开真实麦克风、不调用付费接口：验证语音协议、播放结算和独立会话链路。"""
import asyncio
from copy import deepcopy
import gzip
import json
from pathlib import Path
import struct
import shutil
import subprocess
import tempfile
import threading
import unittest
from unittest.mock import AsyncMock, patch
import wave

from aiohttp.test_utils import TestClient, TestServer

from world.asr import VolcASR, packet, response
from world.audio_io import Segmenter, Speaker, NativeInput
from world.config import WorldConfig
from world.engine import World
from world.jobs import JOB_DIALOGUE
from world.scheduler import Scheduler
from world.voice_config import DEFAULTS
from world.webchat import WebHub


def tc(name, **args):
    return {"id": name, "type": "function", "function": {"name": name, "arguments": json.dumps(args)}}


async def until(predicate, timeout=2):
    async def poll():
        while not predicate():
            await asyncio.sleep(.005)
    await asyncio.wait_for(poll(), timeout)


class VoiceTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        cfg = WorldConfig(root / "brain", root / "room", root / "image", root / "audio", "", "", "")
        self.world = World(cfg, mod_root=root / "mod")
        self.addAsyncCleanup(self.world.close)
        self.settings = deepcopy(DEFAULTS)
        self.settings["input"]["mode"] = "auto"
        self.settings["vad"].update(start_ms=20, end_ms=40, preroll_ms=20, min_ms=20)
        self.settings["dialogue"]["idle_seconds"] = 20
        for module in ("world.speech.load", "world.voice.load", "world.voice_web.load"):
            patched = patch(module, return_value=self.settings)
            patched.start()
            self.addCleanup(patched.stop)
        self.path = cfg.audio_dir / "0123456789abcdef.mp3"
        with wave.open(str(self.path), "wb") as output:
            output.setparams((1, 2, 16000, 0, "NONE", "not compressed"))
            output.writeframes(bytes(32000))
        self.asset = {"audio": self.path.name, "duration": 1.0, "sample_rate": 16000, "channels": 1,
                      "timings": [{"word": "你", "start": 0, "end": .4, "text_end": 1},
                                  {"word": "好", "start": .4, "end": .9, "text_end": 2}]}
        self.world.tts.synth_asset = AsyncMock(return_value=self.asset)
        self.world.relations.touch("dad", "爸爸")
        self.world.relations.owner = "dad"
        self.world.emitter = AsyncMock()
        self.scheduler = Scheduler(self.world, merge_quiet=0)
        self.world.scheduler = self.scheduler
        self.scheduler._tasks.append(asyncio.create_task(self.scheduler._pump()))
        self.addAsyncCleanup(self.scheduler.stop)
        self.commands = []

    async def player(self, behavior=None, *, ready=True):
        ident = ""

        async def send(command):
            self.commands.append(command)
            if behavior:
                await behavior(ident, command)
        ident = await self.world.speech.attach(send)
        if ready:
            await self.world.speech.player_ready(ident, True)
        return ident

    async def completed_player(self):
        async def behavior(ident, command):
            if command["type"] == "play":
                self.world.speech.report(ident, command["speech_id"], "started", 0, 1)
                self.world.speech.report(ident, command["speech_id"], "completed", 1, 1)
        return await self.player(behavior)

    async def test_avatar_is_default_and_waits_for_real_completion(self):
        self.assertEqual(self.settings["playback"]["backend"], "avatar")
        await self.completed_player()
        result = await self.world.speech.speak("你好")
        self.assertEqual(result["status"], "completed")
        self.assertEqual(result["played_text"], "你好")
        self.assertEqual(result["playback_seconds"], 1)
        self.assertEqual(result["backend"], "avatar")

    async def test_game_speech_enters_dialogue_context_and_is_not_repeated(self):
        from world.stack import Session
        from world.jobs import Job
        await self.completed_player()
        game = Session(Job("game"), job_id="game-ended", scene="game")
        await self.world.speech.speak("刚才这局已结束，底注4失败。", session=game)
        self.prepare_capture(["刚才输了吗", "今晚就这样"])
        self.world.llm.turn = AsyncMock(return_value={"tool_calls": []})
        await self.world.voice.start("dad", backend="browser")
        self.speak_input()
        await until(lambda: self.world.llm.turn.await_count == 1)
        call = self.world.voice.call
        await until(lambda: call.session.phase == "suspended")
        request = self.world.llm.turn.call_args.args[0]
        self.assertIn("刚才这局已结束，底注4失败。", str(request))
        self.assertIn("来源场景：game", str(request))
        self.speak_input()
        await until(lambda: self.world.llm.turn.await_count == 2)
        await until(lambda: call.session.phase == "suspended")
        self.assertEqual(sum("刚才这局已结束，底注4失败。" in str(row.get("content", "")) for row in call.session.messages), 1)

    async def test_own_speech_is_recorded_once_without_duplicate_context_event(self):
        await self.completed_player()
        self.prepare_capture(["你好"])
        self.world.llm.turn = AsyncMock(side_effect=[{"tool_calls": [tc("speak_out", text="你好")]}, {"tool_calls": []}])
        await self.world.voice.start("dad", backend="browser")
        self.speak_input()
        await until(lambda: self.world.llm.turn.await_count == 2)
        await until(lambda: self.world.voice.call.session.phase == "suspended")
        rows = self.world.memory.speech_since()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["played_text"], "你好")
        self.assertFalse(any("【角色实际语音发言】" in str(row.get("content", "")) for row in self.world.voice.call.session.messages))
        says = [row for row in self.world.memory.recent() if row.get("kind") == "say"]
        self.assertEqual(len(says), 1)

    async def test_long_dialogue_slides_before_llm_requests_and_retains_latest_input(self):
        self.world.context_settings["max_history_messages"] = 12
        self.prepare_capture(["第%d轮新要求" % n for n in range(10)])
        self.world.llm.turn = AsyncMock(return_value={"tool_calls": []})
        await self.world.voice.start("dad", backend="browser")
        for n in range(10):
            self.speak_input()
            await until(lambda: self.world.llm.turn.await_count == n + 1)
            await until(lambda: self.world.voice.call.session.phase == "suspended")
        session = self.world.voice.call.session
        self.assertGreater(session.context_dropped_messages, 0)
        self.assertLessEqual(len(session.messages), 13)  # 回答落入后最多再增加一条，下一请求前继续检查。
        request = self.world.llm.turn.call_args.args[0]
        self.assertIn("第9轮新要求", str(request))
        self.assertIn("【上下文滑动】", str(request))
        self.assertEqual(sum("Session 上下文开始" in row.get("content", "") for row in request), 1)

    async def test_interrupted_speech_journal_contains_only_spoken_prefix(self):
        playing = asyncio.Event()
        async def behavior(ident, command):
            if command["type"] == "play":
                self.world.speech.report(ident, command["speech_id"], "started", 0, 1)
                self.world.speech.report(ident, command["speech_id"], "progress", .55, 1)
                playing.set()
            elif command["type"] == "stop":
                self.world.speech.report(ident, command["speech_id"], "stopped", .6, 1)
        await self.player(behavior)
        task = asyncio.create_task(self.world.speech.speak("你好"))
        await asyncio.wait_for(playing.wait(), 1)
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task
        row = self.world.memory.speech_since()[0]
        self.assertEqual(row["played_text"], "你")
        self.assertEqual(row["current_word"], "好")
        self.assertNotIn("unplayed_text", row)

    async def test_avatar_missing_fails_before_spending_on_synthesis(self):
        result = await self.world.speech.speak("你好")
        self.assertEqual(result["status"], "failed")
        self.assertIn("未连接", result["reason"])
        self.world.tts.synth_asset.assert_not_awaited()

    async def test_connected_avatar_must_confirm_playback_before_synthesis(self):
        ident = await self.player(ready=False)
        result = await self.world.speech.speak("你好")
        self.assertEqual(result["status"], "failed")
        self.assertIn("尚未确认", result["reason"])
        self.assertTrue(self.world.speech.status()["avatar_connected"])
        self.assertFalse(self.world.speech.status()["avatar_ready"])
        self.world.tts.synth_asset.assert_not_awaited()
        self.assertFalse(self.world.memory.speech_since())
        await self.world.speech.player_ready(ident, True)
        self.assertTrue(self.world.speech.status()["output_available"])
        await self.world.speech.player_ready(ident, False)
        self.assertFalse(self.world.speech.status()["output_available"])

    async def test_receiver_loss_cancels_synthesis_even_with_unready_observer(self):
        started, cancelled = asyncio.Event(), asyncio.Event()
        async def synth(*args, **kwargs):
            started.set()
            try:
                await asyncio.Event().wait()
            finally:
                cancelled.set()
        self.world.tts.synth_asset = synth
        ident = await self.player()
        await self.player(ready=False)
        task = asyncio.create_task(self.world.speech.speak("你好"))
        await asyncio.wait_for(started.wait(), 1)
        await self.world.speech.detach(ident)
        result = await asyncio.wait_for(task, 1)
        self.assertEqual(result["status"], "failed")
        self.assertTrue(cancelled.is_set())
        self.assertFalse(self.world.memory.speech_since())
        self.assertFalse(self.world.speech.primary)

    async def test_ready_observer_takes_over_inflight_synthesis(self):
        started, release = asyncio.Event(), asyncio.Event()
        async def synth(*args, **kwargs):
            started.set()
            await release.wait()
            return self.asset
        self.world.tts.synth_asset = synth
        ident = await self.player()
        observer = await self.completed_player()
        task = asyncio.create_task(self.world.speech.speak("你好"))
        await asyncio.wait_for(started.wait(), 1)
        await self.world.speech.detach(ident)
        self.assertEqual(self.world.speech.primary, observer)
        release.set()
        result = await asyncio.wait_for(task, 1)
        self.assertEqual(result["status"], "completed")

    async def test_output_prompt_refreshes_between_llm_rounds(self):
        requests = []
        async def turn(messages, **kwargs):
            requests.append(str(messages))
            if len(requests) == 1:
                await self.completed_player()
                return {"tool_calls": [tc("think", text="测试")]}
            return {"tool_calls": []}
        self.world.llm.turn = turn
        await self.world._run([{"role": "system", "content": "测试场景"},
                               {"role": "user", "content": "测试输入"}],
                              ctx={"scene": "tick"}, rounds=2)
        self.assertIn("【语音输出】当前无可用音频接收器", requests[0])
        self.assertNotIn("当前无可用音频接收器", requests[1])

    async def test_interrupt_reports_word_position_and_stale_reports_are_ignored(self):
        playing = asyncio.Event()
        async def behavior(ident, command):
            if command["type"] == "play":
                self.world.speech.report(ident, command["speech_id"], "started", 0, 1)
                self.world.speech.report(ident, command["speech_id"], "progress", .55, 1)
                playing.set()
            elif command["type"] == "stop":
                self.world.speech.report(ident, command["speech_id"], "stopped", .6, 1)
        ident = await self.player(behavior)
        task = asyncio.create_task(self.world.speech.speak("你好"))
        await asyncio.wait_for(playing.wait(), 1)
        self.world.speech.request_stop("新讲话")
        result = await asyncio.wait_for(task, 2)
        self.assertEqual(result["status"], "interrupted")
        self.assertEqual(result["played_text"], "你")
        self.assertEqual(result["current_word"], "好")
        self.assertEqual(result["playback_seconds"], .6)
        self.assertFalse(self.world.speech.report(ident, result["speech_id"], "completed", 1, 1))

    async def test_observer_and_unstarted_completion_cannot_settle_speech(self):
        playing = asyncio.Event()
        async def behavior(ident, command):
            if command["type"] == "play":
                playing.set()
        primary = await self.player(behavior)
        observer = await self.player()
        task = asyncio.create_task(self.world.speech.speak("你好"))
        await asyncio.wait_for(playing.wait(), 1)
        ident = self.world.speech.current.id
        self.assertFalse(self.world.speech.report(observer, ident, "started", 0, 1))
        self.assertFalse(self.world.speech.report(primary, ident, "completed", 1, 1))
        self.assertTrue(self.world.speech.report(primary, ident, "started", 0, 1))
        self.assertFalse(self.world.speech.report(primary, ident, "progress", float("nan"), 1))
        self.assertTrue(self.world.speech.report(primary, ident, "completed", 1, 1))
        self.assertEqual((await task)["status"], "completed")

    async def test_synthesis_is_cancelled_without_cancelling_call(self):
        started, stopped = asyncio.Event(), asyncio.Event()
        async def synth(*args, **kwargs):
            started.set()
            try:
                await asyncio.Event().wait()
            finally:
                stopped.set()
        self.world.tts.synth_asset = synth
        await self.player()
        task = asyncio.create_task(self.world.speech.speak("你好"))
        await asyncio.wait_for(started.wait(), 1)
        self.world.speech.request_stop()
        result = await asyncio.wait_for(task, 1)
        self.assertEqual(result["status"], "interrupted")
        self.assertTrue(stopped.is_set())
        self.assertIsNone(self.world.speech.current)

    async def test_speaker_backend_selects_device_without_avatar(self):
        self.settings["playback"].update(backend="speaker", device=7)
        async def play(path, device, report):
            self.assertEqual(device, 7)
            self.assertEqual(path, self.path)
            report("started", 0, 1)
            report("completed", 1, 1)
        self.world.speech.speaker.play = play
        with patch("sounddevice.query_devices", return_value={"max_output_channels": 2}) as query:
            result = await self.world.speech.speak("你好")
            query.assert_called_once_with(7, kind="output")
        self.assertEqual(result["status"], "completed")
        self.assertEqual(result["backend"], "speaker")

    async def test_speaker_device_unavailable_skips_synthesis(self):
        self.settings["playback"].update(backend="speaker", device=7)
        with patch("sounddevice.query_devices", side_effect=RuntimeError("设备不存在")):
            result = await self.world.speech.speak("你好")
        self.assertEqual(result["status"], "failed")
        self.assertIn("设备不存在", result["reason"])
        self.world.tts.synth_asset.assert_not_awaited()

    async def test_player_disconnect_fails_active_speech_and_promotes_observer(self):
        playing = asyncio.Event()
        async def behavior(ident, command):
            if command["type"] == "play":
                self.world.speech.report(ident, command["speech_id"], "started", 0, 1)
                playing.set()
        ident = await self.player(behavior)
        observer = await self.player()
        task = asyncio.create_task(self.world.speech.speak("你好"))
        await asyncio.wait_for(playing.wait(), 1)
        await self.world.speech.detach(ident)
        result = await asyncio.wait_for(task, 1)
        self.assertEqual(result["status"], "failed")
        self.assertEqual(self.world.speech.primary, observer)

    async def test_avatar_start_timeout_returns_failure(self):
        self.settings["playback"]["start_timeout"] = .02
        async def behavior(ident, command):
            if command["type"] == "stop":
                self.world.speech.report(ident, command["speech_id"], "stopped", 0, 1)
        await self.player(behavior)
        result = await asyncio.wait_for(self.world.speech.speak("你好"), 2)
        self.assertEqual(result["status"], "failed")
        self.assertIn("尚未开始", result["reason"])

    def prepare_capture(self, texts):
        class ASR:
            def __init__(self, cfg):
                pass
            def headers(self):
                return {}
            async def recognize(self, queue, partial):
                while await queue.get() is not None:
                    partial("识别中")
                return texts.pop(0)
        self.world.voice.asr_factory = ASR
        self.world.voice.segmenter_factory = lambda cfg: Segmenter(cfg, lambda frame, rate: True)

    def speak_input(self):
        ident = self.world.voice.call.id
        self.world.voice.feed(ident, struct.pack("<h", 5000) * 320)
        self.world.voice.feed(ident, bytes(1280))

    async def test_stop_during_authorization_prevents_opening_microphone(self):
        entered, release = asyncio.Event(), asyncio.Event()
        class ASR:
            def __init__(self, cfg):
                pass
            def headers(self):
                return {}
            async def probe(self):
                entered.set()
                await release.wait()
        self.world.voice.asr_factory = ASR
        with patch.object(self.world.voice, "native_factory") as native:
            startup = asyncio.create_task(self.world.voice.start("dad"))
            await asyncio.wait_for(entered.wait(), 1)
            await self.world.voice.stop()
            release.set()
            with self.assertRaisesRegex(ValueError, "取消"):
                await startup
            native.assert_not_called()
        self.assertIsNone(self.world.voice.call)

    async def test_concurrent_starts_leave_only_one_call(self):
        self.prepare_capture([])
        entered, release = asyncio.Event(), asyncio.Event()
        async def probe():
            entered.set()
            await release.wait()
        self.world.voice.asr_factory.probe = lambda _: probe()
        first = asyncio.create_task(self.world.voice.start("dad", backend="browser"))
        await asyncio.wait_for(entered.wait(), 1)
        second = asyncio.create_task(self.world.voice.start("dad", backend="browser"))
        await asyncio.sleep(0)
        release.set()
        with self.assertRaisesRegex(ValueError, "取消"):
            await first
        result = await second
        self.assertFalse(result["call"]["closed"])
        self.assertIsNotNone(self.world.voice.call.capture_task)

    async def test_authorization_failure_never_opens_microphone(self):
        self.prepare_capture([])
        self.world.voice.asr_factory.probe = AsyncMock(side_effect=RuntimeError("ASR HTTP 403"))
        with patch.object(self.world.voice, "native_factory") as native:
            with self.assertRaisesRegex(RuntimeError, "403"):
                await self.world.voice.start("dad")
            native.assert_not_called()
        self.assertIsNone(self.world.voice.call)

    async def test_old_capture_shutdown_does_not_stop_new_call(self):
        self.prepare_capture([])
        await self.world.voice.start("dad", backend="browser")
        old = self.world.voice.call
        await self.world.voice.stop()
        await self.world.voice.start("dad", backend="browser")
        generation = self.world.voice.command_generation
        await self.world.voice.stop("旧连接断开", expected=old)
        self.assertEqual(generation, self.world.voice.command_generation)
        self.assertFalse(self.world.voice.call.closed)

    async def test_browser_start_without_audio_times_out_and_releases_call(self):
        self.prepare_capture([])
        with patch("world.voice.CAPTURE_START_TIMEOUT", .02):
            await self.world.voice.start("dad", backend="browser")
            call = self.world.voice.call
            await until(lambda: call.closed)
            await until(lambda: self.world.voice.shutdown_task.done())
        self.assertIn("音频输入超时", call.error)
        self.assertIsNone(call.session)

    async def test_asr_stream_sends_pcm_and_consumes_partial_and_final_results(self):
        from aiohttp import web
        frames = []
        def result(text, final=False):
            body = gzip.compress(json.dumps({"result": {"text": text}}).encode())
            return bytes([0x11, 0x92 if final else 0x90, 0x11, 0]) + struct.pack(">I", len(body)) + body
        async def endpoint(request):
            ws = web.WebSocketResponse()
            await ws.prepare(request)
            async for message in ws:
                raw = message.data
                frames.append(raw)
                if raw[1] >> 4 == 1:
                    await ws.send_bytes(result("正在"))
                elif raw[1] & 2:
                    await ws.send_bytes(result("正在测试", True))
                    break
            await ws.close()
            return ws
        app = web.Application()
        app.router.add_get("/asr", endpoint)
        server = TestServer(app)
        await server.start_server()
        self.addAsyncCleanup(server.close)
        recognizer = VolcASR(dict(self.settings["asr"], url=str(server.make_url("/asr")).replace("http:", "ws:")))
        recognizer.headers = lambda: {}
        queue = asyncio.Queue()
        pcm = bytes(7000)
        queue.put_nowait(pcm)
        queue.put_nowait(None)
        partials = []
        text = await recognizer.recognize(queue, partials.append)
        self.assertEqual(text, "正在测试")
        self.assertEqual(partials, ["正在", "正在测试"])
        self.assertEqual(json.loads(gzip.decompress(frames[0][8:]))["audio"]["rate"], 16000)
        self.assertEqual(b"".join(gzip.decompress(frame[8:]) for frame in frames[1:]), pcm)
        self.assertEqual(frames[-1][1] & 15, 2)

    async def test_dialogue_preempts_background_and_keeps_same_session_for_next_turn(self):
        self.prepare_capture(["先处理左边", "再保留药水"])
        await self.completed_player()
        self.world.llm.turn = AsyncMock(side_effect=[
            {"tool_calls": [tc("speak_out", text="你好")]}, {"tool_calls": []},
            {"tool_calls": [tc("speak_out", text="你好")]}, {"tool_calls": []}])
        started, resumed = asyncio.Event(), asyncio.Event()
        original_factory = self.world.create_session
        received = []
        async def background(session):
            started.set()
            await session.interrupt_event.wait()
            await session.checkpoint()
            received.extend(session.drain_inbox())
            resumed.set()
        def factory(job, scheduler, **ids):
            session = original_factory(job, scheduler, **ids)
            if job.kind == "background":
                session.runner = background
            return session
        self.world.create_session = factory
        self.scheduler.schedule("background", {}, priority=2)
        await asyncio.wait_for(started.wait(), 1)
        await self.world.voice.start("dad", backend="browser")
        self.speak_input()
        await asyncio.wait_for(resumed.wait(), 3)
        session = self.world.voice.call.session
        await until(lambda: session.phase == "suspended")
        self.assertEqual(session.job.kind, JOB_DIALOGUE)
        self.assertIn("先处理左边", str(received))
        self.assertIn("语音本轮实际播放结果", str(received))
        self.speak_input()
        await until(lambda: self.world.llm.turn.await_count == 4)
        await until(lambda: session.phase == "suspended")
        self.assertIs(session, self.world.voice.call.session)
        context = str(session.messages)
        self.assertIn("先处理左边", context)
        self.assertIn("再保留药水", context)
        self.world.emitter.assert_not_awaited()
        self.assertEqual(sum("Session 上下文开始" in m.get("content", "") for m in session.messages), 1)
        await self.world.voice.stop()
        self.assertTrue(session.done.is_set())
        self.assertNotIn("dialogue:" + self.world.voice.call.id, self.world.sessions.waiting)

    async def test_manual_interrupt_of_idle_call_does_not_spin_or_call_llm(self):
        self.prepare_capture(["测试"])
        self.world.llm.turn = AsyncMock(return_value={"tool_calls": []})
        await self.world.voice.start("dad", backend="browser")
        self.speak_input()
        await until(lambda: self.world.voice.call.session is not None and self.world.voice.call.session.phase == "suspended")
        before = self.scheduler.stats["suspended"]
        self.world.voice.interrupt()
        await asyncio.sleep(.05)
        self.assertLessEqual(self.scheduler.stats["suspended"], before + 1)
        self.assertEqual(self.world.llm.turn.await_count, 1)

    async def test_failed_reply_falls_back_and_same_call_listens_for_next_turn(self):
        from world.model_types import LLMError
        self.prepare_capture(["先帮我想想", "再问一个问题"])
        await self.completed_player()
        self.world.llm.turn = AsyncMock(side_effect=[
            LLMError('context_length_exceeded'), {"tool_calls":[tc('speak_out',text='你好')]},
            LLMError('服务不可用'), {"tool_calls":[tc('speak_out',text='你好')]}])
        await self.world.voice.start('dad',backend='browser')
        self.speak_input()
        call = self.world.voice.call
        await until(lambda: call.session is not None and call.session.phase == 'suspended')
        session = call.session
        self.assertFalse(call.closed)
        self.assertEqual(call.phase,'listening')
        first = session.fallback_state
        self.assertEqual(first.status,'delivered')
        self.speak_input()
        await until(lambda: self.world.llm.turn.await_count == 4 and session.phase == 'suspended')
        self.assertIs(call.session,session)
        self.assertIsNot(session.fallback_state,first)
        self.assertEqual(session.fallback_state.status,'delivered')
        self.assertFalse(call.closed)
        results = [row for row in call.history if row['kind']=='turn_end']
        self.assertEqual(len(results),2)
        self.assertTrue(all(row['failed'] for row in results))
        await self.world.voice.stop()

    async def test_input_failure_closes_root_without_cancel_join_cycle(self):
        self.prepare_capture(["测试"])
        self.world.llm.turn = AsyncMock(return_value={"tool_calls": []})
        await self.world.voice.start("dad", backend="browser")
        self.speak_input()
        await until(lambda: self.world.voice.call.session is not None and self.world.voice.call.session.phase == "suspended")
        call = self.world.voice.call
        call.packets.put_nowait(None)
        await until(lambda: call.closed)
        await asyncio.wait_for(call.session.done.wait(), 1)
        self.assertIn("丢帧", call.error)

    async def test_new_speech_interrupts_system_wait_without_ending_call(self):
        self.prepare_capture(["先等一下", "不用等了"])
        self.world.llm.turn = AsyncMock(side_effect=[
            {"tool_calls": [tc("system_wait", seconds=60), tc("think", text="旧计划")]},
            {"tool_calls": []}])
        await self.world.voice.start("dad", backend="browser")
        self.speak_input()
        await until(lambda: self.world.voice.call.session is not None and self.world.voice.call.session.phase == "suspended")
        session = self.world.voice.call.session
        self.speak_input()
        await until(lambda: self.world.llm.turn.await_count == 2)
        await until(lambda: session.phase == "suspended")
        self.assertFalse(session.done.is_set())
        skipped = [m for m in session.messages if m.get("role") == "tool" and m.get("tool_call_id") == "think"]
        self.assertIn("未执行", skipped[0]["content"])

    async def test_web_player_and_control_require_auth_and_origin(self):
        hub = WebHub(self.world.cfg, self.world, self.scheduler.submit)
        client = TestClient(TestServer(hub.app))
        await client.start_server()
        self.addAsyncCleanup(client.close)
        response_ = await client.get("/api/voice/status")
        self.assertEqual(response_.status, 403)
        response_ = await client.get("/voice?token=" + hub.token)
        self.assertEqual(response_.status, 200)
        response_ = await client.post("/api/voice/action?token=" + hub.token,
                                      headers={"Origin": "https://foreign.invalid"}, json={"op": "interrupt"})
        self.assertEqual(response_.status, 403)
        ws = await client.ws_connect("/api/speech/player?token=" + hub.token)
        hello = await ws.receive_json()
        self.assertFalse(hello["active"])
        await ws.send_json({"type": "ready", "ready": True})
        self.assertTrue((await ws.receive_json())["active"])
        task = asyncio.create_task(self.world.speech.speak("你好"))
        command = await ws.receive_json()
        self.assertEqual(command["type"], "play")
        for kind, position in (("started", 0), ("completed", 1)):
            await ws.send_json({"type": kind, "speech_id": command["speech_id"], "position": position, "duration": 1})
        self.assertEqual((await task)["status"], "completed")
        await ws.close()

    async def test_asr_protocol_and_tts_alignment_downgrade(self):
        payload = gzip.compress(json.dumps({"result": {"text": "你好"}}).encode())
        frame = bytes([0x11, 0x93, 0x11, 0]) + struct.pack(">iI", -1, len(payload)) + payload
        data, final = response(frame)
        self.assertEqual(data["result"]["text"], "你好")
        self.assertTrue(final)
        audio = packet(2, b"pcm", final=True)
        self.assertEqual(audio[1] & 15, 2)
        self.assertEqual(gzip.decompress(audio[8:]), b"pcm")
        with self.assertRaises(ValueError):
            response(frame[:-1])
        self.world.tts.synth = AsyncMock(return_value=self.path.name)
        self.world.tts._assets[self.path.name] = [{"word": "十二", "start": 0, "end": 1}]
        # 取回真实实现，前面测试使用的合成 mock 不能掩盖归一化映射失败。
        from world.tts import TTS
        asset = await TTS.synth_asset(self.world.tts, "12")
        self.assertEqual(asset["timings"], [])
        self.assertEqual(asset["duration"], 1)

    def test_asr_credentials_override_tts_as_a_complete_group(self):
        values = {"voice.asr.appid": "asr-app", "voice.asr.token": "asr-token",
                  "tts.api_key": "tts-only-key"}
        with patch("world.asr.load_secrets", return_value=type("Secrets", (), {"get": lambda _, key: values.get(key)})()):
            recognizer = VolcASR(self.settings["asr"])
            headers = recognizer.headers()
            self.assertEqual(headers["X-Api-App-Key"], "asr-app")
            self.assertEqual(headers["X-Api-Access-Key"], "asr-token")
            self.assertNotIn("X-Api-Key", headers)
            values.pop("voice.asr.token")
            with self.assertRaisesRegex(ValueError, "凭据"):
                recognizer.headers()
            values.pop("voice.asr.appid")
            self.assertEqual(recognizer.headers()["X-Api-Key"], "tts-only-key")

    @unittest.skipUnless(shutil.which("node"), "需要 Node 验证实际 AudioWorklet 源码")
    def test_worklet_resampling_length_and_waveform(self):
        result = subprocess.run(["node", str(Path(__file__).with_name("voice_worklet_check.js"))],
                                capture_output=True, text=True, timeout=10)
        self.assertEqual(result.returncode, 0, result.stderr)

    async def test_real_native_adapter_writes_pcm_and_closes_device(self):
        streams, reports = [], []
        class Stream:
            latency = 0
            time = 0
            def __init__(self, **kwargs):
                self.bytes = 0
                self.closed = False
                streams.append(self)
            def start(self):
                pass
            def write(self, data):
                self.bytes += len(data)
                self.time = self.bytes / 32000
            def stop(self):
                pass
            def abort(self):
                pass
            def close(self):
                self.closed = True
        with patch("sounddevice.RawOutputStream", Stream):
            await Speaker().play(self.path, 3, lambda *args: reports.append(args))
        self.assertEqual(streams[0].bytes, 32000)
        self.assertTrue(streams[0].closed)
        self.assertEqual(reports[-1], ("completed", 1, 1))

    async def test_native_capture_moves_frames_to_event_loop_and_closes(self):
        queue = asyncio.Queue(maxsize=2)
        streams = []
        class Stream:
            def __init__(self, **kwargs):
                self.callback = kwargs["callback"]
                self.closed = False
                streams.append(self)
            def start(self):
                self.callback(bytes(640), 320, None, None)
            def abort(self):
                pass
            def close(self):
                self.closed = True
        with patch("sounddevice.RawInputStream", Stream):
            native = NativeInput()
            await asyncio.to_thread(native.start, asyncio.get_running_loop(), queue)
            self.assertEqual(await asyncio.wait_for(queue.get(), 1), bytes(640))
            await asyncio.to_thread(native.close)
        self.assertTrue(streams[0].closed)

    async def test_speaker_interrupt_aborts_write_before_closing_device(self):
        entered, aborted, writing = threading.Event(), threading.Event(), threading.Event()
        closed = []
        class Stream:
            latency = 0
            time = 0
            def __init__(self, **kwargs):
                pass
            def start(self):
                pass
            def write(self, data):
                writing.set()
                entered.set()
                aborted.wait(2)
                writing.clear()
            def abort(self):
                aborted.set()
            def close(self):
                closed.append(not writing.is_set())
        with patch("sounddevice.RawOutputStream", Stream):
            task = asyncio.create_task(Speaker().play(self.path, None, lambda *args: None))
            await until(entered.is_set)
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task
        self.assertTrue(aborted.is_set())
        self.assertEqual(closed, [True])

    async def test_new_speech_stops_reply_and_skips_old_remaining_tools(self):
        self.prepare_capture(["第一句话", "第二句话"])
        playing = asyncio.Event()
        count = 0
        async def behavior(ident, command):
            nonlocal count
            if command["type"] == "play":
                count += 1
                self.world.speech.report(ident, command["speech_id"], "started", 0, 1)
                if count == 1:
                    self.world.speech.report(ident, command["speech_id"], "progress", .5, 1)
                    playing.set()
                else:
                    self.world.speech.report(ident, command["speech_id"], "completed", 1, 1)
            elif command["type"] == "stop":
                self.world.speech.report(ident, command["speech_id"], "stopped", .6, 1)
        await self.player(behavior)
        self.world.llm.turn = AsyncMock(side_effect=[
            {"tool_calls": [tc("speak_out", text="你好"), tc("think", text="不该执行的旧计划")]},
            {"tool_calls": [tc("speak_out", text="你好")]}, {"tool_calls": []}])
        await self.world.voice.start("dad", backend="browser")
        self.speak_input()
        await asyncio.wait_for(playing.wait(), 2)
        session = self.world.voice.call.session
        self.speak_input()
        await until(lambda: self.world.llm.turn.await_count == 3)
        await until(lambda: session.phase == "suspended")
        self.assertIs(session, self.world.voice.call.session)
        skipped = [m for m in session.messages if m.get("tool_call_id") == "think"]
        self.assertIn("未执行", skipped[0]["content"])
        played = [row for row in self.world.memory.recent() if row["kind"] == "say"]
        self.assertEqual([row["text"] for row in played], ["你", "你好"])

    def prepare_ptt(self, texts=None):
        self.prepare_capture(["测试讲话"] if texts is None else texts)
        self.settings["input"].update(mode="push_to_talk", hotkey="F8", hotkey_scope="page")
        self.world.llm.turn = AsyncMock(return_value={"tool_calls": []})

    async def test_ptt_drops_unheld_audio_and_only_submits_on_release(self):
        self.prepare_ptt()
        await self.world.voice.start("dad", backend="browser")
        call = self.world.voice.call
        call.input_client = "test-client"
        pcm = struct.pack("<h", 5000) * 320
        self.assertFalse(self.world.voice.feed(call.id, pcm))
        self.assertTrue(call.packets.empty())
        self.assertIsNone(call.session)
        self.assertTrue(self.world.voice.ptt(call.id, "begin", "one"))
        self.world.voice.feed(call.id, pcm)
        self.world.voice.feed(call.id, bytes(6400))  # 长于自动断句阈值，仍应等松键。
        await until(lambda: call.session is not None)
        await asyncio.sleep(.03)
        self.world.llm.turn.assert_not_awaited()
        self.assertTrue(call.listening)
        self.assertTrue(self.world.voice.ptt(call.id, "end", "one"))
        await until(lambda: self.world.llm.turn.await_count == 1)
        self.assertIn("转写，可能有误", str(call.session.messages))
        self.assertIn("测试讲话", str(call.session.messages))

    async def test_ptt_cancel_and_empty_press_never_call_model(self):
        self.prepare_ptt()
        await self.world.voice.start("dad", backend="browser")
        call = self.world.voice.call
        call.input_client = "test-client"
        # begin 后立即 cancel，覆盖 ASR 协程首次运行前就被取消的情况。
        self.world.voice.ptt(call.id, "begin", "cancelled")
        self.world.voice.ptt(call.id, "cancel", "cancelled")
        await until(lambda: call.session is not None and not call.recognizers and not call.listening)
        self.world.voice.ptt(call.id, "begin", "silent")
        self.world.voice.feed(call.id, bytes(640))
        self.world.voice.ptt(call.id, "end", "silent")
        await until(lambda: not call.recognizers and not call.listening and call.packets.empty())
        self.world.llm.turn.assert_not_awaited()
        self.assertEqual(call.results, [])

    async def test_ptt_late_native_frames_and_old_releases_do_not_cross_segments(self):
        self.prepare_ptt()
        await self.world.voice.start("dad", backend="browser")
        call = self.world.voice.call
        self.world.voice.ptt(call.id, "begin", "old")
        old = self.world.voice._native_packet(call, struct.pack("<h", 9000) * 320)
        self.world.voice.ptt(call.id, "cancel", "old")
        self.world.voice.ptt(call.id, "begin", "new")
        self.assertFalse(self.world.voice.ptt(call.id, "end", "old"))
        call.packets.put_nowait(old)
        self.world.voice.feed(call.id, bytes(640))
        self.world.voice.ptt(call.id, "end", "new")
        await until(lambda: call.packets.empty() and not call.listening and not call.recognizers)
        self.world.llm.turn.assert_not_awaited()  # 新段只有静音，旧段人声不能使其有效。

    async def test_ptt_idle_is_not_reported_as_audio_disconnect(self):
        self.prepare_ptt()
        await self.world.voice.start("dad", backend="browser")
        call = self.world.voice.call
        call.input_client = "connected"
        with patch("world.voice.CAPTURE_START_TIMEOUT", .01), patch("world.voice.CAPTURE_FRAME_TIMEOUT", .01):
            # 已在等待的 get 使用原超时，投递取消段后进入短超时路径。
            self.world.voice.ptt(call.id, "begin", "wake")
            self.world.voice.ptt(call.id, "cancel", "wake")
            await asyncio.sleep(.08)
        self.assertFalse(call.closed)
        self.assertEqual(call.error, "")

    async def test_ptt_maximum_cancels_and_closes_capture_gate(self):
        self.prepare_ptt()
        self.settings["vad"]["max_seconds"] = .04
        await self.world.voice.start("dad", backend="browser")
        call = self.world.voice.call
        self.world.voice.ptt(call.id, "begin", "long")
        self.world.voice.feed(call.id, struct.pack("<h", 5000) * 960)
        await until(lambda: "上限" in call.error)
        await until(lambda: not call.recognizers)
        self.assertIsNone(call.capture_ticket)
        self.assertFalse(call.closed)
        self.world.llm.turn.assert_not_awaited()

    async def test_browser_ptt_websocket_keeps_audio_and_end_in_order(self):
        self.prepare_ptt()
        hub = WebHub(self.world.cfg, self.world, self.scheduler.submit)
        client = TestClient(TestServer(hub.app))
        await client.start_server()
        self.addAsyncCleanup(client.close)
        await self.world.voice.start("dad", backend="browser")
        call = self.world.voice.call
        ws = await client.ws_connect("/api/voice/microphone?token=" + hub.token + "&call=" + call.id)
        await ws.send_json({"type": "ptt", "action": "begin", "utterance_id": "browser"})
        self.assertTrue((await ws.receive_json())["accepted"])
        await ws.send_bytes(struct.pack("<h", 5000) * 320)
        await ws.send_bytes(bytes(100))  # worklet 松键时的非整帧尾部也允许通过。
        await ws.send_json({"type": "ptt", "action": "end", "utterance_id": "browser"})
        self.assertTrue((await ws.receive_json())["accepted"])
        await until(lambda: self.world.llm.turn.await_count == 1)
        await ws.close()
        self.assertTrue(call.closed)

    async def test_native_page_disconnect_cancels_segment_but_keeps_call(self):
        self.prepare_ptt()
        class Input:
            def __init__(self, device):
                pass
            def start(self, *args):
                pass
            def close(self):
                pass
        self.world.voice.native_factory = Input
        hub = WebHub(self.world.cfg, self.world, self.scheduler.submit)
        client = TestClient(TestServer(hub.app))
        await client.start_server()
        self.addAsyncCleanup(client.close)
        await self.world.voice.start("dad", backend="native")
        call = self.world.voice.call
        ws = await client.ws_connect("/api/voice/microphone?token=" + hub.token + "&call=" + call.id)
        await ws.send_json({"type": "ptt", "action": "begin", "utterance_id": "native"})
        self.assertTrue((await ws.receive_json())["accepted"])
        self.world.voice.feed(call.id, struct.pack("<h", 5000) * 320)
        await ws.close()
        await until(lambda: call.capture_ticket is None and not call.listening and not call.recognizers)
        self.assertFalse(call.closed)
        self.world.llm.turn.assert_not_awaited()

    async def test_global_hotkey_uses_same_capture_path_and_is_closed_with_call(self):
        self.prepare_ptt()
        self.settings["input"]["hotkey_scope"] = "global"
        hooks = []
        class Hook:
            def __init__(self, binding, callback):
                self.callback = callback
                self.closed = False
                hooks.append(self)
            def start(self):
                pass
            async def close(self):
                self.closed = True
        class Input:
            def __init__(self, device):
                pass
            def start(self, *args):
                pass
            def close(self):
                pass
        self.world.voice.native_factory = Input
        with patch("world.voice.GlobalHotkey", Hook):
            await self.world.voice.start("dad", backend="native")
        call = self.world.voice.call
        hooks[0].callback("begin")
        self.world.voice.feed(call.id, struct.pack("<h", 5000) * 320)
        hooks[0].callback("end")
        await until(lambda: self.world.llm.turn.await_count == 1)
        await self.world.voice.stop()
        self.assertTrue(hooks[0].closed)
        self.assertIsNone(call.capture_ticket)
