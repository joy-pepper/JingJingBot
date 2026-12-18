import asyncio
import json
import signal
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

from aiohttp import ClientSession
from aiohttp.test_utils import TestClient, TestServer

from world.remote_access import Account, COOKIE, RemoteAccess, hash_password
from world.runtime import _run_service
from world.scene import SceneBus
from world.ssh_tunnel import ReverseTunnel
from world.webchat import WebHub

ORIGIN = "https://chat.example.test"
PASSWORD = "a password for testing"


class RemoteChatTests(unittest.IsolatedAsyncioTestCase):
    @classmethod
    def setUpClass(cls):
        cls.password_hash = hash_password(PASSWORD)

    async def asyncSetUp(self):
        self.world = SimpleNamespace(
            ids=SimpleNamespace(person_code=lambda uid: {"web:alice":"#0001", "dad-id":"#0002"}[uid]),
            mods=SimpleNamespace(mods={}),
            aliases=SimpleNamespace(resolve=lambda user: user),
            relations=SimpleNamespace(
                items=[
                    {"user_id": "web:alice", "nickname": "Alice"},
                    {"user_id": "dad-id", "nickname": "爸爸"},
                ],
                get=lambda user: {"web:alice": {"nickname": "Alice"},
                                  "dad-id": {"nickname": "爸爸"}}.get(user),
            ),
            memory=Mock(),
            commands=SimpleNamespace(handle=AsyncMock(return_value=False)),
        )
        self.world.memory.chat_log.return_value = []
        self.submit = AsyncMock()
        self.hub = WebHub(SimpleNamespace(web_token="local-token", owner_id="dad-id"),
                          self.world, self.submit)
        self.access = RemoteAccess(ORIGIN, {
            "alice": Account("alice", self.password_hash, "web:alice"),
            "operator": Account("operator", self.password_hash, admin=True),
            "bound-admin": Account("bound-admin", self.password_hash, "web:alice", admin=True),
        })
        self.client = TestClient(TestServer(self.access.build_app(self.hub)))
        await self.client.start_server()
        self.addAsyncCleanup(self.client.close)

    async def login(self, name):
        response = await self.client.post("/login", headers={"Origin": ORIGIN},
                                          data={"username": name, "password": PASSWORD},
                                          allow_redirects=False)
        self.assertEqual(response.status, 303)
        cookie = response.cookies[COOKIE]
        self.assertTrue(cookie["secure"])
        self.assertTrue(cookie["httponly"])
        return {"Cookie": f"{COOKIE}={cookie.value}", "Origin": ORIGIN}

    async def test_regular_account_uses_only_server_bound_identity(self):
        response = await self.client.get("/api/history?token=local-token")
        self.assertEqual(response.status, 401)
        headers = await self.login("alice")
        response = await self.client.get("/api/history?user=victim&conv=foreign", headers=headers)
        self.assertEqual(response.status, 200)
        self.world.memory.chat_log.assert_called_once_with("web:alice", limit=30)
        for path in ("/api/identities", "/api/room", "/api/state", "/voice", "/avatar",
                     "/api/voice/status", "/api/speech/player", "/api/voice/microphone"):
            response = await self.client.get(path, headers=headers)
            self.assertEqual(response.status, 403)
        forged = {"text": "hello", "user": "victim", "conv": "foreign", "name": "Fake"}
        response = await self.client.post("/api/say", json=forged, headers=headers)
        self.assertEqual(response.status, 200)
        msg = self.submit.await_args.args[0]
        self.assertEqual((msg.user_id, msg.nickname, msg.scene), ("web:alice", "Alice", "c2c"))
        self.assertEqual(msg.history_conversation, "web:alice")
        self.assertEqual(msg.conv, msg.reply_to)
        self.assertTrue(msg.conv.startswith("web:remote:"))
        self.world.commands.handle.assert_not_awaited()
        response = await self.client.post("/api/say", headers=headers, json={"text": "%help"})
        self.assertEqual(response.status, 403)
        self.submit.assert_awaited_once()

    async def test_admin_keeps_original_console_and_identity_switching(self):
        headers = await self.login("operator")
        response = await self.client.get("/", headers=headers)
        page = await response.text()
        self.assertIn('data-remote="true"', page)
        self.assertIn('data-name="爸爸" data-user="dad-id"', page)
        response = await self.client.get("/api/history", headers=headers)
        self.assertEqual((await response.json())["key"], "dad-id")
        response = await self.client.post("/api/say", headers=headers, json={"text": "hello"})
        self.assertEqual(response.status, 200)
        msg = self.submit.await_args.args[0]
        self.assertEqual((msg.user_id, msg.nickname, msg.conv), ("dad-id", "爸爸", "web:dad"))
        response = await self.client.get("/api/identities", headers=headers)
        identities = (await response.json())["items"]
        self.assertIn("web:alice", {item["user_id"] for item in identities})
        alice = next(item for item in identities if item["user_id"] == "web:alice")
        self.assertEqual((alice["name"], alice["label"]), ("Alice", "Alice #0001"))
        for user, name, conv in (("first-user", "角色 A", "a"), ("second-user", "角色 B", "b")):
            response = await self.client.post("/api/say", headers=headers,
                                              json={"text": "hello", "user": user, "name": name, "conv": conv})
            self.assertEqual(response.status, 200)
            msg = self.submit.await_args.args[0]
            self.assertEqual((msg.user_id, msg.nickname, msg.conv), (user, name, "web:" + conv))
        self.world.commands.handle.assert_awaited()
        response = await self.client.get("/avatar", headers=headers)
        self.assertEqual(response.status, 200)
        response = await self.client.post("/api/say", json={"text": "hello"},
                                          headers={**headers, "Origin": "https://other.example.test"})
        self.assertEqual(response.status, 403)

    async def test_plain_chat_history_does_not_expose_internal_meaning_or_audience(self):
        headers = await self.login('alice')
        self.world.memory.chat_log.return_value = [{
            'ts':'2026-12-08T12:00:00+08:00','kind':'say','text':'实际发送正文',
            'meta':{'meaning':'内部含义不能发给用户','audience':['hidden-user']}}]
        response = await self.client.get('/api/history',headers=headers)
        payload = await response.json()
        self.assertEqual(response.status,200)
        self.assertEqual(payload['items'][0]['text'],'实际发送正文')
        self.assertNotIn('内部含义',json.dumps(payload,ensure_ascii=False))
        self.assertNotIn('audience',payload['items'][0])

    async def test_explicit_admin_binding_takes_priority_over_owner(self):
        headers = await self.login("bound-admin")
        response = await self.client.get("/api/history", headers=headers)
        self.assertEqual((await response.json())["key"], "web:alice")
        response = await self.client.post("/api/say", headers=headers, json={"text": "hello"})
        self.assertEqual(response.status, 200)
        msg = self.submit.await_args.args[0]
        self.assertEqual((msg.user_id, msg.nickname, msg.history_conversation),
                         ("web:alice", "Alice", "web:alice"))

    async def test_regular_stream_filters_foreign_output_and_stops_after_logout(self):
        headers = await self.login("alice")
        response = await self.client.post("/api/say", headers=headers, json={"text": "hello"})
        self.assertEqual(response.status, 200)
        lane = self.submit.await_args.args[0].reply_to.removeprefix("web:")
        stream = await self.client.get("/events?conv=foreign&user=victim", headers=headers)
        self.addCleanup(stream.close)

        async def read_event():
            data = await asyncio.wait_for(stream.content.readuntil(b"\n\n"), timeout=2)
            return json.loads(data.removeprefix(b"data: "))

        self.assertEqual(await read_event(), {"type": "hello", "text": "Alice"})
        await self.hub.broadcast("foreign", "other user")
        self.hub.trace_sink("tool", {"text": "private trace"})
        await self.hub.broadcast(lane, "bound-user reply")
        self.assertEqual((await read_event())["text"], "bound-user reply")

        response = await self.client.post("/logout", headers=headers, allow_redirects=False)
        self.assertEqual(response.status, 303)
        await self.hub.broadcast(lane, "new reply after logout")
        self.assertEqual(await asyncio.wait_for(stream.content.read(), timeout=2), b"")
        response = await self.client.get("/api/history", headers=headers)
        self.assertEqual(response.status, 401)


