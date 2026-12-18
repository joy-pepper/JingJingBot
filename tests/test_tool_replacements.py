"""显式工具替换的 schema/分派一致性、冲突、场景继承与原实现调用。"""
import json
from pathlib import Path
import shutil
import tempfile
import unittest
from unittest.mock import patch

from config import ROOT
from world.config import WorldConfig
from world.engine import World
from world.tools import Toolbox, make_tool_registry
from world.trace import null_trace


class ReplacementTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        temp=tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root=Path(temp.name)
        self.root=root
        mods=root/'mods'
        directory=mods/'sample'
        directory.mkdir(parents=True)
        (directory/'mod.py').write_text('''
ACTIVE=True
def is_active(): return ACTIVE
async def replace(ctx,args):
    args['text']='优化：'+args['text']
    return await ctx.call_original_tool(args)
TOOL_REPLACEMENTS={'send_message':{'description':'测试替换说明','parameters':{'type':'object','properties':{'text':{'type':'string'},'who':{'type':'string'}},'required':['text'],'additionalProperties':False},'handler':replace,'scenes':['group']}}
''',encoding='utf-8')
        self.world=World(WorldConfig(root/'brain',root/'room',root/'image',root/'audio','','',''),
                         mod_root=mods,trace=null_trace())
        self.addAsyncCleanup(self.world.close)

    def toolbox(self,scene='group'):
        tb=Toolbox(self.world.state,self.world.room,self.world.memory,self.world.relations,
                   ctx={'scene':scene,'reply_to':'test:room'})
        tb.mods=self.world.mods
        return tb

    async def test_single_schema_original_called_once_and_no_recursive_logging(self):
        schemas=[r['function'] for r in self.world._schemas('group') if r['function']['name']=='send_message']
        self.assertEqual(len(schemas),1)
        self.assertEqual(schemas[0]['description'],'测试替换说明')
        tb=self.toolbox()
        await tb.execute('send_message',{'text':'原文'})
        self.assertEqual(tb.outbox,[('test:room','优化：原文')])
        self.assertEqual(len(tb.log),1)

    async def test_disable_and_other_scene_restore_builtin_schema_and_execution(self):
        for disabled,scene in ((False,'c2c'),(True,'group')):
            self.world.mods.mods['sample'].ACTIVE=not disabled
            schema=next(r['function'] for r in self.world._schemas(scene) if r['function']['name']=='send_message')
            self.assertNotEqual(schema['description'],'测试替换说明')
            tb=self.toolbox(scene)
            await tb.execute('send_message',{'text':'原文'})
            self.assertEqual(tb.outbox,[('test:room','原文')])

    async def test_invalid_arguments_do_not_call_original(self):
        tb=self.toolbox()
        self.assertIn('参数无效',await tb.execute('send_message',{'text':1}))
        self.assertEqual(tb.outbox,[])

    async def test_replacement_cannot_expose_effect_only_tool_in_normal_scene(self):
        self.world.mods.tools.register('sample','add_buff',{'description':'效果替换',
            'parameters':{'type':'object'},'handler':lambda *args:'should not run'},replace=True)
        self.assertNotIn('add_buff',{r['function']['name'] for r in self.world._schemas('group')})
        self.assertIn('未执行',await self.toolbox().execute('add_buff',{}))
        self.assertEqual(await self.toolbox('effect').execute('add_buff',{}),'should not run')

    def test_explicit_export_required_unknown_target_and_duplicate_rejected(self):
        registry=make_tool_registry()
        spec={'description':'说明','parameters':{'type':'object'},'handler':lambda *args:'ok'}
        with self.assertRaises(ValueError):registry.register('a','send_message',spec)
        with self.assertRaises(ValueError):registry.register('a','say',spec,replace=True)
        with self.assertRaises(ValueError):registry.register('a','say_to',spec,replace=True)
        with self.assertRaises(ValueError):registry.register('a','unknown',spec,replace=True)
        registry.register('a','send_message',spec,replace=True)
        with self.assertRaises(ValueError):registry.register('b','send_message',spec,replace=True)

    async def test_normal_mod_tool_has_no_original_implementation(self):
        async def handler(ctx,args):return await ctx.call_original_tool(args)
        self.world.mods.tools.register('sample','ordinary',{'description':'普通工具',
            'parameters':{'type':'object'},'handler':handler})
        with self.assertLogs('world.tool',level='ERROR'):
            self.assertIn('执行失败',await self.toolbox().execute('ordinary',{}))

    async def test_registered_builtin_can_be_replaced_and_called_as_original(self):
        async def replace(ctx, args):
            return "替换：" + await ctx.call_original_tool({"query": args["lookup"]})

        registry = self.world.mods.tools
        original = registry.get("who_is", original=True)
        registry.register("sample", "who_is", {
            "description": "新版用户查询",
            "parameters": {"type": "object", "properties": {"lookup": {"type": "string"}},
                           "required": ["lookup"]},
            "scenes": ["group"],
            "handler": replace,
        }, replace=True)
        self.assertIs(registry.get("who_is", original=True), original)
        group = [row["function"] for row in self.world._schemas("group") if row["function"]["name"] == "who_is"]
        c2c = [row["function"] for row in self.world._schemas("c2c") if row["function"]["name"] == "who_is"]
        self.assertEqual(len(group), 1)
        self.assertEqual(len(c2c), 1)
        self.assertIn("lookup", group[0]["parameters"]["properties"])
        self.assertIn("query", c2c[0]["parameters"]["properties"])

        toolbox = self.toolbox()
        with patch.object(toolbox, "_who_is", return_value="原始档案") as handler:
            self.assertEqual(await toolbox.execute("who_is", {"lookup": "爸爸"}), "替换：原始档案")
            self.assertIn("参数无效", await toolbox.execute("who_is", {"lookup": True}))
            handler.assert_called_once_with("爸爸")
        self.assertEqual(len(toolbox.log), 2)

        self.world.mods.mods["sample"].ACTIVE = False
        with patch.object(toolbox, "_who_is", return_value="原始档案") as handler:
            self.assertEqual(await toolbox.execute("who_is", {"query": "爸爸"}), "原始档案")
            handler.assert_called_once_with("爸爸")

    async def test_hidden_legacy_message_names_preserve_execution(self):
        exposed = {row["function"]["name"] for row in self.world._schemas("group")}
        self.assertFalse(exposed & {"say", "say_to"})
        toolbox = self.toolbox()
        self.assertIn("已排队", await toolbox.execute("say", {"text": "旧版发言"}))
        self.assertEqual(toolbox.outbox[0][:2], ("test:room", "旧版发言"))
        with patch.object(toolbox, "_outbound_target", return_value="test:other") as target:
            self.assertEqual(await toolbox.execute("say_to", {"who": "某人", "text": "旧版指定发言"}), "说了")
            target.assert_called_once_with("某人")
        self.assertEqual(toolbox.outbox[1], ("test:other", "旧版指定发言"))

    def test_effect_keeps_original_tool_visibility(self):
        normal = {row["function"]["name"] for row in self.world._schemas("c2c")}
        effect = {row["function"]["name"] for row in self.world._schemas("effect")}
        self.assertEqual(effect - normal, {"item_spawn", "add_buff"})
        self.assertEqual(normal - effect, {"item_move", "item_rename"})
