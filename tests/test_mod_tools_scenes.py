"""用可复制的示例 mod 验证工具、场景和 Session 的完整扩展路径。"""
import asyncio
import json
from pathlib import Path
import shutil
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock

from config import ConfigError, ROOT
from world.config import WorldConfig
from world.engine import World
from world.jobs import Job
from world.mods import ModRegistry
from world.stack import Control
from world.tools import Toolbox


class TestModToolsScenes(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.mod_root = self.root / "mod"
        self.sample_dir = self.mod_root / "sample"
        shutil.copytree(ROOT / "examples/mod_sample", self.sample_dir)
        cfg = WorldConfig(self.root / "brain", self.root / "room", self.root / "image",
                          self.root / "audio", "", "", "", prompts_dir=ROOT / "prompts")
        self.world = World(cfg, mod_root=self.mod_root)
        self.addAsyncCleanup(self.world.close)
        self.module = self.world.mods.mods["sample"]

    def toolbox(self, scene="sample_review"):
        toolbox = Toolbox(self.world.state, self.world.room, self.world.memory, self.world.relations,
                          ctx={"scene": scene})
        toolbox.mods = self.world.mods
        toolbox.control = Control()
        return toolbox

    def names(self, scene):
        return {row["function"]["name"] for row in self.world._schemas(scene)}

    async def test_multiple_scene_names_are_independent_of_mod_name(self):
        self.assertIs(self.world.mods.job_spec("sample_review"), self.module.build_review)
        self.assertIs(self.world.mods.job_spec("sample_summary"), self.module.build_summary)
        self.assertIsNone(self.world.mods.job_spec("sample"))
        self.assertTrue(self.world.mods.scene_flags("sample_review")["skip_relationship"])
        flags = self.world.mods.scene_flags("sample_review")
        flags.clear()
        self.assertTrue(self.world.mods.scene_flags("sample_review")["skip_relationship"])
        self.assertEqual(self.world.mods.scene_for_conversation("sample:console"), "sample_review")

    async def test_schema_visibility_and_direct_calls_use_same_scene_gate(self):
        self.assertIn("sample_count", self.names("sample_review"))
        self.assertNotIn("sample_count", self.names("sample_summary"))
        self.assertIn("sample_status", self.names("sample_summary"))
        self.assertIn("sample_status", self.names("effect"))
        toolbox = self.toolbox("sample_summary")
        result = await toolbox.execute("sample_count", {"text": "a b"})
        self.assertIn("不可用", result)
        self.assertIn("sample_count", toolbox.log[-1])

    async def test_sync_and_async_handlers_share_context_and_return_json(self):
        toolbox = self.toolbox()
        count = json.loads(await toolbox.execute("sample_count", {"text": "a b"}))
        status = json.loads(await toolbox.execute("sample_status", {}))
        self.assertEqual(count["words"], 2)
        self.assertEqual(status, {"scene": "sample_review", "has_session": False})
        self.assertEqual(len(toolbox.log), 2)

    async def test_invalid_arguments_never_call_handler(self):
        toolbox = self.toolbox()
        session = self.world.create_session(Job("sample_task"), SimpleNamespace(world=self.world))
        toolbox.control = session.control
        for args in ({}, {"text": 1}, {"text": "a", "extra": 2}, [], "text"):
            with self.subTest(args=args):
                self.assertIn("参数无效", await toolbox.execute("sample_count", args))
        self.assertEqual(session.mod_state["sample"]["count_calls"], 0)

    async def test_dynamic_activation_hides_and_blocks_registered_tools(self):
        toolbox = self.toolbox()
        self.module.ACTIVE = False
        self.assertNotIn("sample_count", self.names("sample_review"))
        self.assertIn("不可用", await toolbox.execute("sample_count", {"text": "a"}))
        self.module.ACTIVE = True
        self.assertIn("sample_count", self.names("sample_review"))
        def broken():
            raise RuntimeError("activation failed")
        self.module.is_active = broken
        with self.assertLogs("world.mod", level="ERROR"):
            self.assertIn("不可用", await toolbox.execute("sample_status", {}))

    async def test_tool_schema_copies_do_not_modify_registered_validation(self):
        schemas = self.world._schemas("sample_review")
        tool = next(row["function"] for row in schemas if row["function"]["name"] == "sample_count")
        tool["parameters"]["required"].clear()
        self.assertIn("参数无效", await self.toolbox().execute("sample_count", {}))

    async def test_handler_cannot_modify_arguments_used_for_tool_logging(self):
        def handler(ctx, args):
            args["nested"]["value"] = object()
            return "ok"
        self.world.mods.tools.register("sample", "sample_mutate", {
            "description": "参数副本", "parameters": {"type": "object"}, "handler": handler})
        original = {"nested": {"value": "原始输入"}}
        toolbox = self.toolbox()
        self.assertEqual(await toolbox.execute("sample_mutate", original), "ok")
        self.assertEqual(original, {"nested": {"value": "原始输入"}})
        self.assertIn("原始输入", toolbox.log[-1])

    async def test_mod_tool_templates_reload_atomically_without_core_tool_json(self):
        path = self.sample_dir / "prompts/tools/count.md"
        path.write_text("人工修改后的工具说明 [[var:name]]", encoding="utf-8")
        manifest = self.sample_dir / "prompts/manifest.json"
        data = json.loads(manifest.read_text(encoding="utf-8"))
        data["tools/count.md"] = ["name"]
        manifest.write_text(json.dumps(data), encoding="utf-8")
        self.world.reload_persona()
        descriptions = [row["function"]["description"] for row in self.world._schemas("sample_review")]
        self.assertIn("人工修改后的工具说明 " + self.world.display_name(), descriptions)
        old_store = self.world.cfg._prompts
        path.write_text("缺少参数 [[var:other]]", encoding="utf-8")
        data["tools/count.md"] = ["other"]
        manifest.write_text(json.dumps(data), encoding="utf-8")
        with self.assertRaises(ConfigError):
            self.world.reload_persona()
        self.assertIs(self.world.cfg._prompts, old_store)

    async def test_session_handler_scene_builder_and_llm_tool_end_to_end(self):
        job = Job("sample_task", {"text": "请统计 a b"})
        session = self.world.create_session(job, SimpleNamespace(world=self.world), job_id="sample-j1")
        self.world.llm.turn = AsyncMock(side_effect=[
            {"tool_calls": [{"id": "call-1", "type": "function", "function": {
                "name": "sample_count", "arguments": '{"text":"a b"}'}}]},
            {"content": "完成", "tool_calls": []},
        ])
        result = await session.run()
        self.assertEqual(result["tools"], 1)
        self.assertEqual(session.mod_state["sample"]["count_calls"], 1)
        self.assertEqual(session.scene, "sample_review")
        self.assertTrue(any(row.get("role") == "tool" and '"words": 2' in row["content"]
                            for row in session.messages))
        sent_tools = self.world.llm.turn.call_args_list[0].kwargs["tools"]
        self.assertIn("sample_count", {row["function"]["name"] for row in sent_tools})

    async def test_second_scene_runs_through_same_session_kind(self):
        self.world.llm.turn = AsyncMock(return_value={"content": "摘要", "tool_calls": []})
        session = self.world.create_session(Job("sample_task", {"summary": True}), SimpleNamespace(world=self.world))
        await session.run()
        self.assertEqual(session.scene, "sample_summary")
        tools = self.world.llm.turn.call_args.kwargs["tools"]
        self.assertNotIn("sample_count", {row["function"]["name"] for row in tools})

    async def test_mod_handler_errors_are_reported_and_cancellation_propagates(self):
        toolbox = self.toolbox()
        def fail(ctx, args):
            raise ValueError("具体失败原因")
        self.world.mods.tools.register("sample", "sample_fail", {
            "description": "失败示例", "parameters": {"type": "object"}, "handler": fail})
        with self.assertLogs("world.tool", level="ERROR"):
            output = await toolbox.execute("sample_fail", {})
        self.assertIn("具体失败原因", output)
        self.assertEqual(len(toolbox.log), 1)
        async def cancel(ctx, args):
            raise asyncio.CancelledError()
        self.world.mods.tools.register("sample", "sample_cancel", {
            "description": "取消示例", "parameters": {"type": "object"}, "handler": cancel})
        with self.assertRaises(asyncio.CancelledError):
            await toolbox.execute("sample_cancel", {})

    async def test_local_schema_refs_work_and_remote_refs_do_not_fetch(self):
        toolbox = self.toolbox()
        spec = {"description": "引用示例", "handler": lambda ctx, args: "ok", "parameters": {
            "type": "object", "$defs": {"count": {"type": "integer", "minimum": 1}},
            "properties": {"count": {"$ref": "#/$defs/count"}}, "required": ["count"]}}
        self.world.mods.tools.register("sample", "sample_ref", spec)
        self.assertEqual(await toolbox.execute("sample_ref", {"count": 1}), "ok")
        self.assertIn("参数无效", await toolbox.execute("sample_ref", {"count": 0}))
        spec["parameters"]["properties"]["count"] = {"$ref": "https://invalid.local/schema"}
        self.world.mods.tools.register("sample", "sample_remote", spec)
        with self.assertLogs("world.tool", level="ERROR"):
            self.assertIn("schema 无法校验", await toolbox.execute("sample_remote", {"count": 1}))


class TestModDeclarationValidation(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)

    def write_mod(self, name, body, enabled=True):
        directory = self.root / name
        directory.mkdir()
        (directory / "mod.py").write_text(body, encoding="utf-8")
        (directory / "mod.json").write_text(json.dumps({"enabled": enabled}), encoding="utf-8")

    def registry(self):
        registry = ModRegistry(self.root, None)
        registry.load()
        return registry

    def test_duplicate_tools_scenes_and_flags_keep_first_owner(self):
        for name in ("a", "b"):
            self.write_mod(name, f"""
def builder(world, payload): return '{name}'
JOB_SPECS = {{'shared_scene': builder}}
SCENE_FLAGS = {{'shared_scene': {{'owner': '{name}'}}}}
TOOLS = {{'shared_tool': {{'description': 'desc', 'parameters': {{'type': 'object'}}, 'handler': builder}}}}
""")
        with self.assertLogs("world.mod", level="ERROR"):
            registry = self.registry()
        self.assertEqual(registry.job_spec("shared_scene")(None, None), "a")
        self.assertEqual(registry.scene_flags("shared_scene"), {"owner": "a"})
        self.assertEqual(registry.tools.get("shared_tool").owner, "a")

    def test_disabled_mods_do_not_register_extensions(self):
        self.write_mod("disabled", "JOB_SPECS={'hidden': lambda w,p: None}\nTOOLS={'hidden': {}}", enabled=False)
        registry = self.registry()
        self.assertIsNone(registry.job_spec("hidden"))
        self.assertIsNone(registry.tools.get("hidden"))

    def test_invalid_schemas_and_reserved_names_do_not_break_valid_entries(self):
        self.write_mod("sample", """
def handler(ctx, args): return 'ok'
base = {'description': 'desc', 'parameters': {'type': 'object'}, 'handler': handler}
TOOLS = {name: dict(base) for name in ('send_message', 'say', 'item_move', 'valid')}
TOOLS['bad_schema'] = dict(base, parameters={'type':'object','properties':{'x':{'type':'unknown'}}})
TOOLS['bad_scope'] = dict(base, scenes='c2c')
TOOLS['bad_handler'] = dict(base, handler=None)
TOOLS['scope_typo'] = dict(base, scene=['c2c'])
JOB_SPECS = {'bad': 1, 'valid_scene': lambda w,p: {}}
""")
        with self.assertLogs("world.mod", level="ERROR"):
            registry = self.registry()
        self.assertEqual([tool.name for tool in registry.tools.values()], ["valid"])
        self.assertIsNotNone(registry.job_spec("valid_scene"))
        self.assertIsNone(registry.job_spec("bad"))

    def test_duplicate_mod_name_does_not_replace_first_module(self):
        self.write_mod("a", "NAME='same'\nJOB_SPECS={'first':lambda w,p:1}")
        self.write_mod("b", "NAME='same'\nJOB_SPECS={'second':lambda w,p:2}")
        with self.assertLogs("world.mod", level="ERROR"):
            registry = self.registry()
        self.assertIsNotNone(registry.job_spec("first"))
        self.assertIsNone(registry.job_spec("second"))
