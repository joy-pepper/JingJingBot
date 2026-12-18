# -*- coding: utf-8 -*-
"""任务队列 + 协程帧。

- 队列负责排序（优先级 / 合并 / 老化）
- pump 只在"当前帧让出"时才启动下一个任务
- 帧挂起时协程原地保留（messages、工具轮次都还在），恢复后从原处继续
"""
from __future__ import annotations

import asyncio
import logging
import time
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Callable, Dict, List, Optional

from .clock import is_sleeping
from .jobs import LazyEvent, P0, P1, P2, P3, Job, JobQueue, JOB_TICK, JOB_MESSAGE
from .stack import Session
from .session_registry import SessionRegistry
from .message_policy import is_user_blocked

log = logging.getLogger("world.scheduler")

@dataclass
class IncomingMessage:
    user_id: str
    text: str
    nickname: str = ""
    scene: str = "c2c"
    reply_to: str = ""
    conversation: str = ""
    ts: float = field(default_factory=time.time)
    # 可显式指定历史会话，调度仍使用 conv 区分回复线路。
    history_conversation: str = ""
    # 渠道提供的真实提及与源 ID；正文出现 @ 字样不等于被提及，合并批次仍保留各消息标记。
    mention: bool = False
    message_id: str = ""

    @property
    def conv(self) -> str:
        return self.conversation or self.user_id


