"""统一上下文配置、参数来源、热重载和显示窗口的真实执行验证。"""
from copy import deepcopy
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import AsyncMock, Mock, patch
from datetime import datetime

from config import ConfigError
from world.config import WorldConfig
from world.context_config import load, resolve
from world.engine import World
from world.prompt import build_messages, build_group_followup_messages
from world.trace import null_trace


class ContextPolicyTests(unittest.TestCase):
    def test_legacy_and_nested_values_and_sources(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp)/'context.json'
            path.write_text(json.dumps({'window_tokens':32000}),encoding='utf-8')
            self.assertEqual(load(path)['window_tokens'],32000)
            raw={'defaults':{'window_tokens':48000,'generation_max_tokens':800},
                 'prompt':{'chat':{'limit':4}},
                 'scenes':{'custom_mod_scene':{'generation_max_tokens':1200,'prompt':{'chat':{'max_chars':30}}}}}
            path.write_text(json.dumps(raw),encoding='utf-8')
            settings=load(path)
            scene=resolve(settings,'custom_mod_scene')
            self.assertEqual(scene['prompt']['chat'],{'limit':4,'max_chars':30,'meaning_chars':80})
            self.assertEqual(scene['generation_max_tokens'],1200)
            self.assertEqual(scene['sources']['prompt.chat.limit'],'prompt')
            self.assertEqual(scene['sources']['prompt.chat.max_chars'],'scenes.custom_mod_scene.prompt')
            task=resolve(settings,'custom_mod_scene',{'generation_max_tokens':2000})
            self.assertEqual(task['generation_max_tokens'],2000)
            self.assertEqual(task['sources']['generation_max_tokens'],'task')

    def test_invalid_nested_configuration_fails_closed(self):
        bad=[{'defaults':[]},{'defaults':{'unknown':1}}, {'prompt':{'chat':{'limit':True}}},
             {'prompt':{'chat':{'unknown':2}}},{'scenes':{'scene':[]}},
             {'scenes':{'scene':{'generation_max_tokens':-1}}},
             {'defaults':{'window_tokens':5000,'generation_max_tokens':4000,'reserve_tokens':2000}},
             {'defaults':{'trim_target_ratio':float('nan')}},
             {'window_tokens':64000,'defaults':{}}]
        with tempfile.TemporaryDirectory() as tmp:
            path=Path(tmp)/'context.json'
            for raw in bad:
                with self.subTest(raw=raw):
                    path.write_text(json.dumps(raw),encoding='utf-8')
                    with self.assertRaises(ConfigError): load(path)


class ContextRuntimeTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        tmp=tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root=Path(tmp.name)
        self.path=self.root/'context.json'
        self.data={'defaults':{'window_tokens':64000},'scenes':{'custom':{'generation_max_tokens':700,'max_rounds':3}}}
        self.write()
        patcher=patch('world.context_config.PATH',self.path)
        patcher.start(); self.addCleanup(patcher.stop)
        cfg=WorldConfig(self.root/'brain',self.root/'room',self.root/'image',self.root/'audio','','','')
        self.world=World(cfg,trace=null_trace(),mod_root=self.root/'mods')
        self.addAsyncCleanup(self.world.close)
        self.world.relations.owner='owner'
        self.world.relations.touch('owner','管理者')

    def write(self):
        self.path.write_text(json.dumps(self.data),encoding='utf-8')

    async def test_context_command_is_authorized_and_reload_is_atomic(self):
        original=self.world.context_settings
        self.data['defaults']['window_tokens']=100
        self.write()
        reply=AsyncMock()
        await self.world.commands.handle('owner','','%context reload',reply=reply)
        self.assertIn('保留原配置',reply.await_args.args[0])
        self.assertIs(self.world.context_settings,original)
        self.assertIs(self.world.cfg._context_policy,original)
        self.data['defaults']['window_tokens']=48000
        self.write()
        await self.world.commands.handle('owner','','%context reload',reply=reply)
        self.assertEqual(self.world.context_settings['window_tokens'],48000)
        await self.world.commands.handle('owner','','%context show custom',reply=reply)
        self.assertEqual(json.loads(reply.await_args.args[0])['generation_max_tokens'],700)
        self.world.relations.touch('guest','无权限')
        reply.reset_mock()
        await self.world.commands.handle('guest','','%context reload',reply=reply)
        reply.assert_not_awaited()

    async def test_new_request_uses_reloaded_generation_and_prompt_settings(self):
        calls=[]
        async def turn(messages,**kwargs):
            calls.append(kwargs['max_tokens'])
            if len(calls)==1:
                self.data['scenes']['custom']['generation_max_tokens']=900
                self.write(); self.world.reload_context()
                return {'tool_calls':[{'id':'read','type':'function','function':{'name':'read_messages','arguments':'{}'}}]}
            return {'tool_calls':[]}
        self.world.llm.turn=turn
        await self.world._run([{'role':'system','content':'测试任务'},{'role':'user','content':'输入'}],
                              ctx={'scene':'custom'},managed_context=True)
        self.assertEqual(calls,[700,900])
        self.assertEqual(self.world.context_effective['custom']['sources']['generation_max_tokens'],'scenes.custom')

    async def test_specific_task_overrides_scene(self):
        self.world.llm.turn=AsyncMock(return_value={'tool_calls':[]})
        await self.world._run([{'role':'system','content':'任务'},{'role':'user','content':'输入'}],
            ctx={'scene':'custom'},managed_context=True,execution_overrides={'generation_max_tokens':1200})
        self.assertEqual(self.world.llm.turn.await_args.kwargs['max_tokens'],1200)
        self.assertEqual(self.world.context_effective['custom']['sources']['generation_max_tokens'],'task')

    async def test_registered_scene_inherits_policy_unless_builder_is_explicit(self):
        spec={'messages':[{'role':'system','content':'任务'},{'role':'user','content':'输入'}],
              'ctx':{'scene':'custom'}}
        self.world.mods.job_spec=Mock(return_value=lambda world,payload:dict(spec))
        self.world.llm.turn=AsyncMock(return_value={'tool_calls':[]})
        await self.world.run_scene_job('custom',{})
        self.assertEqual(self.world.llm.turn.await_args.kwargs['max_tokens'],700)
        spec['max_tokens']=1300
        await self.world.run_scene_job('custom',{})
        self.assertEqual(self.world.llm.turn.await_args.kwargs['max_tokens'],1300)

    async def test_game_default_does_not_mask_scene_but_explicit_game_budget_wins(self):
        from mod.game import mod as game
        self.data['scenes']['game']={'generation_max_tokens':900}
        self.write(); self.world.reload_context()
        self.world.mods.job_spec=Mock(return_value=game.build_job)
        self.world.llm.turn=AsyncMock(return_value={'tool_calls':[]})
        await self.world.run_scene_job('game',{'max_tokens':2000,'max_tokens_explicit':False})
        self.assertEqual(self.world.llm.turn.await_args.kwargs['max_tokens'],900)
        await self.world.run_scene_job('game',{'max_tokens':6000,'max_tokens_explicit':True})
        self.assertEqual(self.world.llm.turn.await_args.kwargs['max_tokens'],6000)

    async def test_prompt_limits_and_zero_do_not_expand_to_all(self):
        self.data['prompt']={'long_memory':{'limit':1},'mid_memory':{'limit':0},
                             'chat':{'limit':1,'max_chars':5},'events':{'limit':0}}
        self.data['scenes']['group']={'prompt':{'group_chat':{'limit':0}}}
        self.write(); self.world.reload_context()
        self.world.memory.add_long([{'text':'LONG_FIRST','weight':3},{'text':'LONG_SECOND','weight':3}])
        self.world.memory.remember('MID_SHOULD_HIDE',50)
        self.world.memory.log('msg','CHAT_OLD',{'conversation':'group:g','user_id':'user'})
        self.world.memory.log('say','CHAT_LATEST',{'conversation':'group:g'})
        self.world.groups.log('g','user','群友','GROUP_SHOULD_HIDE')
        messages=build_messages(self.world.cfg,self.world.persona,self.world.state,self.world.relations,
            self.world.memory,self.world.room,datetime.now().astimezone(),scene='group',conversation='group:g',
            groups=self.world.groups,ids=self.world.ids,preview=True)
        system=messages[0]['content']
        long_part=system.split('【长期记忆】')[1].split('【还记得】')[0]
        self.assertEqual(long_part.count('LONG_'),1)
        self.assertNotIn('MID_SHOULD_HIDE',system)
        self.assertNotIn('GROUP_SHOULD_HIDE',system)
        self.assertNotIn('CHAT_OLD',system)
        self.assertNotIn('CHAT_LATEST',system)
        self.assertIn('CHAT_',system)

    async def test_followup_uses_configured_limits_and_rejects_oversized_fixed_prompt(self):
        self.data['scenes']['group_followup']={'window_tokens':4000,'reserve_tokens':100,'generation_max_tokens':500,
                                              'prompt':{'group_chat':{'limit':1,'max_chars':6},'own_replies':{'limit':0}}}
        self.write(); self.world.reload_context()
        self.world.groups.log('g','user','群友','FIRST_OLD')
        self.world.groups.log('g','user','群友','LATEST_LONG')
        self.world.memory.log('say','OWN_SHOULD_HIDE',{'conversation':'group:g'})
        messages=build_group_followup_messages(self.world,'g',self.world.groups.since_reply('g'),'group:g')
        self.assertNotIn('FIRST_OLD',messages[-1]['content'])
        self.assertIn('LATEST',messages[-1]['content'])
        self.assertNotIn('OWN_SHOULD_HIDE',messages[-1]['content'])
        self.world.persona['background']=['大'*4000]
        self.world.llm.turn=AsyncMock()
        with self.assertLogs('world',level='WARNING'):
            result=await self.world.on_group_followup('g',0,0,conversation='group:g',reply_to='test:g')
        self.assertEqual(result['action'],'failed')
        self.assertIn('上下文预算失败',result['reason'])
        self.world.llm.turn.assert_not_awaited()

    async def test_prompts_view_reports_resolved_sources(self):
        from world.prompts_view import sections
        entry=next(row for row in sections(self.world) if row['key']=='context_settings')
        data=json.loads(entry['text'])
        self.assertEqual(data['scenes']['custom']['generation_max_tokens'],700)
        self.assertIn('sources',data['scenes']['custom'])
        self.assertEqual(entry['sources'],[str(self.path)])
