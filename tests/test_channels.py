"""渠道拆分后的路由及运行入口回归测试。"""
import asyncio
from pathlib import Path
from types import SimpleNamespace
import tempfile
import unittest
from unittest.mock import AsyncMock, patch

from aiohttp import ClientSession

from world import runtime
from world.config import WorldConfig
from world.mods import ModRegistry
from world.trace import Trace
from world.transport import AddressError, TransportRouter
from world.webchat import WebHub


class TestChannels(unittest.IsolatedAsyncioTestCase):
    async def test_routes_platform_replies_and_rejects_legacy_targets(self):
        router = TransportRouter()
        qq, web = AsyncMock(), AsyncMock()
        router.register("qq", qq)
        router.register("web", web)
        await router.send("qq:group:old-group", "群回复")
        qq.assert_awaited_once_with("group:old-group", "群回复")
        with self.assertRaisesRegex(AddressError, "缺少渠道"):
            await router.send("old-openid", "旧私聊地址")
        with self.assertRaisesRegex(AddressError, "无效渠道「group」"):
            await router.send("group:old-group", "旧群地址")
        await router.send("web:room", "网页回复")
        web.assert_awaited_once_with("room", "网页回复")
        with self.assertRaises(ConnectionError):
            await router.send("offline:room", "不可跨渠道发送")
        self.assertEqual(qq.await_count, 1)

    async def test_disabled_channel_factory_is_not_loaded(self):
        mod = SimpleNamespace(CHANNELS={"test": lambda *_: self.fail("已禁用的渠道被构造")})
        registry = ModRegistry(Path("."), object())
        registry.mods["test"] = mod
        self.assertEqual(registry.create_channels(None, []), [])

    async def test_qq_events_keep_conversation_keys_separate_from_reply_address(self):
        from mod.qq.adapter import QQBot

        client = object.__new__(QQBot)
        client.settings = SimpleNamespace(enable_group=True, allowed=lambda _: True)
        client.world = SimpleNamespace(
            aliases=SimpleNamespace(resolve=lambda user: "person" if user == "openid" else user),
            commands=SimpleNamespace(handle=AsyncMock(return_value=False)),
            relations=SimpleNamespace(get=lambda _: None),
            ids=SimpleNamespace(person_no=lambda _: None),
            groups=SimpleNamespace(ensure=lambda _: {}, log=lambda *a, **kw: None, muted=lambda _: False),
            observe_group_member=lambda *args: None,
        )
        client.submit = AsyncMock()
        client._seen, client._msg_ids = {}, {}
        await client.on_c2c_message_create(SimpleNamespace(
            author=SimpleNamespace(user_openid="openid"), content="私聊", id="message-1"))
        await client.on_group_at_message_create(SimpleNamespace(
            group_openid="friends", author={"member_openid": "member", "username": "群友"},
            content="群聊", id="message-2"))
        direct, group = (call.args[0] for call in client.submit.await_args_list)
        self.assertEqual((direct.user_id, direct.scene, direct.conv, direct.reply_to),
                         ("person", "c2c", "person", "qq:openid"))
        self.assertEqual((group.user_id, group.scene, group.conv, group.reply_to),
                         ("member", "group", "group:friends", "qq:group:friends"))

    async def test_disabled_qq_group_does_not_touch_world_or_download(self):
        from mod.qq.adapter import QQBot

        client = object.__new__(QQBot)
        client.settings = SimpleNamespace(enable_group=False)
        client._image_marks = AsyncMock()
        client.submit = AsyncMock()
        message = SimpleNamespace(
            group_openid="friends", author={"member_openid": "member"},
            content="%help", attachments=[{"url": "https://example.invalid/image"}])
        await client.on_group_at_message_create(message)
        await client.on_group_message_create(message)
        client._image_marks.assert_not_awaited()
        client.submit.assert_not_awaited()

    async def test_web_runs_without_channel_credentials(self):
        ready = asyncio.Future()

        class TestHub(WebHub):
            async def start(self):
                await super().start()
                addresses = self._runner.addresses
                ready.set_result(addresses[0][1])

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg = WorldConfig(root / "brain", root / "room", root / "image",
                              root / "audio", "", "", "", web_port=0, web_token="test-token")
            stop = asyncio.Event()
            # 使用临时 World 数据，并隔离联网维护和仓库里其它 mod 的后台任务。
            with patch.object(runtime, "ROOT", root), patch.object(runtime, "WebHub", TestHub), \
                 patch("world.memory_maintenance.MemoryMaintenance.start"):
                task = asyncio.create_task(runtime.serve(cfg, Trace(level="off"), [], stop))
                try:
                    port = await asyncio.wait_for(ready, 3)
                    async with ClientSession() as client:
                        async with client.get(f"http://127.0.0.1:{port}/?token=test-token") as resp:
                            self.assertEqual(resp.status, 200)
                finally:
                    stop.set()
                    await asyncio.wait_for(task, 3)