class WebShutdownTests(unittest.IsolatedAsyncioTestCase):
    async def test_stop_disconnects_scene_streams_and_avatar_player(self):
        speech = SimpleNamespace(attach=AsyncMock(return_value="player"), detach=AsyncMock())
        world = SimpleNamespace(mods=SimpleNamespace(mods={}), scene=SceneBus(), speech=speech)
        cfg = SimpleNamespace(web_enabled=True, web_host="127.0.0.1", web_port=0, web_token="local-token")
        hub = WebHub(cfg, world, None)
        await hub.start()
        self.addAsyncCleanup(hub.stop)
        address = "http://127.0.0.1:%d" % hub._runner.addresses[0][1]
        params = {"token": "local-token"}

        async with ClientSession() as client:
            streams = []
            for _ in range(3):
                stream = await client.get(address + "/api/scene/events", params=params)
                self.assertEqual(await stream.content.readuntil(b"\n\n"), b"retry: 2000\n\n")
                streams.append(stream)
            player = await client.ws_connect(address + "/api/speech/player", params=params)
            self.assertEqual(len(world.scene.queues), 3)

            # 客户端保持连接并处理 WebSocket 关帧，服务端退出无需等客户端先断开。
            await asyncio.wait_for(asyncio.gather(hub.stop(), player.receive()), timeout=2)
            for stream in streams:
                self.assertEqual(await asyncio.wait_for(stream.read(), timeout=1), b"")

        self.assertEqual(world.scene.queues, [])
        speech.detach.assert_awaited_once_with("player")


