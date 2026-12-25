"""验证真实物品模板经过命令入口创建、使用和隔离状态。"""
import json
from pathlib import Path
import shutil
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, Mock, patch

from world import items
from world.commands import CommandRouter, install_defaults
from world.imagestore import ImageStore
from world.mods import ModRegistry

ROOT = Path(__file__).resolve().parent.parent


class ItemTemplateTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.brain = self.root / "brain"
        self.brain.mkdir()
        self.room = self.root / "room"
        self.room.mkdir()
        self.mod_root = self.root / "mod"
        for name in ("flowerpot", "game"):
            target = self.mod_root / name
            target.mkdir(parents=True)
            for filename in ("mod.py", "items.json"):
                shutil.copyfile(ROOT / "mod" / name / filename, target / filename)
        shutil.copytree(ROOT / "mod/flowerpot/image", self.mod_root / "flowerpot/image")
        disabled = self.mod_root / "disabled"
        disabled.mkdir()
        (disabled / "mod.py").write_text("ACTIONS = {}", encoding="utf-8")
        (disabled / "mod.json").write_text('{"enabled": false}', encoding="utf-8")
        (disabled / "items.json").write_text('{"hidden": {"name": "不应加载"}}', encoding="utf-8")
        self.cfg = SimpleNamespace(brain_dir=self.brain)
        self.world = SimpleNamespace(
            room=SimpleNamespace(root=self.room),
            trace=Mock(),
            relations=SimpleNamespace(get=lambda user: {"permissions": ["all"]} if user == "owner" else None),
            images=ImageStore(self.root / "image"),
        )
        self.world.mods = ModRegistry(self.mod_root, self.world)
        self.world.mods.load()
        for name, directory in self.world.mods.images.items():
            self.world.images.mount(name, directory)
        self.router = CommandRouter(self.cfg, self.world)
        install_defaults(self.router)

    def save_local(self, data):
        (self.brain / "items.json").write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")

    async def command(self, args="", user="owner"):
        reply = AsyncMock()
        handled = await self.router.handle(user, "寄件人", "%mail_item_by_id " + args, reply=reply)
        self.assertTrue(handled)
        return reply.await_args.args[0] if reply.await_args else ""

    def mailbox(self):
        return sorted((self.room / "邮箱").glob("*.item"))

    def spawn_source(self, rule):
        path = self.room / "桌面" / "来源.item"
        items.save(path, {"name": "来源", "use_effect": {"spawn": rule}})
        toolbox = SimpleNamespace(world=SimpleNamespace(cfg=self.cfg, trace=self.world.trace),
                                  room=self.world.room, mods=self.world.mods, images=self.world.images,
                                  outbox=[], reply_to="")
        return path, toolbox

    async def test_fixed_spawn_embeds_item_and_preserves_its_later_effect(self):
        path, toolbox = self.spawn_source({"count": 2, "item": {
            "name": "瓶子", "id": "old", "created_at": "old", "seen": True,
            "use_effect": {"spawn": {"item": {"name": "空瓶", "uses": 0}}},
        }})
        output = await items.use(path, toolbox)
        self.assertIn("生成了「瓶子 #i", output)
        self.assertFalse(path.exists())
        bottle = path.with_name("瓶子.item")
        item = items.load(bottle)
        self.assertEqual(item["amount"], 2)
        self.assertNotEqual(item["id"], "old")
        self.assertNotEqual(item["created_at"], "old")
        self.assertFalse(item["seen"])
        empty = path.with_name("空瓶.item")
        self.assertFalse(empty.exists())
        self.assertIn("生成了「空瓶 #i", await items.use(bottle, toolbox))
        self.assertEqual(items.load(bottle)["amount"], 1)
        self.assertEqual(items.load(empty)["uses"], 0)

    async def test_fixed_spawn_mails_mod_template_with_receipt(self):
        path, toolbox = self.spawn_source({"template_id": "flowerpot:seed",
                                          "destination": "mailbox", "count": 2})
        output = await items.use(path, toolbox)
        self.assertEqual(output.count("寄送了「花盆 #i"), 2)
        self.assertFalse(path.exists())
        created = [items.load(p) for p in self.mailbox()]
        self.assertEqual(len({item["id"] for item in created}), 2)
        self.assertTrue(all(item["extraData"]["waterings"] == 0 for item in created))
        self.assertTrue(all(item["from"].startswith("来源 #i") for item in created))
        ledger = (self.room / "邮箱" / "物品记录（自动）.md").read_text(encoding="utf-8")
        self.assertEqual(ledger.count("预设 flowerpot:seed"), 2)

    async def test_fixed_spawn_invalid_rule_or_write_failure_does_not_consume(self):
        for rule, error in (
            ({"template_id": "missing"}, "未知物品模板"),
            ({"template_id": "missing", "item": {"name": "测试"}}, "只能填写一个"),
            ({"item": {"name": "测试", "max_stack": 1}, "count": 2}, "最多叠 1 个"),
        ):
            path, toolbox = self.spawn_source(rule)
            self.assertIn(error, await items.use(path, toolbox))
            self.assertEqual(items.load(path)["uses"], 1)
        path, toolbox = self.spawn_source({"item": {"name": "测试"}, "destination": "mailbox"})
        (self.room / "邮箱").write_text("占用目标路径", encoding="utf-8")
        self.assertIn("产物生成失败", await items.use(path, toolbox))
        self.assertEqual(items.load(path)["uses"], 1)
        (self.room / "邮箱").unlink()
        with patch.object(items, "_consume", side_effect=OSError("写入次数失败")):
            self.assertIn("产物生成失败", await items.use(path, toolbox))
        self.assertEqual(items.load(path)["uses"], 1)
        self.assertEqual(self.mailbox(), [])
        self.assertFalse((self.room / "邮箱" / "物品记录（自动）.md").exists())

    async def test_real_templates_are_listed_and_create_usable_independent_items(self):
        listing = await self.command()
        self.assertIn("flowerpot:seed — 花盆", listing)
        self.assertIn("mod/flowerpot/items.json", listing)
        self.assertIn("game:console — 游戏机", listing)
        self.assertNotIn("disabled:hidden", listing)
        self.assertIn("mailed:花盆 x2", await self.command("flowerpot:seed 2"))
        pots = self.mailbox()
        first, second = (items.load(path) for path in pots)
        self.assertNotEqual(first["id"], second["id"])
        toolbox = SimpleNamespace(
            room=self.world.room, mods=self.world.mods, images=self.world.images,
            outbox=[], reply_to="test",
        )
        output = await items.use(pots[0], toolbox)
        self.assertIn("浇了第 1 次水", output)
        self.assertEqual(items.load(pots[0])["extraData"]["waterings"], 1)
        self.assertEqual(items.load(pots[1])["extraData"]["waterings"], 0)
        output = await items.use(pots[0], toolbox)
        self.assertIn("今天已经浇过水", output)
        await self.command("flowerpot:seed")
        self.assertEqual(items.load(self.mailbox()[-1])["extraData"]["waterings"], 0)
        await self.command("game:console")
        console = next(path for path in self.mailbox() if items.load(path)["name"] == "游戏机")
        self.assertIn("游戏机", await items.use(console, toolbox, {"op": "status"}))
        self.assertTrue(console.is_file())

    async def test_local_override_recreates_instance_metadata_and_state(self):
        override = {
            "name": "自定义花盆", "uses": -1, "stackable": False,
            "use_effect": {"mod": "flowerpot", "action": "water"},
            "extraData": {"waterings": 0},
            "id": "old-id", "created_at": "2000-01-01", "seen": True, "from": "旧寄件人",
        }
        self.save_local({"flowerpot:seed": override})
        self.assertIn("自定义花盆（brain/items.json）", await self.command())
        await self.command("flowerpot:seed 2")
        created = [items.load(path) for path in self.mailbox()]
        self.assertEqual(len(created), 2)
        self.assertEqual(len({item["id"] for item in created}), 2)
        for item in created:
            self.assertNotEqual(item["id"], "old-id")
            self.assertNotEqual(item["created_at"], "2000-01-01")
            self.assertEqual(item["from"], "寄件人")
            self.assertFalse(item["seen"])
        self.assertEqual(json.loads((self.brain / "items.json").read_text(encoding="utf-8"))["flowerpot:seed"], override)

    async def test_dependency_errors_are_explained_without_creating_items(self):
        self.save_local({
            "disabled-item": {"name": "禁用", "use_effect": {"mod": "disabled", "action": "use"}},
            "missing-action": {"name": "动作缺失", "use_effect": {"mod": "flowerpot", "action": "missing"}},
            "missing-image": {"name": "图片缺失", "image": "mod:flowerpot/missing.png"},
            "bad-item": [],
        })
        for key, error in (
            ("disabled:hidden", "已禁用"), ("absent:x", "未加载"),
            ("disabled-item", "已禁用"), ("missing-action", "未注册动作"),
            ("missing-image", "图片不可用"), ("bad-item", "JSON 对象"),
            ("flowerpot:missing", "未知物品模板"),
        ):
            self.assertIn(error, await self.command(key))
        self.assertEqual(self.mailbox(), [])

    async def test_broken_template_files_do_not_hide_healthy_mods(self):
        (self.mod_root / "flowerpot/items.json").write_text("{", encoding="utf-8")
        self.assertIn("game:console", await self.command())
        self.assertIn("模板文件读取失败", await self.command("flowerpot:seed"))
        (self.brain / "items.json").write_text("[]", encoding="utf-8")
        self.assertIn("模板文件读取失败", await self.command("rice"))
        self.assertIn("mailed:游戏机", await self.command("game:console"))

    async def test_legacy_presets_and_stack_limits_remain_available(self):
        self.save_local({
            "rice": {"name": "大米饭", "stackable": False, "uses": 1},
            "coins": {"name": "币", "amount": 3, "max_stack": 4},
        })
        self.assertIn("rice — 大米饭（brain/items.json）", await self.command())
        self.assertIn("mailed:大米饭 x3", await self.command("rice 4"))
        self.assertEqual(len(self.mailbox()), 3)
        self.assertIn("最多叠 4 个", await self.command("coins 3"))
        self.assertEqual(len(self.mailbox()), 3)
        await self.command("coins 2")
        coin = next(items.load(path) for path in self.mailbox() if items.load(path)["name"] == "币")
        self.assertEqual(coin["amount"], 4)

    async def test_listing_and_mailing_keep_command_permissions(self):
        self.assertEqual(await self.command(user="stranger"), "")
        self.assertEqual(await self.command("flowerpot:seed", user="stranger"), "")
        self.assertEqual(self.mailbox(), [])
