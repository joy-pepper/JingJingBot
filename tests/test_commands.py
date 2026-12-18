"""同一权限表驱动命令执行和帮助。"""
from pathlib import Path
import tempfile
import unittest
from unittest.mock import AsyncMock, patch

from world.config import WorldConfig
from world.engine import World


class TestCommands(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        mods = root / "mod"
        enabled = mods / "sample"
        enabled.mkdir(parents=True)
        enabled.joinpath("mod.py").write_text(
            "async def run(router, ctx):\n"
            "    return ctx['channel'] + ':' + ctx['args']\n"
            "COMMANDS = {\n"
            "    'status': {'permission': 'inspect', 'description': '查看状态', 'handler': run},\n"
            "    'hidden': {'permission': 'privileged', 'description': '内部命令', 'handler': run},\n"
            "    'admin_only': {'permission': 'all', 'description': '仅限全权用户', 'handler': run},\n"
            "    'HELP': {'permission': 'all', 'description': '同名命令', 'handler': run},\n"
            "}\n",
            encoding="utf-8",
        )
        disabled = mods / "disabled"
        disabled.mkdir()
        disabled.joinpath("mod.py").write_text(
            "COMMANDS = {'disabled': {'permission': 'all', 'description': '禁用', 'handler': str}}",
            encoding="utf-8",
        )
        disabled.joinpath("mod.json").write_text('{"enabled": false}', encoding="utf-8")
        cfg = WorldConfig(root / "brain", root / "room", root / "image", root / "audio", "", "", "")
        with self.assertLogs(level="ERROR") as logs:
            self.world = World(cfg, mod_root=mods)
            self.addAsyncCleanup(self.world.close)
        self.assertTrue(any("sample.HELP" in line for line in logs.output))
        self.users = {
            "reader": {"permissions": ["help", "inspect"]},
            "inspector": {"permissions": ["inspect"]},
            "empty": {"permissions": []},
            "missing": {"nickname": "未配置权限"},
            "admin": {"permissions": ["all"]},
        }
        relations = patch.object(self.world.relations, "get", side_effect=self.users.get)
        relations.start()
        self.addCleanup(relations.stop)

    async def test_help_lists_only_accessible_registered_commands(self):
        reply = AsyncMock()
        router = self.world.commands
        self.assertTrue(await router.handle("reader", "", "%help", reply=reply))
        listing = reply.await_args.args[0]
        self.assertIn("%status", listing)
        self.assertIn("%help", listing)
        self.assertNotIn("%hidden", listing)
        self.assertNotIn("%admin_only", listing)
        self.assertNotIn("%reload", listing)
        self.assertNotIn("%disabled", listing)

        await router.handle("reader", "", "%help %STATUS", reply=reply)
        reply.assert_awaited_with("%status：查看状态")
        await router.handle("reader", "", "%help hidden", reply=reply)
        self.assertNotIn("内部命令", reply.await_args.args[0])

    async def test_mod_command_uses_core_router_and_permissions(self):
        reply = AsyncMock()
        router = self.world.commands
        self.assertTrue(await router.handle("reader", "", "%status arg", channel="qq", reply=reply))
        reply.assert_awaited_once_with("qq:arg")
        self.assertTrue(await router.handle("reader", "", "%hidden", reply=reply))
        self.assertTrue(await router.handle("unknown", "", "%help", reply=reply))
        self.assertEqual(reply.await_count, 1)
        self.assertFalse(await router.handle("reader", "", "%disabled", reply=reply))

    async def test_unprivileged_users_cannot_execute_any_registered_command(self):
        router = self.world.commands
        reply = AsyncMock()
        # 直接检查 handler 没被调用，避免只验证回复文本而漏掉实际副作用。
        for command in router.commands.values():
            handler = AsyncMock(return_value="不应执行")
            with patch.object(command, "handler", handler):
                for user in ("empty", "missing", "unknown"):
                    with self.subTest(user=user, command=command.name):
                        self.assertTrue(await router.handle(user, "", "%" + command.name, reply=reply))
                handler.assert_not_awaited()
        reply.assert_not_awaited()

    async def test_help_requires_its_own_permission(self):
        router = self.world.commands
        reply = AsyncMock()
        await router.handle("inspector", "", "%help", reply=reply)
        await router.handle("inspector", "", "%help status", reply=reply)
        reply.assert_not_awaited()
        await router.handle("inspector", "", "%status", reply=reply)
        reply.assert_awaited_once_with("web:")
        self.users["help_only"] = {"permissions": ["help"]}
        reply.reset_mock()
        await router.handle("help_only", "", "%help", reply=reply)
        self.assertIn("可用命令：%help\n", reply.await_args.args[0])
        self.assertNotIn("%status", reply.await_args.args[0])

    async def test_all_permission_grants_every_command_including_help_and_mods(self):
        router = self.world.commands
        for command in router.commands.values():
            with self.subTest(command=command.name):
                self.assertTrue(router.can("admin", command.permission))
        reply = AsyncMock()
        await router.handle("admin", "", "%help", reply=reply)
        self.assertIn("%admin_only", reply.await_args.args[0])
        self.assertIn("%reload", reply.await_args.args[0])
        await router.handle("admin", "", "%admin_only test", reply=reply)
        reply.assert_awaited_with("web:test")
        reply.reset_mock()
        await router.handle("reader", "", "%admin_only test", reply=reply)
        reply.assert_not_awaited()

    async def test_former_all_commands_have_individual_permissions(self):
        router = self.world.commands
        for name in ("help", "voice", "speak_speed", "privacy", "group_privacy", "reload"):
            with self.subTest(command=name):
                self.assertEqual(router.commands[name].permission, name)
                self.users["single"] = {"permissions": [name]}
                self.assertTrue(router.can("single", name))
                self.assertFalse(router.can("single", "all"))

    async def test_malformed_permissions_do_not_grant_access(self):
        router = self.world.commands
        for permissions in ("all", "small", {"all": True}, True, ["all", None], ["help", 1]):
            self.users["malformed"] = {"permissions": permissions}
            for required in ("help", "all", "inspect"):
                with self.subTest(permissions=permissions, required=required):
                    self.assertFalse(router.can("malformed", required))
