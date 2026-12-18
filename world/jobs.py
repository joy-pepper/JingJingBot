# -*- coding: utf-8 -*-
"""任务对象 + 优先级队列。

优先级：
  P0 聊天消息（最重要）
  P1 唤醒/定时回访
  P2 整点 tick
  P3 普通维护任务（记忆整理由 World 后台服务执行）

规则：
  - 同 coalesce 键的任务会合并（append / latest）
  - 到 not_before 才可执行
  - 等太久或连续被插队会临时提权，避免饿死
"""
from __future__ import annotations

import asyncio
import time
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Optional, Tuple

P0, P1, P2, P3 = 0, 1, 2, 3

JOB_TICK = "tick"
JOB_MESSAGE = "message"
JOB_DEFER = "defer"
JOB_WAIT = "wait"
JOB_RESUME = "resume"
JOB_DIALOGUE = "dialogue"

AGING_SECONDS = 60.0
AGING_SKIPS = 3


class LazyEvent:
    """在 Python 3.9 下避免同步构造 asyncio.Event 绑定错误。"""

    def __init__(self) -> None:
        self._event = None
        self._set = False

    def _get(self):
        if self._event is None:
            self._event = asyncio.Event()
            if self._set:
                self._event.set()
        return self._event

    def set(self) -> None:
        self._set = True
        if self._event is not None:
            self._event.set()

    def clear(self) -> None:
        self._set = False
        if self._event is not None:
            self._event.clear()

    def is_set(self) -> bool:
        return self._set

    async def wait(self) -> None:
        await self._get().wait()


@dataclass
class Job:
    kind: str
    payload: Any = None
    priority: int = P2
    coalesce: str = ""
    merge: str = "latest"          # append / latest
    not_before: float = 0.0
    created_at: float = field(default_factory=time.time)
    skips: int = 0
    # 恢复项只引用原 Root，不重建 Session，也不重新执行其 handler。
    resume_session: Any = field(default=None, repr=False)
    interrupted_session_id: str = ""

    def absorb(self, other: "Job") -> None:
        if self.merge == "append":
            try:
                self.payload = list(self.payload) + list(other.payload)
            except TypeError:
                self.payload = other.payload
            self.not_before = min(self.not_before, other.not_before)
        else:
            self.payload = other.payload
            self.not_before = other.not_before
        self.created_at = min(self.created_at, other.created_at)

    def effective(self, now: float) -> int:
        if self.priority < P0:
            return self.priority
        score = self.priority
        if now - self.created_at >= AGING_SECONDS:
            score -= 1
        if self.skips >= AGING_SKIPS:
            score -= 1
        return max(P0, score)


class JobQueue:
    def __init__(self) -> None:
        self._jobs: List[Job] = []
        self._event = LazyEvent()

    # ---------- 入队 ----------
    async def put(self, item: Any, **kwargs: Any) -> None:
        self.put_nowait(item, **kwargs)

    def put_nowait(self, item: Any, **kwargs: Any) -> None:
        if isinstance(item, Job):
            job = item
        else:
            kind, payload = item
            job = Job(kind=kind, payload=payload)
        for key, value in kwargs.items():
            setattr(job, key, value)
        if not job.not_before:
            job.not_before = time.time()
        if job.coalesce:
            for existing in self._jobs:
                if existing.coalesce == job.coalesce:
                    existing.absorb(job)
                    limit = getattr(self, "merge_max", 0)
                    if limit and existing.not_before > existing.created_at + limit:
                        existing.not_before = existing.created_at + limit
                    self._event.set()
                    return
        self._jobs.append(job)
        self._event.set()

    # ---------- 出队 ----------
    def wake(self) -> None:
        """外部调度条件变化，重新检查队列。"""
        self._event.set()

    async def get(self, eligible: Optional[Callable[[Job], bool]] = None) -> Job:
        while True:
            now = time.time()
            candidates = [j for j in self._jobs if eligible is None or eligible(j)]
            ready = [j for j in candidates if j.not_before <= now]
            if ready:
                job = min(ready, key=lambda j: (j.effective(now), j.created_at))
                self._jobs.remove(job)
                return job
            delay = min((j.not_before for j in candidates), default=None)
            self._event.clear()
            try:
                if delay is None:
                    await self._event.wait()
                else:
                    await asyncio.wait_for(self._event.wait(),
                                           timeout=max(0.01, delay - now))
            except asyncio.TimeoutError:
                pass

    # ---------- 合并（drain 用） ----------
    def take(self, coalesce: str) -> Optional[Any]:
        for job in list(self._jobs):
            if job.coalesce == coalesce:
                self._jobs.remove(job)
                return job.payload
        return None

    def remove(self, coalesce: str) -> bool:
        for job in list(self._jobs):
            if job.coalesce == coalesce:
                self._jobs.remove(job)
                return True
        return False

    # ---------- 其他 ----------
    def has_pending(self, max_priority: int = P1) -> bool:
        return any(j.priority <= max_priority for j in self._jobs)

    def qsize(self) -> int:
        return len(self._jobs)

    def pending(self) -> List[Job]:
        return list(self._jobs)

    def clear(self) -> None:
        self._jobs.clear()
