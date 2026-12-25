"""验证当前角色平铺的persona设定、提示词原子重载和模组自有提示词。"""
import json
from pathlib import Path
import shutil
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock

from config import ConfigError, ROOT
from world.config import WorldConfig
from world.engine import World
from world.persona import EXAMPLE_CARD
from world.prompt_store import PromptStore
from world.prompts_view import sections


class ShippedPromptTests(unittest.TestCase):
    def test_game_scene_prompt_passes_startup_validation(self):
        store = PromptStore(ROOT / "prompts", {"game": ROOT / "mod/game/prompts"})
        self.assertIn('item_use("游戏机"', store.render("mods/game/scene.md"))


class PlaceholderSyntaxTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)

    def store(self, text, variables=()):
        (self.root / "manifest.json").write_text(
            json.dumps({"sample.md": list(variables)}), encoding="utf-8")
        (self.root / "sample.md").write_text(text, encoding="utf-8")
        return PromptStore(self.root)

    def test_compact_nested_json_and_arrays_are_literal_next_to_placeholder(self):
        example = '{"input":{"op":"play","data":{"cards":[[1,2],[3,4]]}}}'
        store = self.store("角色：[[var:name]]\n" + example, ["name"])
        self.assertEqual(store.render("sample.md", name="鲸鲸"), "角色：鲸鲸\n" + example)

    def test_literal_braces_and_old_syntax_are_not_template_delimiters(self):
        text = '{{"data":{"value":1}}}\n[[[1,2]]]\n{"example":"{{name}}"}'
        store = self.store(text)
        self.assertEqual(store.render("sample.md"), text)

    def test_malformed_reserved_markers_still_fail_validation(self):
        for marker in ("[[var:name]", "[[var:]]", "[[var:bad name]]", "[[var:9name]]"):
            with self.subTest(marker=marker):
                with self.assertRaisesRegex(ConfigError, "无效占位符"):
                    self.store(marker)

    def test_missing_declared_and_unexpected_variables_still_fail(self):
        with self.assertRaisesRegex(ConfigError, "占位符"):
            self.store("没有变量", ["name"])
        with self.assertRaisesRegex(ConfigError, "占位符"):
            self.store("[[var:other]]", ["name"])
        with self.assertRaisesRegex(ConfigError, "占位符"):
            self.store("{{name}}", ["name"])

    def test_render_missing_values_reports_parameter_and_source(self):
        store = self.store("[[var:name]]", ["name"])
        with self.assertRaises(ConfigError) as raised:
            store.render("sample.md")
        self.assertIn("sample.md", str(raised.exception))
        self.assertIn("name", str(raised.exception))

    def test_inserted_json_and_markers_are_not_expanded_again(self):
        value = '{"data":{"value":"[[var:other]]"}}'
        store = self.store("[[var:name]]", ["name"])
        self.assertEqual(store.render("sample.md", name=value), value)


class PromptConfigurationTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.prompts = self.root / "prompts"
        shutil.copytree(ROOT / "prompts", self.prompts)
        self.mods = self.root / "mod"
        defaults = self.mods / "sample/prompts"
        defaults.mkdir(parents=True)
        (defaults.parent / "mod.py").write_text(
            "NAME='sample'\n"
            "PROMPT_SECTIONS=[{'scene':'c2c','file':'scene.md'}]\n"
            "TOOL_NOTES={'send_message':{'file':'tool.md'}}\n", encoding="utf-8")
        self.save_json(defaults / "manifest.json", {"scene.md": ["name"], "tool.md": []})
        (defaults / "scene.md").write_text("默认模组提示 [[var:name]]", encoding="utf-8")
        (defaults / "tool.md").write_text("模组的发送说明", encoding="utf-8")
        self.cfg = WorldConfig(
            self.root / "brain", self.root / "room", self.root / "image",
            self.root / "audio", "", "", "", prompts_dir=self.prompts)
        self.world = World(self.cfg, mod_root=self.mods)
        self.addAsyncCleanup(self.world.close)

    def save_json(self, path, data):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")

    async def test_reloads_flat_persona_and_keeps_current_snapshot_after_failure(self):
        current = self.world.persona
        old_store = self.cfg._prompts
        target = self.cfg.persona_dir
        data = json.loads((target / "persona.json").read_text(encoding="utf-8"))
        data["name"] = "另一个角色"
        self.save_json(target / "persona.json", data)
        (target / "behavior.md").write_text("行为策略 B", encoding="utf-8")
        (target / "interaction.md").write_text("聊天策略 B", encoding="utf-8")
        self.world.reload_persona()
        self.assertEqual(self.world.persona["name"], "另一个角色")
        self.assertEqual(self.world.persona["_behavior"], "行为策略 B")
        self.assertEqual(self.world.persona["_interaction"], "聊天策略 B")
        self.assertEqual(self.cfg.persona_file, target / "persona.json")
        self.assertIsNot(self.world.persona, current)
        self.assertIsNot(self.cfg._prompts, old_store)
        valid_card, valid_store = self.world.persona, self.cfg._prompts
        (self.prompts / "core.md").write_text("缺少轮次占位符", encoding="utf-8")
        with self.assertRaises(ConfigError):
            self.world.reload_persona()
        self.assertIs(self.world.persona, valid_card)
        self.assertIs(self.cfg._prompts, valid_store)

    async def test_invalid_card_and_tool_json_fail_without_replacing_state(self):
        card = self.world.persona
        path = self.cfg.persona_file
        path.write_text("{", encoding="utf-8")
        with self.assertRaises(ConfigError):
            self.world.reload_persona()
        self.assertIs(self.world.persona, card)
        shutil.copyfile(EXAMPLE_CARD / "persona.json", path)
        self.save_json(self.prompts / "tools.json", {})
        with self.assertRaises(ConfigError):
            self.world.reload_persona()
        self.assertIs(self.world.persona, card)

    async def test_speech_style_accepts_text_or_list_and_renders_like_background(self):
        path = self.cfg.persona_file
        data = json.loads(path.read_text(encoding="utf-8"))
        for value, expected in (
                ("自然、随意", "说话方式：自然、随意"),
                ([" 自然、随意 ", "", "认真时清晰直接"], "说话方式：\n- 自然、随意\n- 认真时清晰直接"),
                (["简短接话"], "说话方式：简短接话"),
                ([], None), (None, None)):
            with self.subTest(value=value):
                data["speech_style"] = value
                data["background"] = ["第一段背景", "第二段背景"]
                self.save_json(path, data)
                self.world.reload_persona()
                self.assertEqual(self.world.persona["speech_style"], value)
                preview = {row["key"]: row["text"] for row in sections(self.world)}
                for scene in ("core", "c2c", "dialogue"):
                    if expected:
                        self.assertIn(expected, preview[scene])
                    else:
                        self.assertNotIn("说话方式：", preview[scene])
                    self.assertIn("背景：\n- 第一段背景\n- 第二段背景", preview[scene])
                    self.assertNotIn("说话方式：[", preview[scene])

    async def test_invalid_speech_style_keeps_loaded_persona_and_prompt_snapshot(self):
        path = self.cfg.persona_file
        data = json.loads(path.read_text(encoding="utf-8"))
        card, store = self.world.persona, self.cfg._prompts
        for value in (123, True, {}, ["正确文本", 123], [["嵌套列表"]]):
            with self.subTest(value=value):
                data["speech_style"] = value
                self.save_json(path, data)
                with self.assertRaisesRegex(ConfigError, "speech_style 必须是文本或文本列表"):
                    self.world.reload_persona()
                self.assertIs(self.world.persona, card)
                self.assertIs(self.cfg._prompts, store)

    async def test_traits_keep_markdown_items_in_all_scene_previews_and_persona_command(self):
        path = self.cfg.persona_file
        data = json.loads(path.read_text(encoding="utf-8"))
        self.world.relations.owner = "owner"
        self.world.relations.touch("owner", "爸爸")
        for traits, expected in ((["**慢热**"], "性格：\n- **慢热**"),
                                 (["温柔", "认真时\n会坚持自己的想法"], "性格：\n- 温柔\n- 认真时\n  会坚持自己的想法"),
                                 ([], None)):
            with self.subTest(traits=traits):
                data["traits"] = traits
                self.save_json(path, data)
                self.world.reload_persona()
                preview = {row["key"]: row["text"] for row in sections(self.world)}
                for scene in ("core", "c2c", "dialogue", "group", "group_followup"):
                    if scene not in preview:
                        continue
                    if expected:
                        self.assertIn(expected, preview[scene])
                    else:
                        self.assertNotIn("性格：", preview[scene])
                reply = AsyncMock()
                await self.world.commands.handle("owner", "爸爸", "%persona", reply=reply)
                body = reply.await_args.args[0]
                if expected:
                    self.assertIn(expected, body)
                    self.assertNotIn("、".join(traits) + "。", body)
                else:
                    self.assertEqual(body, "人格：" + self.world.display_name())

    async def test_sparse_persona_does_not_inherit_defaults_or_render_empty_fields(self):
        path = self.cfg.persona_file
        for data in ({}, {"name": " \t", "age": None, "identity": " ", "background": [" "],
                          "traits": None, "boundaries": [], "trust": {"gain": [""]},
                          "relationship_style": None, "live": None}):
            with self.subTest(data=data):
                self.save_json(path, data)
                self.world.reload_persona()
                self.assertEqual(self.world.display_name(), "<|未知|>")
                self.assertEqual(json.loads(path.read_text(encoding="utf-8")), data)
                self.assertNotIn("opening", self.world.persona)
                core = next(row["text"] for row in sections(self.world) if row["key"] == "core")
                self.assertIn("名字：<|未知|>", core)
                for label in ("年龄", "身份", "年级", "背景", "性格", "底线", "说话方式", "会让我更信他"):
                    self.assertNotIn("\n" + label + "：", core)

    async def test_legacy_identity_grade_and_explicit_age(self):
        for data, expected in (({"age": 19, "grade": "AI 少女"}, "\n身份：AI 少女"),
                               ({"grade": "初二"}, "\n年级：初二"),
                               ({"grade": "AI 少女", "identity": ""}, "")):
            with self.subTest(data=data):
                self.save_json(self.cfg.persona_file, data)
                self.world.reload_persona()
                core = next(row["text"] for row in sections(self.world) if row["key"] == "core")
                if expected:
                    self.assertIn(expected, core)
                if "age" in data:
                    self.assertIn("\n年龄：19", core)
                if "identity" in data or data["grade"] == "初二":
                    self.assertNotIn("\n身份：", core)

    async def test_other_persona_fields_keep_their_existing_type_requirements(self):
        path = self.cfg.persona_file
        data = json.loads(path.read_text(encoding="utf-8"))
        for field, value in (("name", ["名字"]), ("traits", "温和"), ("boundaries", [False]),
                             ("trust", {"gain": "记得小事"})):
            with self.subTest(field=field):
                self.save_json(path, dict(data, **{field: value}))
                with self.assertRaises(ConfigError):
                    self.world.reload_persona()

    async def test_mod_prompt_files_and_tools_use_the_same_snapshot(self):
        self.assertIn("默认模组提示", "\n".join(self.world.mod_prompt_sections("c2c")))
        source = self.mods / "sample/prompts/scene.md"
        source.write_text("人工修改 [[var:name]]", encoding="utf-8")
        self.world.reload_persona()
        self.assertIn("人工修改", "\n".join(self.world.mod_prompt_sections("c2c")))
        schemas = self.world._schemas("c2c")
        send = next(row["function"] for row in schemas if row["function"]["name"] == "send_message")
        self.assertEqual(send["description"], "模组的发送说明")
        self.world._schemas("effect")
        preview = sections(self.world)
        self.assertTrue(any(row["key"] == "source:mods/sample/scene.md" for row in preview))
        self.assertTrue(all(row.get("sources") for row in preview))
        self.assertTrue(any(str(self.cfg.persona_file) in row["sources"] for row in preview))

    async def test_top_prompts_use_scene_order_and_shared_template_snapshot(self):
        module = self.world.mods.mods["sample"]
        module.GLOBAL_SECTIONS = [{"text": "全局顶部", "position": "top"}]
        module.PROMPT_SECTIONS = [
            {"scene": "c2c", "file": "scene.md", "position": "top"},
            {"scene": "group_followup", "text": "群跟进顶部", "position": "top"},
            {"scene": "sample_review", "text": "模组场景顶部", "position": "top"},
            {"text": "普通模组正文"},
        ]
        module.prompt_prefix = lambda scene: "动态顶部" if scene == "c2c" else ""
        module.JOB_SPECS = {"sample_job": lambda world, payload: None}
        module.SCENE_FLAGS = {"sample_flags": {}}
        self.world.mods.mods["second"] = SimpleNamespace(
            GLOBAL_SECTIONS=[{"text": "第二模组顶部", "position": "top"}])
        self.world.mods._register_extensions()
        self.world.reload_persona()
        self.assertEqual(self.world.mod_prompt_sections("c2c"), ["普通模组正文"])
        preview = {row["key"]: row["text"] for row in sections(self.world)}
        private = preview["c2c"]
        ordered = ["动态顶部", "全局顶部", "默认模组提示", "第二模组顶部", "【人设】", "普通模组正文"]
        self.assertEqual([private.index(text) for text in ordered],
                         sorted(private.index(text) for text in ordered))
        self.assertTrue(all(private.count(text) == 1 for text in ordered))
        self.assertIn("第二模组顶部", preview["group"])
        self.assertNotIn("默认模组提示", preview["group"])
        self.assertNotIn("动态顶部", preview["group"])
        self.assertLess(preview["group_followup"].index("群跟进顶部"), preview["group_followup"].index("【人设】"))
        self.assertNotIn("群跟进顶部", preview["group"])
        self.assertLess(preview["sample_review"].index("模组场景顶部"), preview["sample_review"].index("【人设】"))
        self.assertIn("sample_job", preview)
        self.assertIn("sample_flags", preview)
        self.assertNotIn("全局顶部", preview["hourly"])

        (self.mods / "sample/prompts/scene.md").write_text("重载后的顶部 [[var:name]]", encoding="utf-8")
        self.world.reload_persona()
        preview = next(row["text"] for row in sections(self.world) if row["key"] == "c2c")
        self.assertIn("重载后的顶部", preview)
        self.assertNotIn("默认模组提示", preview)
        module.is_active = lambda: False
        self.assertEqual([row["content"] for row in self.world.mod_prompt_prefixes("c2c")],
                         ["动态顶部", "第二模组顶部"])

    async def test_invalid_prompt_position_fails_snapshot_validation(self):
        old_store = self.cfg._prompts
        self.world.mods.mods["sample"].PROMPT_SECTIONS[0]["position"] = "unknown"
        with self.assertRaisesRegex(ConfigError, "position"):
            self.world.reload_persona()
        self.assertIs(self.cfg._prompts, old_store)

    async def test_reload_command_reports_error_and_preserves_loaded_card(self):
        self.world.relations.owner = "owner"
        self.world.relations.touch("owner", "爸爸")
        reply = AsyncMock()
        (self.cfg.persona_dir / "behavior.md").unlink()
        card = self.world.persona
        await self.world.commands.handle("owner", "爸爸", "%persona reload", reply=reply)
        self.assertIn("重载失败", reply.await_args.args[0])
        self.assertIs(self.world.persona, card)

    async def test_reload_command_rejects_card_switch_argument(self):
        self.world.relations.owner = "owner"
        self.world.relations.touch("owner", "爸爸")
        reply = AsyncMock()
        card = self.world.persona
        await self.world.commands.handle("owner", "爸爸", "%persona reload another", reply=reply)
        self.assertIn("不再支持切换人物卡", reply.await_args.args[0])
        self.assertIs(self.world.persona, card)

    async def test_two_brain_roots_have_independent_persona_memory_and_room(self):
        other_cfg = WorldConfig(self.root / "other/brain", self.root / "other/room", self.root / "image",
                                self.root / "audio", "", "", "", prompts_dir=self.prompts)
        other = World(other_cfg, mod_root=self.root / "empty-mod")
        self.addAsyncCleanup(other.close)
        data = json.loads(other_cfg.persona_file.read_text(encoding="utf-8"))
        data["name"] = "独立角色"
        self.save_json(other_cfg.persona_file, data)
        (other_cfg.persona_dir / "behavior.md").write_text("独立行为",encoding="utf-8")
        other.reload_persona()
        self.assertEqual(other.persona["name"], "独立角色")
        self.assertNotEqual(self.world.persona["name"], other.persona["name"])
        self.assertNotEqual(self.world.room.root, other.room.root)
        other.memory.remember("只属于第二角色的记忆")
        self.assertFalse(self.world.memory.mid_hot())
        self.assertTrue(other_cfg.persona_dir.is_dir())
        self.assertFalse((other_cfg.persona_dir / "whale").exists())