class TunnelLifecycleTests(unittest.TestCase):
    def test_sigint_requests_graceful_stop_and_restores_handler(self):
        async def serve_until_stopped(_cfg, _trace, _channels, stop, **_options):
            signal.raise_signal(signal.SIGINT)
            await asyncio.wait_for(stop.wait(), timeout=1)

        # 用备用处理器接住意外信号，回归时不会中断整套测试。
        original_handler = Mock()
        previous = signal.signal(signal.SIGINT, original_handler)
        try:
            stop_request = Mock()
            stop_request.is_file.return_value = False
            with patch("world.runtime.serve", side_effect=serve_until_stopped), self.assertLogs("world.runtime") as logs:
                asyncio.run(_run_service(None, None, [], stop_request,
                                         remote=None, remote_port=0, tunnel=None))
            self.assertIn("收到退出请求：Ctrl+C", "\n".join(logs.output))
            original_handler.assert_not_called()
            self.assertIs(signal.getsignal(signal.SIGINT), original_handler)
        finally:
            signal.signal(signal.SIGINT, previous)

    def test_shutdown_terminates_child(self):
        import sys

        # 模拟 World 先读配置并创建隧道，再进入 asyncio.run。
        tunnel = ReverseTunnel([sys.executable, "-B", "-c", "import time; time.sleep(60)"])

        async def check_lifecycle():
            child_started = asyncio.Event()
            start_process = asyncio.create_subprocess_exec
            child = None

            async def track_child(*args, **kwargs):
                nonlocal child
                child = await start_process(*args, **kwargs)
                child_started.set()
                return child

            with patch("world.ssh_tunnel.asyncio.create_subprocess_exec", side_effect=track_child):
                tunnel.start()
                try:
                    await asyncio.wait_for(child_started.wait(), timeout=5)
                    with self.assertRaises(asyncio.TimeoutError):
                        await asyncio.wait_for(asyncio.shield(tunnel.task), timeout=0.2)
                    self.assertIsNone(child.returncode)
                finally:
                    await asyncio.wait_for(tunnel.close(), timeout=6)
            self.assertIsNotNone(child.returncode)

        asyncio.run(check_lifecycle())
