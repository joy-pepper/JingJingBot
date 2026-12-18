"""用独立的模拟游戏验证调试路由和连接隔离。"""

from types import SimpleNamespace
import unittest
from unittest.mock import patch

from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

from mod.game import mod as game
from world.webchat import WebHub


class TestGamepadDebug(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.received = []
        cfg = SimpleNamespace(web_token="web-secret")
        world = SimpleNamespace(mods=SimpleNamespace(mods={"game": game}))
        hub = WebHub(cfg, world, None)
        hub.app.router.add_get("/demo/game", self.fake_game)
        self.client = TestClient(TestServer(hub.app))
        await self.client.start_server()
        self.addAsyncCleanup(self.client.close)
        url = str(self.client.make_url("/demo/game")).replace("http:", "ws:")
        secret_config = SimpleNamespace(get=lambda field, default: "game-secret")
        for change in (patch.object(game, "_cfg", return_value={"games": [{"id": "demo", "name": "示例游戏", "url": url}]}),
                       patch.object(game, "load_secrets", return_value=secret_config),
                       patch.object(game, "DEBUG_GAMES", set()),
                       patch.dict(game.STATE, {"game": None, "ws": None, "start_task": None, "session_obj": None})):
            change.start()
            self.addCleanup(change.stop)

    async def fake_game(self, request):
        ws = web.WebSocketResponse()
        await ws.prepare(request)
        async for packet in ws:
            message = packet.json()
            self.received.append(message)
            if message["type"] == "start":
                await ws.send_json({"type": "frame", "text": "等待确认", "awaiting_input": True,
                                    "controls": ['{"op":"confirm"}']})
            if message["type"] == "input":
                await ws.send_json({"type": "result", "status": "end", "message": "已确认"})
            if message["type"] == "stop":
                break
        return ws

    async def connect(self, name):
        ws = await self.client.ws_connect(f"/game/debug?game={name}&token=web-secret")
        self.addAsyncCleanup(ws.close)
        self.assertEqual((await ws.receive_json(timeout=2))["type"], "debug_connected")
        await ws.send_json({"type": "start"})
        return ws, await ws.receive_json(timeout=2)

    async def test_relay_auth_catalog_and_exclusive_connection(self):
        response = await self.client.get("/game/debug?game=demo")
        self.assertEqual(response.status, 403)
        async with self.client.get("/api/mod/game/status?token=web-secret") as response:
            self.assertEqual({entry["id"] for entry in (await response.json())["games"]},
                             {"demo"})
        ws, frame = await self.connect("demo")
        self.assertEqual(frame["text"], "等待确认")
        self.assertEqual(self.received[0], {"type": "hello", "protocol": 1, "token": "game-secret", "seq": 1})
        self.assertEqual(self.received[1]["options"], {"manual": True})
        blocked = await game.console(None, {}, {"op": "start", "game": "demo"})
        self.assertIn("正在手动调试", blocked["error"])
        async with self.client.ws_connect("/game/debug?game=demo&token=web-secret") as duplicate:
            self.assertEqual((await duplicate.receive_json(timeout=2))["type"], "error")
        await ws.send_json({"type": "input", "input": {"op": "confirm"}, "job_id": "fake"})
        self.assertEqual((await ws.receive_json(timeout=2))["status"], "end")
        self.assertEqual(self.received[-1], {"type": "input", "input": {"op": "confirm"}, "seq": 3})

    async def test_debug_cannot_take_model_connection(self):
        with patch.dict(game.STATE, {"game": "demo", "start_task": SimpleNamespace(done=lambda: False)}):
            async with self.client.ws_connect("/game/debug?game=demo&token=web-secret") as ws:
                self.assertIn("已有连接", (await ws.receive_json(timeout=2))["message"])
        self.assertEqual(self.received, [])
