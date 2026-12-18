"""World 的后台记忆维护：不创建 Session，小时和夜间整理共用执行锁。"""
import asyncio
import logging
from datetime import datetime, timedelta

from .clock import is_sleeping

log = logging.getLogger("world.memory.maintenance")


class MemoryMaintenance:
    def __init__(self, world, poll_seconds=30):
        self.world = world
        self.poll_seconds = poll_seconds
        self.task = None
        self._lock = None
        self.hour_slot = ""
        self.night_slot = ""

    @property
    def lock(self):
        # Python 3.9 下在真实异步执行环境中创建锁，兼容同步构造 World。
        if self._lock is None:
            self._lock = asyncio.Lock()
        return self._lock

    def start(self):
        if self.task is None or self.task.done():
            self.task = asyncio.create_task(self._run(), name="memory-maintenance")

    async def close(self):
        if self.task is not None:
            self.task.cancel()
            await asyncio.gather(self.task, return_exceptions=True)
            self.task = None

    def night_target(self, now):
        cfg = self.world.cfg
        enabled = self.world.sleep_enabled()
        sleeping = is_sleeping(now, cfg.sleep_start, cfg.sleep_end, enabled,
                               getattr(self.world, "sleep_mode", lambda: "auto")())
        if (not sleeping and enabled) or (not sleeping and now.hour >= cfg.sleep_end):
            return None
        return now - timedelta(days=1) if now.hour < cfg.sleep_end else now

    async def run_once(self, now=None, *, startup=False):
        now = now or datetime.now().astimezone()
        slot = now.strftime("%Y-%m-%dT%H")
        if startup or (now.minute >= 5 and self.hour_slot != slot):
            self.hour_slot = slot
            try:
                result = await self.world.run_hourly(now=now)
                log.info("后台小时整理完成：%s", result)
            except Exception:
                log.exception("后台小时整理失败，已提交单元保留")
        if startup:
            self.night_slot = slot
            try:
                # 与直接调用 World.night/run_hourly 共用锁；启动补整理不另开并行执行链。
                async with self.lock:
                    await self.world.consolidator.catch_up(now=now)
            except Exception:
                log.exception("后台启动补整理失败")
        elif self.night_slot != slot:
            target = self.night_target(now)
            if target is not None and self.world.consolidation_needed(target):
                self.night_slot = slot
                try:
                    result = await self.world.night(target)
                    log.info("后台夜间整理完成：%s", result)
                except Exception:
                    log.exception("后台夜间整理失败，已提交单元保留")

    async def _run(self):
        startup = True
        while True:
            try:
                await self.run_once(startup=startup)
            except Exception:
                # 单次检查失败不能让后台服务静默退出；取消仍由 CancelledError 正常向外传播。
                log.exception("后台记忆检查失败，稍后继续")
            startup = False
            await asyncio.sleep(self.poll_seconds)
