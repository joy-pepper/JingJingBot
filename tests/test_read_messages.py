"""统一聊天查阅：默认当前会话、显式已读、群历史与角色回复、参数边界。"""
from datetime import datetime, timedelta
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from world.config import WorldConfig
from world.engine import World
from world.tools import Toolbox


class ReadMessagesTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        self.world = World(WorldConfig(root / "brain", root / "room", root / "image", root / "audio", "", "", ""),
                           mod_root=root / "mod")
        self.addAsyncCleanup(self.world.close)
        self.world.relations.touch("dad", "爸爸")
        self.at = datetime.now().astimezone()
        self.world.memory.log("msg", "爸爸的旧消息", {"conversation": "dad", "who": "爸爸"}, dt=self.at)
        self.world.memory.log("say", "角色的文字回复", {"conversation": "dad", "via": "send_message"},
                              dt=self.at + timedelta(seconds=1))

    def toolbox(self, conversation="dad"):
        world = self.world
        box = Toolbox(world.state, world.room, world.memory, world.relations,
                      ctx={"conversation": conversation})
        box.groups = world.groups
        box.mods = world.mods
        return box

    def test_schema_exposes_only_unified_tool(self):
        schemas = [entry["function"] for entry in self.world._schemas("c2c")]
        names = [schema["name"] for schema in schemas]
        self.assertNotIn("read_chat", names)
        self.assertEqual(names.count("read_messages"), 1)
        schema = next(entry for entry in schemas if entry["name"] == "read_messages")
        registered = self.world.mods.tools.get("read_messages", original=True)
        self.assertEqual(schema["parameters"], registered.parameters)
        self.assertNotIn("where", schema["parameters"].get("required", []))
        self.assertEqual(schema["parameters"]["properties"]["mark_read"]["type"], "boolean")

    async def test_current_and_named_contact_share_dated_history_without_marking_read(self):
        box = self.toolbox()
        with patch.object(self.world.relations, "mark_read") as mark:
            current = await box.execute("read_messages", {})
            named = await self.toolbox("another-conversation").execute("read_messages", {"where": "爸爸"})
            mark.assert_not_called()
        self.assertEqual(current, named)
        self.assertIn(self.at.strftime("%Y-%m-%d"), current)
        self.assertIn("爸爸：爸爸的旧消息", current)
        self.assertIn("角色：角色的文字回复", current)
        with patch.object(self.world.relations, "mark_read") as mark:
            await box.execute("read_messages", {"mark_read": True})
            mark.assert_called_once_with("dad")

    async def test_group_history_includes_unhandled_messages_and_own_reply_without_duplicates(self):
        world = self.world
        world.groups.ensure("friends", "朋友群")
        raw = world.groups.log("friends", "dad", "爸爸", "尚未处理的群消息")
        world.memory.log("msg", raw["text"], {"conversation": "group:friends", "who": "爸爸"}, dt=self.at)
        world.memory.log("say", "群里的角色回复", {"conversation": "group:friends", "via": "send_message"},
                         dt=self.at + timedelta(seconds=2))
        box = self.toolbox("group:friends")
        text = await box.execute("read_messages", {})
        self.assertEqual(text.count("尚未处理的群消息"), 1)
        self.assertIn("角色：群里的角色回复", text)
        self.assertIn("privacy：private", text)
        self.assertEqual(world.groups.get("friends")["last_read_at"], "")
        explicit = await self.toolbox("dad").execute("read_messages", {"where": "朋友群"})
        self.assertEqual(explicit, text)
        unread = await box.execute("read_messages", {"mark_read": True})
        self.assertIn("尚未处理的群消息", unread)
        self.assertNotIn("群里的角色回复", unread)
        self.assertIn(self.at.strftime("%Y-%m-%d"), unread)
        self.assertTrue(world.groups.get("friends")["last_read_at"])

    async def test_group_without_raw_log_can_read_existing_chat_history(self):
        self.world.groups.ensure("friends", "朋友群")
        self.world.memory.log("msg", "迁移后的群历史", {"conversation": "group:friends", "who": "爸爸"})
        self.assertIn("迁移后的群历史", await self.toolbox("group:friends").execute("read_messages", {}))

    async def test_limits_and_invalid_mark_read_do_not_create_unintended_side_effects(self):
        box = self.toolbox()
        with patch.object(self.world.memory, "chat_log", wraps=self.world.memory.chat_log) as read:
            await box.execute("read_messages", {"limit": 1000})
            self.assertEqual(read.call_args.kwargs["limit"], 100)
            await box.execute("read_messages", {"limit": -5})
            self.assertEqual(read.call_args.kwargs["limit"], 1)
            await box.execute("read_messages", {"limit": "invalid"})
            self.assertEqual(read.call_args.kwargs["limit"], 20)
        with patch.object(self.world.relations, "mark_read") as mark:
            result = await box.execute("read_messages", {"mark_read": "false"})
            self.assertIn("必须是", result)
            mark.assert_not_called()
        self.assertIn("请填写 where", await self.toolbox("").execute("read_messages", {}))
