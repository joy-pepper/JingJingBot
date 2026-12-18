"""独立语音通话；ASR 转写只进入对话 Session，不提交文字聊天消息。"""
import asyncio
from collections import deque
from dataclasses import dataclass, field
from datetime import datetime
import json
import time
import uuid

from .asr import ASRFactory
from .audio_io import NativeInput, Segmenter
from .jobs import JOB_DIALOGUE
from .prompt import build_messages
from .prompt_store import get_store
from .session_context import dated, timestamp
from .voice_config import load
from .voice_hotkey import GlobalHotkey

CAPTURE_START_TIMEOUT = 45
CAPTURE_FRAME_TIMEOUT = 5


@dataclass
class VoiceCall:
    user_id: str
    nickname: str
    input_backend: str
    settings: dict
    id: str = field(default_factory=lambda: uuid.uuid4().hex)
    session: object = None
    target: str = ""
    closed: bool = False
    muted: bool = False
    listening: bool = False
    phase: str = "listening"
    error: str = ""
    partial: str = ""
    sequence: int = 0
    packets: asyncio.Queue = field(default_factory=lambda: asyncio.Queue(maxsize=200))
    changed: asyncio.Event = field(default_factory=asyncio.Event)
    results: list = field(default_factory=list)
    recognizers: dict = field(default_factory=dict)
    current_queue: object = None
    capture_task: object = None
    microphone: object = None
    input_client: str = ""
    reset_input: bool = False
    capture_ticket: object = None
    ptt_generation: int = 0
    ptt_owner: str = ""
    hotkey: object = None
    history: deque = field(default_factory=lambda: deque(maxlen=80))
    speech_cursor: int = 0


