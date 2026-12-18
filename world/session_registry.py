# -*- coding: utf-8 -*-
"""token → Session 的等待路由与 pending resume。"""
from __future__ import annotations

from typing import Any, Dict, Optional
from .session_context import timestamp


class SessionRegistry:
    def __init__(self) -> None:
        self.waiting: Dict[str, Any] = {}
        self.pending: Dict[str, Dict[str, str]] = {}
        self.pending_at = {}
        self.hangs: Dict[str, Dict[str, str]] = {}

    def remember_hang(self, conversation: str, reason: str) -> None:
        # HANG 结束当前协程，只保留会话标记等下一条消息。
        if conversation:
            self.hangs[conversation] = {"conv": conversation, "reason": reason}

    def forget_hang(self, conversation: str) -> None:
        self.hangs.pop(conversation, None)

    def register(self, token: str, session) -> None:
        if token:
            self.waiting[token] = session

    def unregister(self, token: str, session=None) -> None:
        current = self.waiting.get(token)
        if session is None or current is session:
            self.waiting.pop(token, None)

    def discard_session(self, session) -> None:
        """终止会话时清理它的路由和提前唤醒；不影响同 token 的其他任务。"""
        tokens = {getattr(session, "wait_token", ""),
                  getattr(getattr(session, "control", None), "conv", "")}
        for token, owner in list(self.waiting.items()):
            if owner is session:
                tokens.add(token)
                self.waiting.pop(token, None)
        job_id = getattr(session, "job_id", "")
        for token, pending in list(self.pending.items()):
            if job_id:
                pending.pop(job_id, None)
            if token and token in tokens:
                pending.pop("", None)
            if not pending:
                self.pending.pop(token, None)
        for token, times in list(self.pending_at.items()):
            for source in list(times):
                if source not in self.pending.get(token, {}):
                    times.pop(source, None)
            if not times:
                self.pending_at.pop(token, None)

    def resume(self, token: str, note: str = "", job_id: str = "", at=None) -> bool:
        session = self.waiting.get(token)
        if session is None:
            # 按 job_id 保留提前到达的唤醒，旧任务的消息不能覆盖当前任务的消息。
            pending = self.pending.setdefault(token, {})
            pending.pop(job_id, None)
            pending[job_id] = note
            self.pending_at.setdefault(token, {})[job_id] = timestamp(at)
            return False
        if getattr(session, "phase", "") == "finished" or not session.accepts(job_id):
            return False
        session.accept_wait_result(note, at)
        return True

    def take_pending(self, token: str, job_id: str = "") -> Optional[Dict[str, str]]:
        pending = self.pending.pop(token, {})
        times = self.pending_at.pop(token, {})
        for source_id in reversed(pending):
            if not job_id or not source_id or source_id == job_id:
                return {"note": pending[source_id], "job_id": source_id, "at": times.get(source_id)}
        return None
