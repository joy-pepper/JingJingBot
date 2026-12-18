# -*- coding: utf-8 -*-
"""Session job handler 注册表。

Session 只负责调用 handler，不再按 job kind 写分支。
"""
from __future__ import annotations

from typing import Any, Callable, Dict

from .jobs import (JOB_DEFER, JOB_MESSAGE,
                   JOB_RESUME, JOB_TICK,
                   JOB_WAIT, JOB_DIALOGUE)

class SessionHandlers:
    def __init__(self, world):
        self.world = world
        self.handlers: Dict[str, Callable] = {}

    def register(self, kind: str, fn: Callable) -> None:
        if not isinstance(kind, str) or not kind.strip() or not callable(fn):
            raise ValueError("任务类型或 Session handler 无效")
        if kind in self.handlers:
            raise ValueError(f"Session handler 已注册：{kind}")
        self.handlers[kind] = fn

    def get(self, kind: str):
        return self.handlers.get(kind)

    async def run(self, session) -> Any:
        fn = self.get(session.job.kind)
        if fn is None:
            raise RuntimeError("没有 Session handler：%s" % session.job.kind)
        return await fn(self.world, session)


def install_defaults(registry: SessionHandlers) -> None:
    async def dialogue(world, session):
        return await world.voice.run_session(session, session.job.payload)

    registry.register(JOB_DIALOGUE, dialogue)
    async def tick(world, session):
        s = session.scheduler
        s.stats["ticks"] += 1
        result = await world.tick(session=session)
        s.stats["spoken"] += int(result.get("spoke") or 0)
        return result

    async def message(world, session):
        s = session.scheduler
        batch = session.job.payload
        conv = batch[0].conv
        s.stats["messages"] += len(batch)
        result = await world.on_batch(
            batch, drain=lambda: s._drain(conv), session=session)
        s.stats["spoken"] += int(result.get("spoke") or 0)
        return result

    async def defer(world, session):
        s = session.scheduler
        payload = session.job.payload or {}
        result = await world.on_defer(payload.get("user_id"), payload.get("note") or "",
                                      reply_to=payload.get("reply_to", ""),
                                      conversation=payload.get("conversation", ""), session=session)
        s.stats["spoken"] += int(result.get("spoke") or 0)
        return result

    async def resume(world, session):
        s = session.scheduler
        payload = session.job.payload or {}
        result = await world.on_resume(payload.get("conv"), payload.get("reason") or "",
                                       session=session)
        s.stats["spoken"] += int(result.get("spoke") or 0)
        return result

    async def wait(world, session):
        return await world.group_followup.run(world, session)

    registry.register(JOB_TICK, tick)
    registry.register(JOB_MESSAGE, message)
    registry.register(JOB_DEFER, defer)
    registry.register(JOB_RESUME, resume)
    registry.register(JOB_WAIT, wait)


def get_registry(world) -> SessionHandlers:
    registry = getattr(world, "session_handlers", None)
    if registry is None:
        registry = SessionHandlers(world)
        install_defaults(registry)
        mods = getattr(world, "mods", None)
        if mods is not None and hasattr(mods, "register_session_handlers"):
            mods.register_session_handlers(registry)
        setattr(world, "session_handlers", registry)
    return registry


async def run_session(session) -> Any:
    scheduler = getattr(session, "scheduler", None)
    world = getattr(scheduler, "world", None) if scheduler is not None else None
    if world is None:
        raise RuntimeError("Session 没有 world")
    return await get_registry(world).run(session)
