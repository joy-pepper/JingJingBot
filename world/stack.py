# -*- coding: utf-8 -*-
"""Session 树与执行控制。

Session 是封闭的执行容器：
  - 拥有自己的 messages / note / lifecycle
  - 可以拥有子 Session
  - 子 Session 不进入 Scheduler
  - 子 Session 挂起时整条链挂起
  - 子 Session 结束后把结果 return 给父 Session

"""
from __future__ import annotations

import asyncio
import logging
import time
from dataclasses import dataclass, field
from .jobs import LazyEvent
from typing import Any, Callable, List, Optional
from .session_context import timestamp, dated, AnyEvent
from .session_memory import SessionMemory

WAIT = "wait"
HANG = "hang"
EVENT_WAIT = "event_wait"
PREEMPT = "preempt"
# 保留旧 mod 导入的常量名，内部统一按事件等待处理。
GAME_WAIT = EVENT_WAIT
RETURN = "return"

MAX_WAIT = 60.0
MAX_SESSION_DEPTH = 5
log = logging.getLogger("world.session")


@dataclass
class Control:
    signal: str = ""
    seconds: float = 0.0
    reason: str = ""
    value: Any = None
    conv: str = ""
    session: Any = None
    waiter: Optional[Callable] = None

    def reset(self) -> None:
        self.signal = ""
        self.seconds = 0.0
        self.reason = ""
        self.value = None
        self.conv = ""

    def wait(self, seconds: float, reason: str = "") -> None:
        self.signal = WAIT
        self.seconds = max(0.0, min(MAX_WAIT, float(seconds)))
        self.reason = reason

    def hang(self, reason: str = "", conv: str = "") -> None:
        self.signal = HANG
        self.reason = reason
        self.conv = conv

    def wait_for_event(self, token: str = "", reason: str = "") -> None:
        self.signal = EVENT_WAIT
        self.reason = reason
        self.conv = token

    def game_wait(self, token: str = "", reason: str = "") -> None:
        """兼容旧 mod，新增调用使用 wait_for_event。"""
        self.wait_for_event(token, reason)

    def return_(self, value: Any = None) -> None:
        self.signal = RETURN
        self.value = value

    async def consume(self) -> bool:
        """消费本轮控制信号；HANG 交给 Session 在结束时登记。"""
        signal = self.signal
        if signal == HANG:
            return True
        seconds, reason, target = self.seconds, self.reason, self.conv
        self.reset()
        if self.waiter is not None and signal in (WAIT, EVENT_WAIT):
            await self.waiter(signal, 0.0 if signal == EVENT_WAIT else seconds, reason, target)
        return signal == RETURN


