"""确认报纸需要显式启用，且使用用户配置的来源和投递位置。"""

import asyncio
from datetime import datetime
import json
from pathlib import Path
import socket
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, Mock, patch

import httpx

from config import ConfigError
from mod.newspaper import config, mod, service
from world.llm import LLM
from world.jobs import P3
from world.model_config import ModelProfile
from world.mods import ModRegistry
from world.scheduler import Scheduler
from world.state import State


class NewspaperConfigTests(unittest.IsolatedAsyncioTestCase):
    async def test_missing_config_does_not_register_or_contact_services(self):
        with TemporaryDirectory() as directory, patch.object(config, "PATH", Path(directory) / "missing.json"):
            mod.on_scheduler_start(SimpleNamespace())
            self.assertIsNone(mod._timer_task)
            with patch.object(service, "candidates") as candidates, patch.object(service, "_review") as review:
                self.assertIsNone(await service.refresh(SimpleNamespace()))
            candidates.assert_not_called()
            review.assert_not_called()

    async def test_opted_in_newspaper_uses_configured_source_and_delivery(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            path = root / "settings.json"
            room = root / "room"
            world_file = root / "world.json"
            world_file.write_text('{"clock":{"last_paper":"2026-12-08"},"custom":42}', encoding="utf-8")
            state = State(world_file)
            state.load()
            state.save = Mock(wraps=state.save)
            output = room / "书桌" / "日报.md"
            path.write_text(json.dumps({
                "enabled": True, "title": "今日快报", "output_path": "书桌/日报.md",
                "feeds": {"示例 RSS": "https://example.invalid/feed"},
            }), encoding="utf-8")
            feeds = (("示例 RSS", "https://example.invalid/feed"),)
            clock = datetime.fromisoformat("2026-12-10T00:01:00+08:00")
            profile = ModelProfile("test", "responses", "https://example.invalid/v1", "model", "")
            cfg = SimpleNamespace(room_dir=room, default_model_profile="test", model_profiles={"test": profile})
            client = LLM(cfg)
            requests = []

            def respond(request):
                requests.append(request)
                return httpx.Response(200, json={"status": "completed", "output": [{
                    "type": "message", "content": [{"type": "output_text",
                                                  "text": '{"items":[{"title":"保留"}]}'}],
                }]})

            client._client = httpx.AsyncClient(transport=httpx.MockTransport(respond))
            self.addAsyncCleanup(client.close)
            world = SimpleNamespace(cfg=cfg, state=state, model_client=Mock(return_value=client),
                                    trace=SimpleNamespace(event=Mock()))
            session = SimpleNamespace(job=SimpleNamespace(payload="2026-12-09"))
            handler = mod.SESSION_HANDLERS[mod.JOB_DAILY]
            prompts = SimpleNamespace(texts={"mods/newspaper/review.md": ""}, render=Mock(return_value="审核"))
            with patch.object(config, "PATH", path), patch.object(mod, "_now", return_value=clock), \
                    patch.object(service, "get_store", return_value=prompts), \
                    patch.object(service, "candidates", return_value=[{
                        "title": "候选", "summary": "", "source": "示例 RSS",
                    }]) as candidates:
                self.assertIn("《今日快报》", await handler(world, session))
                self.assertEqual(await handler(world, session), "already")
            candidates.assert_called_once_with(feeds)
            world.model_client.assert_called_once_with()
            self.assertEqual(len(requests), 1)
            self.assertEqual(requests[0].url.path, "/v1/responses")
            payload = json.loads(requests[0].content)
            self.assertEqual(payload["max_output_tokens"], 12000)
            self.assertFalse(payload["stream"])
            self.assertIn("保留", output.read_text(encoding="utf-8"))
            self.assertEqual(state.data["clock"]["last_paper"], "2026-12-09")
            state.save.assert_called_once_with()
            self.assertEqual(json.loads(world_file.read_text(encoding="utf-8")), state.data)
            self.assertEqual(state.data["custom"], 42)

    async def test_preview_uses_unified_client_without_writing(self):
        with TemporaryDirectory() as directory:
            room = Path(directory) / "new-room"
            cfg = SimpleNamespace(room_dir=room)
            settings = config.NewspaperConfig(True, Path("日报"), "日报", ())
            client = SimpleNamespace(close=AsyncMock())
            with patch.object(service, "load_newspaper_config", return_value=settings), \
                    patch.object(service, "LLM", return_value=client) as make_client, \
                    patch.object(service, "candidates", return_value=[]):
                result = await service._run_cli(cfg, dry=True)
            self.assertIn("《日报》", result["text"])
            self.assertFalse(room.exists())
            make_client.assert_called_once_with(cfg)
            client.close.assert_awaited_once_with()

    async def test_manual_delivery_respects_running_world_lock(self):
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as lock:
            lock.bind(("127.0.0.1", 0))
            lock.listen(1)
            cfg = SimpleNamespace(lock_port=lock.getsockname()[1])
            with patch.object(service, "load_newspaper_config", return_value=SimpleNamespace(enabled=True)), \
                    patch("world.engine.World") as world:
                with self.assertRaisesRegex(ConfigError, "无法取得 World 运行锁"):
                    await service._run_cli(cfg, dry=False)
                world.assert_not_called()

    async def test_invalid_config_is_not_scheduled(self):
        with TemporaryDirectory() as directory:
            path = Path(directory) / "settings.json"
            path.write_text('{"enabled": true, "output_path": "../bad"}', encoding="utf-8")
            with patch.object(config, "PATH", path), self.assertLogs(mod.log, level="WARNING"):
                mod.on_scheduler_start(SimpleNamespace())
                self.assertIsNone(mod._timer_task)
                with self.assertRaises(ConfigError):
                    await service.refresh(SimpleNamespace())

    async def test_morning_startup_runs_registered_handler_and_stops_timer(self):
        delivered = asyncio.Event()
        world = SimpleNamespace(
            cfg=SimpleNamespace(tick_minutes=60),
            state=SimpleNamespace(data={"clock": {}}),
            trace=SimpleNamespace(event=lambda text: delivered.set()),
        )
        world.mods = ModRegistry(Path("."), world)
        world.mods.mods[mod.NAME] = mod
        world.scheduler = Scheduler(world, interval_seconds=3600)
        # 报纸沿用空闲时调度的 P3，测试提前提供空闲状态。
        world.scheduler._last_activity -= 61
        now = datetime.fromisoformat("2026-12-10T09:00:00+08:00")
        refresh = AsyncMock(return_value={"text": "日报"})
        with patch.object(mod, "_now", return_value=now), patch.object(mod, "refresh", refresh), \
                patch.object(mod, "load_config", return_value=SimpleNamespace(enabled=True)), \
                patch.object(world.scheduler, "schedule", wraps=world.scheduler.schedule) as schedule:
            await world.scheduler.start()
            try:
                await asyncio.wait_for(delivered.wait(), timeout=2)
                timer = mod._timer_task
            finally:
                await world.scheduler.stop()
        schedule.assert_called_once_with(mod.JOB_DAILY, "2026-12-09", priority=P3,
                                        coalesce=f"{mod.JOB_DAILY}:2026-12-09")
        refresh.assert_awaited_once_with(world, when=now)
        self.assertTrue(timer.cancelled())
        self.assertIsNone(mod._timer_task)

    async def test_afternoon_start_waits_until_local_midnight(self):
        afternoon = datetime(2026, 12, 10, 15).astimezone()
        midnight = datetime(2026, 12, 11).astimezone()
        sleeper = AsyncMock(side_effect=[None, asyncio.CancelledError()])
        world = SimpleNamespace(state=SimpleNamespace(data={"clock": {}}), scheduler=Mock())
        with patch.object(mod, "_now", side_effect=[afternoon, midnight]), \
                patch.object(mod, "asyncio", SimpleNamespace(sleep=sleeper)):
            with self.assertRaises(asyncio.CancelledError):
                await mod._daily_loop(world)
        self.assertEqual(sleeper.await_args_list[0].args, (midnight.timestamp() - afternoon.timestamp(),))
        world.scheduler.schedule.assert_called_once_with(mod.JOB_DAILY, "2026-12-10", priority=P3,
                                                        coalesce=f"{mod.JOB_DAILY}:2026-12-10")

    async def test_queued_delivery_skips_after_noon_or_on_a_different_day(self):
        session = SimpleNamespace(job=SimpleNamespace(payload="2026-12-09"))
        with patch.object(mod, "refresh", new_callable=AsyncMock) as refresh:
            for now in ("2026-12-10T12:00:00+08:00", "2026-12-11T09:00:00+08:00"):
                with self.subTest(now=now), patch.object(mod, "_now", return_value=datetime.fromisoformat(now)):
                    self.assertIsNone(await mod.SESSION_HANDLERS[mod.JOB_DAILY](SimpleNamespace(), session))
        refresh.assert_not_awaited()