class VoiceService:
    def __init__(self, world):
        self.world = world
        self.call = None
        self.asr_provider = ASRFactory()
        self.asr_factory = self.asr_provider
        self.segmenter_factory = Segmenter
        self.native_factory = NativeInput
        self.shutdown_task = None
        self.stop_lock = asyncio.Lock()
        self.start_lock = asyncio.Lock()
        self.command_generation = 0

    def _record(self, call, kind, **data):
        event = dict(at=timestamp(), kind=kind, **data)
        call.history.append(event)
        path = self.world.cfg.brain_dir / "voice" / (call.id + ".jsonl")
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a", encoding="utf-8") as output:
            output.write(json.dumps(event, ensure_ascii=False) + "\n")

    async def start(self, user_id="", backend=None, device=None):
        self.command_generation += 1
        generation = self.command_generation
        async with self.start_lock:
            return await self._start(user_id, backend, device, generation)

    async def _start(self, user_id, backend, device, generation):
        if generation != self.command_generation:
            raise ValueError("本次语音启动已经取消")
        if self.call is not None and not self.call.closed:
            raise ValueError("已有语音通话，请先停止后再更换身份或输入设备")
        if self.call is not None:
            async with self.stop_lock:
                await self._stop("清理上次通话")
        cfg = load()
        if not cfg["enabled"]:
            raise ValueError("voice.json 已禁用语音功能")
        user_id = user_id or cfg["user_id"] or self.world.relations.owner
        person = self.world.relations.get(user_id)
        if not person or not user_id:
            raise ValueError("请选择 people 中已经存在的用户身份")
        backend = backend or cfg["input"]["backend"]
        if backend not in ("native", "browser"):
            raise ValueError("输入后端必须为 native/browser")
        if self.world.scheduler is None:
            raise ValueError("调度器尚未启动")
        recognizer = self.asr_factory(cfg["asr"])
        probe = getattr(recognizer, "prepare", None) or getattr(recognizer, "probe", None)
        if probe is not None:
            await probe()
        if generation != self.command_generation:
            raise ValueError("本次语音启动已经取消")
        call = VoiceCall(user_id, person.get("nickname") or user_id, backend, cfg)
        self.call = call
        segmenter = self.segmenter_factory(cfg["vad"])
        try:
            if cfg["input"]["mode"] == "push_to_talk" and cfg["input"]["hotkey_scope"] == "global":
                if backend != "native":
                    raise ValueError("全局快捷键需要使用运行内核电脑的麦克风")
                token = ""
                def hotkey(action):
                    nonlocal token
                    if action == "begin":
                        token = uuid.uuid4().hex
                    if token:
                        self.ptt(call.id, action, token, "global")
                call.hotkey = GlobalHotkey(cfg["input"]["hotkey"], hotkey)
            if backend == "native":
                call.microphone = self.native_factory(device if device is not None else cfg["input"]["device"])
                await asyncio.to_thread(call.microphone.start, asyncio.get_running_loop(), call.packets,
                                        lambda block: self._native_packet(call, block))
            if generation != self.command_generation or call.closed:
                raise ValueError("本次语音启动已经取消")
            call.capture_task = asyncio.create_task(self._consume(call, segmenter), name="voice-capture")
            if call.hotkey is not None:
                call.hotkey.start()
            self._record(call, "started", user_id=user_id, input=backend)
        except BaseException:
            call.closed = True
            await self._close_resources(call)
            raise
        return self.status()

    def feed(self, ident, data):
        call = self.call
        if call is None or call.closed or call.id != ident or call.muted:
            return False
        if not isinstance(data, bytes) or len(data) % 2 or len(data) > 6400:
            return False
        packet = self._native_packet(call, data)
        if packet is None:
            return False
        return self._enqueue(call, packet)

    def _native_packet(self, call, data):
        if call.closed or call.muted:
            return None
        if call.settings["input"]["mode"] == "auto":
            return data
        # 不按键时在进入缓冲/VAD/ASR 前丢弃；快照票据隔离上一段迟到采样。
        ticket = call.capture_ticket
        return ("ptt_audio", ticket[0], data) if ticket is not None else None

    def _enqueue(self, call, packet):
        if call.packets.full():
            call.error = "麦克风音频缓冲溢出，请停止后重试"
            call.packets.get_nowait()
            call.packets.put_nowait(None)
            return False
        call.packets.put_nowait(packet)
        return True

    def ptt(self, ident, action, utterance_id, owner="page"):
        call = self.call
        if call is None or call.closed or call.id != ident or call.settings["input"]["mode"] != "push_to_talk":
            return False
        if action not in ("begin", "end", "cancel") or not isinstance(utterance_id, str) or not 1 <= len(utterance_id) <= 80:
            raise ValueError("无效按住说话指令")
        if action == "begin":
            if call.muted:
                return False
            if call.capture_ticket is not None:
                return call.capture_ticket[1] == utterance_id and call.ptt_owner == owner
            call.ptt_generation += 1
            generation = call.ptt_generation
            if not self._enqueue(call, ("ptt_begin", generation, None)):
                return False
            call.ptt_owner = owner
            call.capture_ticket = (generation, utterance_id)
            return True
        ticket = call.capture_ticket
        if ticket is None or ticket[1] != utterance_id or call.ptt_owner != owner:
            return False
        call.capture_ticket = None
        call.ptt_owner = ""
        return self._enqueue(call, ("ptt_end", ticket[0], action == "end"))

    def _finish_input(self, call, commit=True):
        if call.current_queue is not None:
            if commit:
                call.current_queue.put_nowait(None)
            else:
                task = call.recognizers.get(call.sequence)
                if task is not None:
                    task.cancel()
                call.results[:] = [row for row in call.results if row["sequence"] != call.sequence]
                call.partial = ""
        call.current_queue = None
        call.listening = False
        call.phase = "recognizing" if commit and call.recognizers else "listening"
        self._record(call, "speech_end" if commit else "speech_cancel", sequence=call.sequence)
        call.changed.set()

    def _wake(self, call):
        scheduler = self.world.scheduler
        if call.session is None:
            scheduler.schedule(JOB_DIALOGUE, call, priority=-1, coalesce="dialogue:" + call.id)
        elif call.session.phase != "finished":
            scheduler.resume_session("dialogue:" + call.id, "检测到新的语音输入", call.session.job_id)

    def _begin(self, call, preroll):
        call.sequence += 1
        seq = call.sequence
        call.listening = True
        call.phase = "receiving"
        call.partial = ""
        call.error = ""
        current = call.session.root() if call.session is not None else None
        focus = self.world.scheduler.focused_session(exclude=current)
        if focus is not None:
            call.target = focus.job_id
        self.world.speech.request_stop("用户开始讲话")
        if call.session is not None:
            call.session.interrupt_turn("用户开始新一句讲话")
        audio = asyncio.Queue(maxsize=1800)
        call.current_queue = audio
        audio.put_nowait(preroll)
        started_at = timestamp()

        def partial(text):
            if not call.closed and seq == call.sequence:
                call.partial = text

        async def recognize():
            try:
                text = await self.asr_factory(call.settings["asr"]).recognize(audio, partial)
                if not call.closed:
                    call.results.append({"sequence": seq, "text": text, "started_at": started_at,
                                         "recognized_at": timestamp()})
                    self._record(call, "recognized", text=text, sequence=seq, started_at=started_at,
                                 provider=call.settings["asr"]["provider"])
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                call.error = str(exc)[:200]
                self._record(call, "asr_error", message=call.error)
            finally:
                call.recognizers.pop(seq, None)
                call.changed.set()

        task = asyncio.create_task(recognize(), name="voice-asr")
        call.recognizers[seq] = task
        def settled(_):
            # 在协程首次运行前取消时，协程自身的 finally 不会执行。
            call.recognizers.pop(seq, None)
            call.changed.set()
        task.add_done_callback(settled)
        self._record(call, "speech_start", sequence=seq)
        call.changed.set()
        self._wake(call)

    async def _consume(self, call, segmenter):
        received = False
        began = time.monotonic()
        active_generation = None
        ptt_started = 0
        audio_bytes = 0
        try:
            while not call.closed:
                try:
                    # 浏览器授权有启动宽限；设备失去采样后不能永久留下占用中的通话。
                    timeout = CAPTURE_START_TIMEOUT if call.input_backend == "browser" and not received else CAPTURE_FRAME_TIMEOUT
                    block = await asyncio.wait_for(call.packets.get(), timeout)
                    received = True
                except asyncio.TimeoutError:
                    if call.muted:
                        continue
                    if call.settings["input"]["mode"] == "push_to_talk" and call.capture_ticket is None:
                        if call.input_backend == "native" or call.input_client or time.monotonic() - began < CAPTURE_START_TIMEOUT:
                            continue
                    raise RuntimeError("麦克风音频输入超时，请检查浏览器授权或设备连接") from None
                if block is None:
                    raise RuntimeError("音频流丢帧，当前通话已停止以免提交残缺识别")
                if isinstance(block, tuple):
                    kind, generation, value = block
                    if kind == "ptt_begin":
                        if call.muted:
                            continue
                        active_generation = generation
                        segmenter = self.segmenter_factory(call.settings["vad"])
                        audio_bytes = 0
                        ptt_started = time.monotonic()
                        self._begin(call, b"")
                    elif generation == active_generation and kind == "ptt_end":
                        self._finish_input(call, bool(value) and segmenter.voiced_ms >= call.settings["vad"]["min_ms"])
                        active_generation = None
                    elif generation == active_generation and kind == "ptt_audio" and not call.muted:
                        segmenter.feed(value)  # 只统计有效人声，按住期间不按静音断句。
                        audio_bytes += len(value)
                        maximum = call.settings["vad"]["max_seconds"]
                        if audio_bytes / 32000 > maximum or time.monotonic() - ptt_started > maximum:
                            if call.capture_ticket and call.capture_ticket[0] == generation:
                                call.capture_ticket = None
                                call.ptt_owner = ""
                            call.error = "按住说话达到单段时长上限，本段已取消，请松键后重试"
                            self._finish_input(call, False)
                            active_generation = None
                        elif call.current_queue is not None:
                            call.current_queue.put_nowait(value)
                    continue
                if call.reset_input:
                    segmenter = self.segmenter_factory(call.settings["vad"])
                    call.reset_input = False
                if call.muted:
                    continue
                if self.world.speech.is_echo(block):
                    block = bytes(len(block))
                for kind, data in segmenter.feed(block):
                    if kind == "start":
                        self._begin(call, data)
                    elif kind == "audio" and call.current_queue is not None:
                        call.current_queue.put_nowait(data)
                    elif kind == "end" and call.current_queue is not None:
                        self._finish_input(call, data)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            call.error = str(exc)[:200]
            self._record(call, "capture_error", message=call.error)
            # 不能在收音协程中等待 Root.cancel：Root 的 finally 又要回收收音协程。
            self.shutdown_task = asyncio.create_task(self.stop("音频输入异常", expected=call))

    async def _inputs(self, call):
        # 用户正在说话/ASR 尚未结算时属于一个有期限的输入步骤；空闲监听才主动挂起。
        deadline = time.monotonic() + call.settings["vad"]["max_seconds"] + call.settings["asr"]["timeout"] + 5
        while call.listening or call.recognizers:
            if call.closed:
                return []
            call.changed.clear()
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise RuntimeError("语音输入或识别步骤超时")
            await asyncio.wait_for(call.changed.wait(), remaining)
        rows = sorted(call.results, key=lambda row: row["sequence"])
        call.results.clear()
        return [row for row in rows if row["text"].strip()]

    def _handoff(self, call, text, at=None, target=None):
        target = call.target if target is None else target
        if not target or call.session is None:
            return False
        return self.world.scheduler.send_to_session(target, text,
                                                   source=call.session.job_id, at=at)

    def _sync_speech(self, call, session):
        """按统一播放序号补读所有场景发言，既不依赖聊天渠道，也不唤醒一次额外回复。"""
        limit = self.world.execution_settings("dialogue")["speech_history_limit"]
        rows = self.world.memory.speech_since(call.speech_cursor, limit)
        for row in rows:
            previous = call.speech_cursor
            call.speech_cursor = row["seq"]
            if row["seq"] > previous + 1:
                session.receive("较早语音发言已滑出本次补读窗口；完整播放记录仍保留。", source="语音播放记录", at=row["settled_at"])
            # 自己的 speak_out 工具回执已经带实际播放结果，不再额外复制同一段正文。
            if row["session_id"] == session.job_id and any(
                    message.get("role") == "tool" and row["speech_id"] in str(message.get("content", ""))
                    for message in session.messages):
                continue
            text = "【角色实际语音发言】\n发言ID：%s；来源场景：%s；来源Session：%s\n合成请求时间：%s；播放结算时间：%s；状态：%s\n实际播出：%s" % (
                row["speech_id"], row["scene"], row["session_id"] or "共享语音服务", row["created_at"],
                row["settled_at"], row["status"], row["played_text"] or "无法按字词确认")
            if row.get("current_word"):
                text += "\n中断处正在播放、可能未说完整的词：" + row["current_word"]
            session.receive(text, source=row["session_id"] or "语音播放记录", at=row["settled_at"])

    async def run_session(self, session, call):
        call.session = session
        session.interaction = call
        session.conv = "voice:" + call.id
        session.scene = "dialogue"
        source = lambda target: self._sync_speech(call, target)
        session.input_sources.append(source)
        try:
            while not call.closed:
                if call.listening or call.recognizers or call.results:
                    rows = await self._inputs(call)
                    if call.closed:
                        break
                    session.clear_turn_interrupt()
                    call.partial = ""
                    if not rows:
                        continue
                    if not call.target and session.interrupted_session_id:
                        call.target = session.interrupted_session_id
                    turn_target = call.target
                    incoming = "【语音识别转写，可能有误；识别后端：%s】\n" % call.settings["asr"]["provider"] + "\n".join("[%s 开始讲话；%s 识别完成] %s：%s" % (
                        row["started_at"], row["recognized_at"], call.nickname, row["text"]) for row in rows)
                    self._handoff(call, "语音输入（自动转写，可能有误；关键歧义请先确认）；身份 %s [%s]：\n%s" %
                                  (call.nickname, call.user_id, incoming), rows[0]["started_at"])
                    call.phase = "responding"
                    messages = build_messages(
                        self.world.cfg, self.world.persona, self.world.state, self.world.relations,
                        self.world.memory, self.world.room, datetime.now().astimezone(),
                        scene="dialogue", contact_id=call.user_id, nickname=call.nickname,
                        incoming=incoming, conversation=session.conv,
                        groups=self.world.groups, ids=self.world.ids,
                        extra_sections=lambda: self.world.mod_prompt_sections("dialogue") + [
                            get_store(self.world.cfg).render("scenes/dialogue.md")],
                        mod_status=self.world.mod_status_lines())
                    result, toolbox, spoke = await self.world._run(
                        messages, session=session, continue_context=True,
                        ctx={"scene": "dialogue", "user_id": call.user_id, "conversation": session.conv},
                        conversation=session.conv, managed_context=True, allow_tools_last=True)
                    replies = getattr(toolbox, "spoken_messages", [])
                    if replies:
                        self._handoff(call, "语音本轮实际播放结果：\n" + "\n".join(replies), target=turn_target)
                        for reply in replies:
                            self._record(call, "speech_result", **json.loads(reply))
                    self._record(call, "turn_end", finish=result.get("finish"), spoke=spoke,
                                 failed=result.get("failed", False), failure_reason=result.get("failure_reason", ""),
                                 fallback_status=result.get("fallback_status", ""))
                    continue
                call.phase = "listening"
                # 手动打断后没有新输入时回到空闲，不能让已置位的中断事件反复唤醒自己。
                session.clear_turn_interrupt()
                session.control.wait_for_event("dialogue:" + call.id, "等待用户语音")
                try:
                    await asyncio.wait_for(self.world._handle_signal(session.messages, session.control),
                                           call.settings["dialogue"]["idle_seconds"])
                except asyncio.TimeoutError:
                    call.error = "长时间没有讲话，通话已结束"
                    break
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            call.error = str(exc)[:200] or type(exc).__name__
            self._record(call, "dialogue_error", message=call.error)
            raise
        finally:
            session.input_sources.remove(source)
            call.closed = True
            call.phase = "closed"
            await self._close_resources(call)
        return {"closed": True}

    async def _close_resources(self, call):
        call.capture_ticket = None
        if call.hotkey is not None:
            await call.hotkey.close()
            call.hotkey = None
        current = asyncio.current_task()
        tasks = [task for task in list(call.recognizers.values()) + [call.capture_task]
                 if task is not None and task is not current]
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        call.recognizers.clear()
        if call.microphone is not None:
            await asyncio.to_thread(call.microphone.close)
            call.microphone = None

    async def stop(self, reason="用户结束通话", expected=None):
        # 旧浏览器/旧设备的迟到退出不能取消后来已经开始的新通话。
        if expected is not None and self.call is not expected:
            return
        self.command_generation += 1
        async with self.stop_lock:
            await self._stop(reason, expected)

    async def _stop(self, reason, expected=None):
        call = self.call
        if call is None or (expected is not None and call is not expected):
            return
        call.closed = True
        call.phase = "closed"
        call.changed.set()
        self.world.speech.request_stop(reason)
        if call.session is not None and call.session.task is not asyncio.current_task():
            await call.session.cancel(reason)
        elif call.session is None and self.world.scheduler is not None:
            self.world.scheduler.cancel("dialogue:" + call.id)
        await self._close_resources(call)
        self._record(call, "closed", reason=reason)

    def interrupt(self):
        self.world.speech.request_stop("用户手动打断")
        if self.call and self.call.session:
            self.call.session.interrupt_turn("用户手动打断")

    async def mute(self, value):
        call = self.call
        if call is None or call.closed:
            raise ValueError("没有进行中的通话")
        call.muted = bool(value)
        call.reset_input = True
        if call.muted:
            ticket = call.capture_ticket
            if ticket is not None:
                self.ptt(call.id, "cancel", ticket[1], call.ptt_owner)
            if call.current_queue is not None:
                self._finish_input(call, False)

    def status(self):
        call = self.call
        return {"config": load(), "speech": self.world.speech.status(),
                "call": None if call is None else {
                    "id": call.id, "user_id": call.user_id, "nickname": call.nickname,
                    "input": call.input_backend, "phase": call.phase, "closed": call.closed,
                    "mode": call.settings["input"]["mode"], "hotkey": call.settings["input"]["hotkey"],
                    "hotkey_scope": call.settings["input"]["hotkey_scope"],
                    "provider": call.settings["asr"]["provider"], "ptt_pressed": call.capture_ticket is not None,
                    "muted": call.muted, "partial": call.partial, "error": call.error,
                    "session_id": getattr(call.session, "job_id", ""), "history": list(call.history)}}

    async def close(self):
        if self.shutdown_task is not None:
            await asyncio.gather(self.shutdown_task, return_exceptions=True)
        await self.stop("World 关闭")
        await self.asr_provider.close()