@dataclass
class Session:
    """一个封闭的执行容器。"""

    job: Any
    job_id: str = ""
    round_id: str = ""
    scene: str = ""
    conv: str = ""
    parent: Optional["Session"] = None
    scheduler: Any = None
    children: List["Session"] = field(default_factory=list)
    active_child: Optional["Session"] = None
    depth: int = 1
    phase: str = "created"
    messages: List[dict] = field(default_factory=list)
    note: str = ""
    note_at: str = ""
    mod_state: dict = field(default_factory=dict)
    result: Any = None
    control: Control = field(default_factory=Control)
    task: Any = None
    runner: Optional[Callable] = None
    suspended: LazyEvent = field(default_factory=LazyEvent)
    wait_event: LazyEvent = field(default_factory=LazyEvent)
    wait_token: str = ""
    done: LazyEvent = field(default_factory=LazyEvent)
    waiter: Optional[Callable] = None
    prompt_messages: list = field(default_factory=list)
    prompt_updated_at: str = ""
    context_started_at: str = field(default_factory=timestamp)
    prompt_factory: Any = None
    interrupt_event: LazyEvent = field(default_factory=LazyEvent)
    turn_interrupt_event: LazyEvent = field(default_factory=LazyEvent)
    turn_interrupt_reason: str = ""
    resume_event: LazyEvent = field(default_factory=LazyEvent)
    interrupt_reason: str = ""
    interrupted_at: str = ""
    resumed_at: str = ""
    paused_seconds: float = 0.0
    pause_started: float = 0.0
    resume_version: int = 0
    context_resume_version: int = 0
    inbox: list = field(default_factory=list)
    input_sources: list = field(default_factory=list)
    context_dropped_messages: int = 0
    timeline: list = field(default_factory=list)
    interrupted_generations: list = field(default_factory=list)
    interrupted_session_id: str = ""
    interaction: Any = None
    model_profile: str = ""
    memory_context: SessionMemory = field(default_factory=SessionMemory)
    fallback_state: Any = None  # 当前回复轮的失败收尾状态；不会跨语音回复轮累计预算。


    def __post_init__(self) -> None:
        if self.control.session is None:
            self.control.session = self

    def bind_model_profile(self, name: str) -> str:
        """首次模型执行时锁定配置；抢占/挂起恢复不因入口场景变化而换平台。"""
        if not self.model_profile:
            self.model_profile = name
        return self.model_profile

    def configure_memory(self, **policy):
        """mod 在自己的工厂/runner 中定制关联记忆，不直接改提示词或其他 Session。"""
        self.memory_context.configure(**policy)

    def request_memory_refresh(self):
        """请求在下一次生成前刷新；不打断工具、不直接启动模型或新 Session。"""
        self.memory_context.request()

    def _bind_waiter(self):
        self.waiter = self.pause
        self.control.waiter = self.waiter

    def start_root(self, scheduler, on_finished) -> None:
        """绑定根 Session 的执行协程，协程真正退出后再完成结算。"""
        self.scheduler = scheduler
        self._bind_waiter()
        self.task = asyncio.create_task(self._run_root())

        def settled(_task):
            # 即使协程在首次执行前被取消，也会结算并通知调度器收回执行槽。
            try:
                self._settle_root()
            finally:
                on_finished(self)

        self.task.add_done_callback(settled)

    async def _run_root(self):
        try:
            await self.run_active()
        except asyncio.CancelledError:
            log.info("任务被打断：%s", self.job.kind)
            raise
        except Exception:
            log.exception("任务失败：%s", self.job.kind)


    async def run(self) -> Any:
        if self.phase == "finished":
            return self.result
        self.phase = "running"
        self.interrupted_session_id = getattr(self.job, "interrupted_session_id", "")
        if self.runner is not None:
            self.result = await self.runner(self)
            return self.result
        from .session_handlers import run_session
        self.result = await run_session(self)
        return self.result

    def root(self):
        node = self
        while node.parent is not None:
            node = node.parent
        return node

    def request_preempt(self, reason=""):
        root = self.root()
        if root.phase == "finished":
            return
        root.interrupt_reason = reason
        root.timeline.append({"kind": "preempt_request", "at": timestamp(), "reason": reason})
        root.interrupt_event.set()

    def interrupt_turn(self, reason="收到新的输入"):
        root = self.root()
        root.turn_interrupt_reason = reason
        root.turn_interrupt_event.set()
        root.timeline.append({"kind": "turn_interrupt", "at": timestamp(), "reason": reason})

    def clear_turn_interrupt(self) -> None:
        self.root().turn_interrupt_event.clear()

    def generation_interrupt(self):
        root = self.root()
        return AnyEvent(root.interrupt_event, root.turn_interrupt_event)

    def can_reclaim_slot(self) -> bool:
        return (self.phase != "finished" and not self.done.is_set()
                and self.active_leaf().suspended.is_set() and not self.resume_event.is_set())

    def slot_granted(self, interrupted_session_id="") -> None:
        if interrupted_session_id:
            self.interrupted_session_id = interrupted_session_id
        self.resume_event.set()

    async def checkpoint(self):
        """只在安全边界让出；普通工具内的 await 不会自动暂停整个 Session。"""
        # 即使当前没有请求，也给输入和调度协程一次运行机会，避免连续即时工具饿死抢占。
        await asyncio.sleep(0)
        root = self.root()
        if self.phase == "finished" or root.phase == "finished":
            return False
        if not root.interrupt_event.is_set():
            return False
        root.interrupt_event.clear()
        waiter = self.waiter or root.waiter
        if waiter is None:
            return False
        await waiter(PREEMPT, 0, root.interrupt_reason, "")
        return True

    def receive(self, text, source="", at=None):
        if self.phase == "finished":
            return False
        self.inbox.append({"text": text, "source": source, "at": timestamp(at),
                           "received_at": timestamp()})
        return True

    def drain_inbox(self):
        rows, self.inbox = self.inbox, []
        return [{"role": "user", "content": dated(
            "来源：%s；接收时间：%s\n%s" % (r["source"] or "外部任务", r["received_at"], r["text"]),
            "事件发生", r["at"])} for r in rows]

    def collect_inputs(self):
        """共享服务通过通用输入源供给新事件，只有本 Session 接收并维护自己的上下文。"""
        for source in tuple(self.input_sources):
            source(self)

    def slide_context(self, prompt, tools, max_tokens, settings):
        from .session_context import slide_context
        rows, dropped = slide_context(self.messages, prompt, tools, max_tokens, settings,
                                      self.context_dropped_messages)
        if dropped:
            self.messages[:] = rows
            self.context_dropped_messages += dropped
        return dropped

    def begin_pause(self, reason):
        self.pause_started = time.monotonic()
        self.interrupted_at = timestamp()
        self.timeline.append({"kind": "pause", "at": self.interrupted_at, "reason": reason})
        self.suspend(reason)

    async def pause(self, signal, seconds, reason, target):
        """等待条件由 Session 管理，条件满足后仍要等根 Session 重新拿槽。"""
        log.info("帧挂起：%s %.1fs %s", signal, seconds, reason or "")
        root = self.root()
        scheduler = root.scheduler
        self.begin_pause(reason)
        self.suspended.set()
        root.resume_event.clear()
        root.interrupt_event.clear()
        scheduler.park_root(root, drop_queued=signal == EVENT_WAIT)
        try:
            if signal == WAIT:
                try:
                    await asyncio.wait_for(root.turn_interrupt_event.wait(), timeout=max(0.05, seconds))
                except asyncio.TimeoutError:
                    pass
            elif signal == EVENT_WAIT:
                await self._wait_for_event(target or self.conv, root)

            scheduler.enqueue_resume(root)
            await root.resume_event.wait()
            self.end_pause()
        finally:
            self.suspended.clear()

    async def _wait_for_event(self, token, root):
        registry = root.scheduler.sessions
        self.wait_event.clear()
        self.wait_token = token
        registry.register(token, self)
        try:
            # 登记和取回提前到达的结果之间不让出协程，避免漏掉早到通知。
            pending = registry.take_pending(token, self.job_id)
            if pending is not None:
                registry.resume(token, **pending)
            await AnyEvent(self.wait_event, root.turn_interrupt_event).wait()
        finally:
            registry.unregister(token, self)
            self.wait_token = ""

    def end_pause(self):
        elapsed = time.monotonic() - self.pause_started
        self.paused_seconds += elapsed
        self.resumed_at = timestamp()
        self.resume_version += 1
        self.timeline.append({"kind": "resume", "at": self.resumed_at})
        self.phase = "running"
        ancestor = self.parent
        while ancestor is not None:
            ancestor.child_resumed(self, elapsed)
            ancestor = ancestor.parent

    def child_resumed(self, child, elapsed):
        self.interrupted_at = child.interrupted_at
        self.resumed_at = child.resumed_at
        self.resume_version += 1
        self.paused_seconds += elapsed
        self.timeline.extend([
            {"kind": "child_pause", "at": child.interrupted_at, "child": child.job_id},
            {"kind": "child_resume", "at": child.resumed_at, "child": child.job_id}])

    def accept_wait_result(self, note, at=None):
        self.note = note
        self.note_at = timestamp(at)
        self.wait_event.set()

    def take_wait_result(self):
        note, self.note = self.note, ""
        return note, self.note_at

    @property
    def name(self) -> str:
        return self.scene or getattr(self.job, "kind", "")

    def accepts(self, job_id: str) -> bool:
        if not job_id or not self.job_id:
            return True
        return job_id == self.job_id

    async def run_active(self) -> Any:
        """从当前节点递归到最深 active child 后执行。"""
        node = self
        while node.active_child is not None:
            node = node.active_child
        return await node.run()

    def spawn_child(self, child: "Session") -> None:
        if self.phase in ("finished", "suspended"):
            raise RuntimeError("当前 Session 不可创建子 Session")
        if self.active_child is not None:
            raise RuntimeError("同一时间只能有一个 active child")
        if self.depth >= MAX_SESSION_DEPTH:
            raise RuntimeError("Session 深度超过 %d" % MAX_SESSION_DEPTH)
        child.parent = self
        child.depth = self.depth + 1
        self.children.append(child)
        self.active_child = child
        self.phase = "waiting_child"

    async def run_child(self, child: "Session", runner):
        """子 Session 在根 Session 的协程和执行槽内运行。"""
        self.spawn_child(child)
        child.scheduler = self.root().scheduler
        child.runner = runner
        if self.waiter is not None:
            child._bind_waiter()
        result = None
        try:
            result = await child.run_active()
        finally:
            if child.phase != "finished":
                child.finish(result)
        return child.result

    def active_leaf(self) -> "Session":
        node = self
        while node.active_child is not None:
            node = node.active_child
        return node

    def chain_running(self) -> bool:
        node = self
        while node is not None:
            if node.phase in ("suspended", "finished"):
                return False
            node = node.active_child
        return True

    def child_finished(self, result: Any = None) -> None:
        child = self.active_child
        if child is None:
            return
        self.active_child = None
        self.children.remove(child)
        self.phase = "ready"
        self.note = ""
        self.result = result

    def suspend(self, reason: str = "") -> None:
        self.phase = "suspended"
        self.note = reason

    def resume(self, note: str = "") -> None:
        if self.phase == "finished":
            return
        self.phase = "ready"
        self.note = note

    def abort(self, reason: str = "") -> None:
        if self.phase == "finished":
            return
        self.note = reason
        self.control.return_()
        self.phase = "finished"
        if self.parent is not None:
            self.parent.child_finished(None)

    async def cancel(self, reason: str = "") -> None:
        """终止 Root Session 整条执行链；当前任务调用时先返回，让 Engine 正常退栈。"""
        if self.parent is not None:
            raise ValueError("cancel 必须对 Root Session 调用")
        world = getattr(self.scheduler, "world", None)
        registry = getattr(world, "sessions", None)
        nodes = []

        def collect(node):
            nodes.append(node)
            for child in list(node.children):
                collect(child)

        collect(self)
        for node in reversed(nodes):
            # 先清理等待，再改变 control；子节点的 abort 会通知其父节点。
            if registry is not None:
                registry.discard_session(node)
            node.abort(reason)
        task = self.task
        if task is not None and task is not asyncio.current_task():
            if not task.done():
                task.cancel()
            # 让等待协程的 finally 和 Scheduler 的完成回调实际执行，释放调度占位。
            await asyncio.gather(task, return_exceptions=True)

    def finish(self, result: Any = None) -> None:
        if self.phase == "finished":
            return
        self.phase = "finished"
        self.result = result
        if self.parent is not None:
            self.parent.child_finished(result)

    def _settle_root(self):
        registry = self.scheduler.sessions
        if self.control.signal == HANG:
            registry.remember_hang(self.control.conv or self.conv, self.control.reason)
            self.control.reset()
        registry.discard_session(self)
        self.finish(self.result)
        self.done.set()

    def deliver_handoff(self, source):
        if isinstance(self.result, dict) and self.result.get("resume_note"):
            self.scheduler.send_to_session(self.interrupted_session_id,
                                           self.result["resume_note"], source=source)