class Scheduler:
    def __init__(self, world,
                 on_speak=None,
                 interval_seconds: Optional[int] = None,
                 tick_minutes: Optional[int] = None,
                 merge_quiet: float = 3.0,
                 merge_max: float = 12.0, *,
                 on_new_batch: Optional[Callable[[IncomingMessage, Callable[[str], None]], None]] = None):
        self.world = world
        self.interval = max(5, int(interval_seconds or (tick_minutes or world.cfg.tick_minutes) * 60))
        self._on_new_batch = on_new_batch
        self.merge_quiet = max(0.0, float(merge_quiet))
        self.merge_max = max(self.merge_quiet, float(merge_max))

        self.queue = JobQueue()
        self.queue.merge_max = self.merge_max
        self.sessions = getattr(world, "sessions", None) or SessionRegistry()
        if getattr(world, "sessions", None) is None:
            setattr(world, "sessions", self.sessions)
        self._buffers: Dict[str, List[IncomingMessage]] = {}
        # 根 Session 按任务 ID 登记，会话索引负责同一会话的消息缓冲。
        self._sessions: Dict[str, Session] = {}
        self._conversations: Dict[str, Session] = {}
        self._running: Optional[Session] = None
        self._slot_available = LazyEvent()
        self._pending_coalesce = ""

        self._stop = LazyEvent()
        self._tasks: List[asyncio.Task] = []
        self.stats = {"ticks": 0, "messages": 0, "batches": 0,
                      "spoken": 0, "preempted": 0, "merged": 0,
                      "deferred_maintenance": 0, "suspended": 0}
        self._last_activity = time.time()

    # ---------- 生命周期 ----------
    async def start(self) -> None:
        self._tasks.append(asyncio.create_task(self._pump(), name="pump"))
        self._tasks.append(asyncio.create_task(self._ticker(), name="ticker"))
        mods = getattr(self.world, "mods", None)
        if mods is not None and hasattr(mods, "start"):
            mods.start()

    async def stop(self) -> None:
        self._stop.set()
        roots = [root for root in self._sessions.values()
                 if root.task is not None and not root.task.done()]
        for task in self._tasks:
            task.cancel()
        await asyncio.gather(*self._tasks, *(root.cancel("调度器已停止") for root in roots),
                             return_exceptions=True)
        mods = getattr(self.world, "mods", None)
        if mods is not None and hasattr(mods, "stop"):
            await mods.stop()

    # ---------- 入队 ----------
    async def submit(self, message: IncomingMessage) -> None:
        if is_user_blocked(self.world, message.user_id):
            return
        now = time.time()
        self._last_activity = now
        conv = message.conv

        session = self._conversations.get(conv)
        if session is not None:
            # 这一轮还在跑：先缓冲，等它 drain
            self._buffers.setdefault(conv, []).append(message)
            return

        self.sessions.forget_hang(conv)
        if self._on_new_batch is not None:
            self._on_new_batch(message, self.cancel)

        self.queue.put_nowait(
            Job(kind=JOB_MESSAGE, payload=[message], priority=P0,
                coalesce="conv:" + conv, merge="append",
                not_before=now + self.merge_quiet, created_at=now))
        self.stats["batches"] += 1

    def _drain(self, conv: str) -> List[IncomingMessage]:
        buffered = self._buffers.pop(conv, [])
        payload = self.queue.take("conv:" + conv)
        batch = [item for item in list(buffered) + list(payload or [])
                 if not is_user_blocked(self.world, item.user_id)]
        if len(batch) > 1:
            self.stats["merged"] += len(batch) - 1
        return batch

    def schedule(self, kind: str, payload: Any, priority: int = P2,
                 coalesce: str = "", merge: str = "latest", *,
                 not_before: float = 0.0, allow_active: bool = False) -> bool:
        """通用入队接口；allow_active 允许在同键任务仍运行时排入后续任务。"""
        if coalesce and not allow_active:
            if self._pending_coalesce == coalesce:
                log.info("schedule suppressed: pending %s", coalesce)
                return False
            for session in self._sessions.values():
                if session.job.coalesce == coalesce:
                    log.info("schedule suppressed: active %s", coalesce)
                    return False
        self.queue.put_nowait(Job(kind=kind, payload=payload, priority=priority,
                                  coalesce=coalesce, merge=merge, not_before=not_before))
        return True

    def cancel(self, coalesce: str) -> None:
        self.queue.remove(coalesce)

    def resume_session(self, token: str, note: str = "", job_id: str = "") -> bool:
        return self.sessions.resume(token, note, job_id=job_id)

    # ---------- 帧 ----------
    def _can_dispatch(self, job: Job) -> bool:
        # 老化只影响排队顺序；主动抢占严格比较声明优先级，不按业务名称特判。
        return self._running is None or job.priority < self._running.job.priority

    def _occupy_slot(self, session: Session) -> None:
        self._running = session
        self._slot_available.clear()
        self.queue.wake()

    def _release_slot(self, session: Session) -> None:
        if self._running is session:
            self._running = None
            self._slot_available.set()
            self.queue.wake()

    async def _pump(self) -> None:
        while not self._stop.is_set():
            job = await self.queue.get(self._can_dispatch)

            if job.priority >= P3 and self._too_busy_for_maintenance():
                self.stats["deferred_maintenance"] += 1
                job.not_before = time.time() + 30
                self.queue.put_nowait(job)
                await asyncio.sleep(0.05)
                continue

            if self._running is not None:
                root = self._running
                self.queue.put_nowait(job)
                self.stats["preempted"] += 1
                job.interrupted_session_id = root.active_leaf().job_id or root.job_id
                root.request_preempt("更高优先级任务：%s" % job.kind)
                # 请求后等安全点真正释放执行槽，不取消原协程，也不忙轮询。
                await self._slot_available.wait()
                continue

            if job.resume_session is not None:
                root = job.resume_session
                if not root.can_reclaim_slot():
                    continue
                self._occupy_slot(root)
                root.slot_granted(job.interrupted_session_id)
                continue

            self._pending_coalesce = job.coalesce
            try:
                payload_round = ""
                if isinstance(job.payload, dict):
                    payload_round = str(job.payload.get("round_id") or "")
                job_id = f"{job.kind}:{time.time_ns()}"
                round_id = payload_round or f"{job.kind}:{time.time_ns()}"
                conv = self._conv_of(job)
                if hasattr(self.world, "create_session"):
                    session = self.world.create_session(
                        job, self, job_id=job_id, round_id=round_id, conv=conv)
                else:
                    session = Session(
                        job=job, scheduler=self, job_id=job_id,
                        round_id=round_id, scene=job.kind, conv=conv)
                session.start_root(self, lambda root, key=job_id: self._root_finished(key, root))
            except Exception:
                # 工厂或初始化失败只影响这一项，执行槽尚未交给 Session。
                log.exception("创建 Session 失败：kind=%s coalesce=%s", job.kind, job.coalesce)
                continue
            finally:
                self._pending_coalesce = ""

            self._sessions[job_id] = session
            if session.conv:
                self._conversations[session.conv] = session
            self._occupy_slot(session)

    def _conv_of(self, job: Job) -> str:
        if job.kind == JOB_MESSAGE and job.payload:
            return job.payload[0].conv
        return ""

    def _root_finished(self, job_id: str, session: Session) -> None:
        try:
            self._sessions.pop(job_id, None)
            self.queue.remove("resume:" + job_id)
            session.deliver_handoff(source=job_id)
            if self._conversations.get(session.conv) is session:
                self._conversations.pop(session.conv)
                left = self._buffers.pop(session.conv, [])
                if left:
                    self.queue.put_nowait(Job(
                        kind=JOB_MESSAGE, payload=left, priority=P0,
                        coalesce="conv:" + session.conv, merge="append",
                        not_before=time.time()))

            mods = getattr(self.world, "mods", None)
            if mods is not None:
                try:
                    mods.notify("on_session_finished", {"session": session})
                except Exception:
                    log.exception("session_finished 通知失败")
        finally:
            self._release_slot(session)

    def park_root(self, root: Session, *, drop_queued=False) -> None:
        """释放根执行槽，事件等待可同时撤掉同键的待执行作业。"""
        self.stats["suspended"] += 1
        self._release_slot(root)
        if drop_queued and root.job.coalesce:
            self.queue.remove(root.job.coalesce)

    def enqueue_resume(self, root: Session) -> None:
        # 恢复作业携带原根 Session，使用原优先级参与排队。
        self.queue.put_nowait(Job(
            kind=root.job.kind, priority=root.job.priority,
            coalesce="resume:" + root.job_id, resume_session=root))

    def send_to_session(self, job_id, text, source="", at=None):
        """通用结果路由；消息及时间线由接收 Session 自己写入。"""
        for root in self._sessions.values():
            nodes = [root]
            while nodes:
                session = nodes.pop()
                if session.job_id == job_id:
                    return session.receive(text, source, at)
                nodes.extend(session.children)
        return False

    def focused_session(self, exclude=None):
        """领域无关的最近活动目标，挂起的任务同样可以接收交互结论。"""
        if self._running is not None and self._running is not exclude:
            return self._running.active_leaf()
        for root in reversed(list(self._sessions.values())):
            if root is not exclude and root.phase != "finished":
                return root.active_leaf()
        return None

    # ---------- 定时 ----------
    def _next_slot(self, now: datetime) -> datetime:
        step = self.interval
        epoch = now.timestamp()
        nxt = (int(epoch // step) + 1) * step
        return datetime.fromtimestamp(nxt, tz=now.tzinfo)

    def _too_busy_for_maintenance(self) -> bool:
        if time.time() - self._last_activity < 60:
            return True
        return self.queue.has_pending(P1) or bool(self._sessions)

    async def _ticker(self) -> None:
        cfg = self.world.cfg
        next_slot = self._next_slot(datetime.now().astimezone())
        while not self._stop.is_set():
            delay = max(1.0, (next_slot - datetime.now().astimezone()).total_seconds())
            try:
                await asyncio.wait_for(self._stop.wait(), timeout=delay)
                return
            except asyncio.TimeoutError:
                pass

            now = datetime.now().astimezone()
            next_slot = self._next_slot(now)

            if is_sleeping(now, cfg.sleep_start, cfg.sleep_end, self.world.sleep_enabled(),
                           getattr(self.world, "sleep_mode", lambda: "auto")()):
                continue

            self.queue.put_nowait(Job(kind=JOB_TICK, priority=P2, coalesce="tick"))
