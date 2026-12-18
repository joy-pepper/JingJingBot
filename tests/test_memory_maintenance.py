"""后台维护不占 Session，小时/夜间串行，停止内核时取消正在等待的维护。"""
import asyncio
import os
from datetime import datetime, timedelta
from pathlib import Path
import tempfile
import unittest
from unittest.mock import AsyncMock, patch

from world.config import WorldConfig
from world.engine import World
from world.consolidate import ConsolidateBusy
from world.scheduler import IncomingMessage, Scheduler
from world.session_handlers import get_registry


class MemoryMaintenanceTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        self.world = World(WorldConfig(root / "brain", root / "room", root / "image", root / "audio", "", "", ""),
                           mod_root=root / "mod")
        self.addAsyncCleanup(self.world.close)

    async def test_background_hourly_does_not_block_message_or_create_maintenance_session(self):
        started, gate, cancelled, answered = (asyncio.Event() for _ in range(4))
        async def hourly(**kwargs):
            started.set()
            try:
                await gate.wait()
            finally:
                cancelled.set()
        async def message(*args, **kwargs):
            answered.set()
            return {"spoke": 0}
        self.world.hourly.run = hourly
        self.world.consolidator.catch_up = AsyncMock(return_value=[])
        self.world.on_batch = message
        scheduler = Scheduler(self.world, merge_quiet=0)
        self.world.scheduler = scheduler
        self.addAsyncCleanup(scheduler.stop)
        await scheduler.start()
        with patch.object(self.world, "create_session", wraps=self.world.create_session) as factory:
            self.world.maintenance.start()
            original_task = self.world.maintenance.task
            self.world.maintenance.start()
            self.assertIs(original_task, self.world.maintenance.task)
            await asyncio.wait_for(started.wait(), 2)
            await scheduler.submit(IncomingMessage("dad", "立即聊天"))
            await asyncio.wait_for(answered.wait(), 2)
            self.assertEqual([call.args[0].kind for call in factory.call_args_list], ["message"])
            self.assertIsNone(get_registry(self.world).get("hourly"))
            self.assertIsNone(get_registry(self.world).get("night"))
            await self.world.maintenance.close()
        self.assertTrue(cancelled.is_set())
        with self.world.consolidator.lock():
            pass
        self.world.consolidator.catch_up.assert_not_awaited()

    async def test_hourly_and_nightly_share_execution_lock_and_isolated_client(self):
        started, gate = asyncio.Event(), asyncio.Event()
        async def hourly(**kwargs):
            started.set()
            await gate.wait()
            return []
        self.world.hourly.run = hourly
        self.world.consolidator.run = AsyncMock(return_value={"skipped": True})
        first = asyncio.create_task(self.world.run_hourly())
        await asyncio.wait_for(started.wait(), 2)
        second = asyncio.create_task(self.world.night())
        try:
            await asyncio.sleep(0)
            self.world.consolidator.run.assert_not_awaited()
        finally:
            gate.set()
            await asyncio.wait_for(asyncio.gather(first, second), 2)
        self.world.consolidator.run.assert_awaited_once()
        self.assertIsNot(self.world.memory_llm, self.world.llm)
        self.assertIs(self.world.hourly.llm, self.world.consolidator.llm)
        self.assertIsNot(self.world.hourly.trace, self.world.trace)
        self.assertEqual(self.world.hourly.trace.level, "off")

    async def test_startup_and_hourly_timer_do_not_duplicate_same_hour(self):
        self.world.run_hourly = AsyncMock(return_value=[])
        self.world.consolidator.catch_up = AsyncMock(return_value=[])
        at = datetime(2026, 11, 28, 13, 4).astimezone()
        service = self.world.maintenance
        await service.run_once(at, startup=True)
        await service.run_once(at.replace(minute=5))
        self.assertEqual(self.world.run_hourly.await_count, 1)
        await service.run_once(at + timedelta(hours=1))
        self.assertEqual(self.world.run_hourly.await_count, 1)
        await service.run_once(at.replace(minute=5) + timedelta(hours=1))
        self.assertEqual(self.world.run_hourly.await_count, 2)
        self.world.consolidator.catch_up.assert_awaited_once_with(now=at)

    async def test_failed_hourly_does_not_prevent_nightly_or_spin_same_slot(self):
        self.world.run_hourly = AsyncMock(side_effect=RuntimeError("模拟维护失败"))
        self.world.consolidation_needed = lambda day: True
        self.world.night = AsyncMock(return_value={"skipped": False})
        at = datetime(2026, 11, 28, 23, 5).astimezone()
        await self.world.maintenance.run_once(at)
        await self.world.maintenance.run_once(at)
        self.world.run_hourly.assert_awaited_once()
        self.world.night.assert_awaited_once_with(at)

    async def test_process_lock_is_not_stolen_when_long_task_exceeds_old_timeout(self):
        path = self.world.consolidator.dir / ".consolidate.lock"
        with self.world.consolidator.lock():
            os.utime(path, (1, 1))
            with self.assertRaises(ConsolidateBusy):
                with self.world.consolidator.lock():
                    self.fail("不能抢走仍被持有的系统锁")
        # 遗留锁文件可以重新取得，不依赖删除文件或等待过期。
        with self.world.consolidator.lock():
            pass

    async def test_background_service_survives_unexpected_cycle_error(self):
        recovered = asyncio.Event()
        async def cycle(**kwargs):
            if kwargs["startup"]:
                raise RuntimeError("模拟单次检查失败")
            recovered.set()
        self.world.maintenance.run_once = cycle
        self.world.maintenance.poll_seconds = .001
        self.world.maintenance.start()
        await asyncio.wait_for(recovered.wait(), 2)
        self.assertFalse(self.world.maintenance.task.done())
        await self.world.maintenance.close()
