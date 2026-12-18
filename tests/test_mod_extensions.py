"""验证模组可在测试 World 中独立加载、提供路由并清理资源。"""
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest

from aiohttp.test_utils import TestClient, TestServer

from world.mods import ModRegistry
from world.webchat import WebHub


class TestModExtensions(unittest.IsolatedAsyncioTestCase):
    async def test_enabled_mod_routes_are_protected_and_disabled_routes_absent(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for name in ("sample", "disabled"):
                folder = root / name
                folder.mkdir()
                folder.joinpath("mod.py").write_text(
                    "from aiohttp import web\n"
                    "from world.web_routes import WebRoute\n"
                    "async def page(request):\n"
                    "    return web.Response(text='mod page')\n"
                    "WEB_ROUTES = [WebRoute('', page)]\n",
                    encoding="utf-8",
                )
            root.joinpath("disabled", "mod.json").write_text('{"enabled": false}', encoding="utf-8")
            world = SimpleNamespace()
            world.mods = ModRegistry(root, world)
            world.mods.load()
            hub = WebHub(SimpleNamespace(web_token="test-token"), world, None)
            async with TestClient(TestServer(hub.app)) as client:
                async with client.get("/sample") as resp:
                    self.assertEqual(resp.status, 403)
                async with client.get("/sample", headers={"X-Token": "test-token"}) as resp:
                    self.assertEqual(resp.status, 200)
                    self.assertEqual(await resp.text(), "mod page")
                async with client.get("/disabled") as resp:
                    self.assertEqual(resp.status, 404)
                async with client.get("/chess") as resp:
                    self.assertEqual(resp.status, 404)

    async def test_scheduler_hooks_close_once_in_reverse_order_even_after_error(self):
        events = []
        registry = ModRegistry(Path("."), object())

        def start(world):
            events.append("start")

        async def close_first(world):
            events.append("first closed")

        async def close_second(world):
            events.append("second closed")
            raise RuntimeError("test cleanup error")

        registry.mods = {
            "first": SimpleNamespace(on_scheduler_start=start, on_scheduler_stop=close_first),
            "second": SimpleNamespace(on_scheduler_start=start, on_scheduler_stop=close_second),
        }
        registry.start()
        registry.start()
        with self.assertLogs("world.mod", level="ERROR"):
            await registry.stop()
        await registry.stop()
        self.assertEqual(events, ["start", "start", "second closed", "first closed"])
