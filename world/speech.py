"""统一发言队列：内核拥有顺序和结算，avatar/扬声器仅执行并报告设备状态。"""
import asyncio
from dataclasses import dataclass, field
import math
import logging
import time
import uuid

from .audio_io import Speaker, echo_reference
from .session_context import timestamp
from .voice_config import load

log = logging.getLogger("world.speech")


@dataclass
class Utterance:
    text: str
    backend: str
    session_id: str = ""
    id: str = field(default_factory=lambda: uuid.uuid4().hex)
    state: str = "synthesizing"
    position: float = 0.0
    duration: float = 0.0
    error: str = ""
    reason: str = ""
    asset: dict = field(default_factory=dict)
    finished: asyncio.Event = field(default_factory=asyncio.Event)
    stop: asyncio.Event = field(default_factory=asyncio.Event)
    started: asyncio.Event = field(default_factory=asyncio.Event)
    last_progress: float = field(default_factory=time.monotonic)
    created_at: str = field(default_factory=timestamp)
    player: str = ""


class SpeechService:
    def __init__(self, world):
        self.world = world
        self.lock = asyncio.Lock()
        self.current = None
        self.players = {}
        self.primary = ""
        self.speaker = Speaker()
        self.closed = False
        self.echo_reference = None

    async def attach(self, send):
        ident = uuid.uuid4().hex
        self.players[ident] = send
        if not self.primary:
            self.primary = ident
        try:
            await send({"type": "player", "id": ident, "active": ident == self.primary})
        except BaseException:
            self.players.pop(ident, None)
            if self.primary == ident:
                self.primary = ""
            raise
        return ident

    async def detach(self, ident):
        self.players.pop(ident, None)
        if ident != self.primary:
            return
        current = self.current
        if current is not None and current.player == ident and not current.finished.is_set():
            current.error = "avatar 播放器连接已断开"
            current.state = "failed"
            current.finished.set()
        self.primary = next(iter(self.players), "")
        while self.primary:
            try:
                await asyncio.wait_for(self.players[self.primary](
                    {"type": "player", "id": self.primary, "active": True}), 1)
                break
            except Exception:
                self.players.pop(self.primary, None)
                self.primary = next(iter(self.players), "")

    def report(self, player, ident, kind, position=0, duration=0, error=""):
        item = self.current
        if item is None or item.id != ident or item.finished.is_set():
            return False
        if item.backend == "avatar" and (player != item.player or player != self.primary):
            return False
        if kind not in ("started", "progress", "completed", "stopped", "failed"):
            return False
        if kind in ("progress", "completed") and not item.started.is_set():
            return False
        try:
            position, duration = float(position), float(duration)
        except (ValueError, TypeError):
            return False
        if not math.isfinite(position) or not math.isfinite(duration) or position < 0 or duration < 0:
            return False
        if not item.duration and 0 < duration < 3600:
            item.duration = duration
        if item.duration and position > item.duration + .5:
            return False
        if position + .05 < item.position:
            return False
        item.position = min(position, item.duration) if item.duration else position
        item.last_progress = time.monotonic()
        if kind == "started":
            item.started.set()
            item.state = "playing"
        if kind in ("completed", "stopped", "failed"):
            if kind == "completed" and item.duration and item.position < item.duration - .2:
                item.error = "播放器提前报告结束，未确认整段输出完成"
                item.state = "failed"
            else:
                item.state = "interrupted" if item.stop.is_set() or kind == "stopped" else kind
                if error:
                    item.error = str(error)[:150]
            item.finished.set()
        return True

    def request_stop(self, reason="用户打断"):
        if self.current is not None and not self.current.finished.is_set():
            self.current.reason = reason
            self.current.stop.set()

    async def _wait(self, task, item, session):
        """取消的单位是当前合成/播放，不是整个通话 Session。"""
        stopping = asyncio.create_task(item.stop.wait())
        interrupt = asyncio.create_task(session.generation_interrupt().wait()) if session is not None else None
        watchers = [task, stopping] + ([interrupt] if interrupt else [])
        try:
            done, _ = await asyncio.wait(watchers, return_when=asyncio.FIRST_COMPLETED)
            if task in done:
                return await task
            item.reason = item.reason or "Session 收到更高优先级输入"
            item.stop.set()
            raise InterruptedError(item.reason)
        finally:
            for child in watchers:
                if not child.done():
                    child.cancel()
            await asyncio.gather(*watchers, return_exceptions=True)

    async def _watch_avatar(self, item, cfg):
        began = time.monotonic()
        maximum = max(1, self.world.cfg.speech_max_ms / 1000)
        while not item.finished.is_set():
            elapsed = time.monotonic() - began
            if not item.started.is_set() and elapsed >= cfg["start_timeout"]:
                raise RuntimeError("avatar 尚未开始播放；请打开页面并点击启用声音")
            if item.started.is_set() and time.monotonic() - item.last_progress > cfg["progress_timeout"]:
                raise RuntimeError("avatar 播放进度反馈超时")
            if elapsed > maximum + cfg["start_timeout"]:
                raise RuntimeError("发言超过最大播放时间")
            try:
                await asyncio.wait_for(item.finished.wait(), .2)
            except asyncio.TimeoutError:
                pass

    async def _play_speaker(self, item, cfg, report):
        try:
            await asyncio.wait_for(self.speaker.play(
                self.world.tts.dir / item.asset["audio"], cfg["device"], report),
                max(1, self.world.cfg.speech_max_ms / 1000))
        except asyncio.TimeoutError:
            raise RuntimeError("发言超过最大播放时间") from None

    async def _stop_device(self, item, cfg):
        failed = item.state == "failed"
        self.world.scene.emit("speech_stop", speech_id=item.id)
        sender = self.players.get(item.player)
        if item.backend == "avatar" and sender:
            try:
                await asyncio.wait_for(sender({"type": "stop", "speech_id": item.id}), 1)
                await asyncio.wait_for(item.finished.wait(), cfg["stop_timeout"])
            except (asyncio.TimeoutError, ConnectionError, RuntimeError):
                # 最后一次观测仍可用，但不能声称知道精确停止点。
                item.asset["stop_unconfirmed"] = True
        if failed:
            item.state = "failed"

    def result(self, item, elapsed):
        words = item.asset.get("timings") or []
        complete = item.state == "completed"
        played_end = 0
        speaking = ""
        for word in words:
            if word["end"] <= item.position:
                played_end = max(played_end, word.get("text_end", 0))
            elif word["start"] <= item.position < word["end"]:
                speaking = word.get("word", "")
        if complete:
            played_end = len(item.text)
        return {"speech_id": item.id, "status": item.state,
                "backend": item.backend, "playback_seconds": round(item.position, 3),
                "blocked_seconds": round(elapsed, 3), "duration_seconds": item.duration,
                "played_text": item.text[:played_end], "current_word": speaking,
                "unplayed_text": item.text[played_end:] if words or complete else "无法按字词确定",
                "precision": ("字词时间轴" if words else "音频时间，无字词时间轴") +
                             ("；停止点为最后观测估计" if item.asset.get("stop_unconfirmed") else "；设备输出位置估计"),
                "reason": item.reason or item.error, "created_at": item.created_at,
                "settled_at": timestamp()}

    async def speak(self, text, session=None, emotion=""):
        began = time.monotonic()
        async with self.lock:
            cfg = load()["playback"]
            item = Utterance(text, cfg["backend"], getattr(session, "job_id", ""))
            self.current = item
            try:
                if self.closed:
                    raise RuntimeError("语音服务已关闭")
                if item.backend == "avatar" and not self.primary:
                    raise RuntimeError("avatar 播放器未连接，请打开 /avatar 页面并启用声音")
                synthesis = asyncio.create_task(self.world.tts.synth_asset(text, emotion=emotion))
                asset = await self._wait(synthesis, item, session)
                if not asset:
                    raise RuntimeError("TTS 未生成音频，请检查语音配置")
                item.asset = asset
                self.echo_reference = await asyncio.to_thread(
                    echo_reference, self.world.tts.dir / asset["audio"])
                item.duration = asset.get("duration", 0)
                item.state = "ready"
                item.player = self.primary if item.backend == "avatar" else "speaker"
                self.world.scene.emit("speak", text=text, audio=None, managed=True,
                                      backend=item.backend, speech_id=item.id,
                                      ms=int(item.duration * 1000) if item.duration else 5000)
                if item.backend == "avatar":
                    await self.players[item.player]({"type": "play", "speech_id": item.id,
                        "text": text, "audio": asset["audio"], "duration": item.duration,
                        "timings": asset.get("timings", [])})
                    playing = asyncio.create_task(self._watch_avatar(item, cfg))
                else:
                    def report(kind, position, duration):
                        self.report("speaker", item.id, kind, position, duration)
                    playing = asyncio.create_task(self._play_speaker(item, cfg, report))
                await self._wait(playing, item, session)
                if not item.finished.is_set():
                    raise RuntimeError("播放器结束但没有输出结算")
            except InterruptedError:
                item.state = "interrupted"
                await self._stop_device(item, cfg)
            except asyncio.CancelledError:
                item.stop.set()
                item.state = "interrupted"
                await self._stop_device(item, cfg)
                raise
            except Exception as exc:
                item.state = "failed"
                item.error = str(exc)[:180]
                item.stop.set()
                await self._stop_device(item, cfg)
            finally:
                item.finished.set()
                self.current = None
                self.echo_reference = None
                # 包括任务取消后的已播放部分；任何发言入口共用一份实际播放记录。
                result = self.result(item, time.monotonic() - began)
                self.world.scene.emit("speech_settled", **result)
                try:
                    self.world.memory.record_speech(result, item.session_id, getattr(session, "scene", "") or "room",
                                                    self.world.display_name())
                except Exception:
                    log.exception("记录实际语音播放结果失败：speech_id=%s", item.id)
            return result

    def status(self):
        item = self.current
        return {"backend": load()["playback"]["backend"], "avatar_connected": bool(self.primary),
                "players": len(self.players), "current": None if item is None else {
                    "speech_id": item.id, "state": item.state, "position": item.position}}

    def is_echo(self, pcm):
        """纯播放参考相关性门控仅减少自触发；混合人声仍交 VAD，不能替代声学回声消除。"""
        item, ref = self.current, self.echo_reference
        if item is None or ref is None or not item.started.is_set() or item.finished.is_set():
            return False
        import numpy as np
        samples = np.frombuffer(pcm, dtype="<i2").astype("float32")
        samples -= samples.mean()
        norm = np.linalg.norm(samples)
        if norm < 1:
            return False
        position = item.position + min(.3, time.monotonic() - item.last_progress)
        center = int(position * 16000)
        for at in range(max(0, center - 6400), min(len(ref) - len(samples), center + 1600), 160):
            part = ref[at:at + len(samples)]
            part = part - part.mean()
            other = np.linalg.norm(part)
            if other > 1e-6 and abs(float(np.dot(samples, part) / (norm * other))) > .82:
                return True
        return False

    async def close(self):
        self.closed = True
        self.request_stop("服务关闭")
