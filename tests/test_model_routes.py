"""模型按场景分配，Session 固定配置，辅助/记忆调用继承默认。"""
import json
from pathlib import Path
import tempfile
import unittest

import httpx
from config import ConfigError
from world.config import WorldConfig
from world.engine import World
from world.jobs import Job
from world.model_config import make_profile, load_profiles, load_routes
from world.stack import Session
from world.trace import null_trace


ROUTES = dict.fromkeys(('c2c','group','group_followup','dialogue','resume','defer'),'grok')


class RouteConfigurationTests(unittest.TestCase):
    def test_routes_are_validated_and_preserved(self):
        app={'llm':{'default':'deepseek','routes':{'custom_scene':'grok'},'profiles':{
            'deepseek':{'base_url':'https://ds.invalid','model':'ds'},
            'grok':{'protocol':'responses','base_url':'https://grok.invalid/v1','model':'grok'}}}}
        profiles,selected=load_profiles(app,{})
        self.assertEqual(selected,'deepseek')
        self.assertEqual(load_routes(app,profiles),{'custom_scene':'grok'})
        for routes in ([],{'group':'missing'},{'':'grok'},{'group':True}):
            with self.subTest(routes=routes),self.assertRaises(ConfigError):
                load_routes({'llm':{'routes':routes}},profiles)
        self.assertEqual(load_routes({'llm':{}},{}),{})


class ModelRoutingTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        temp=tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root=Path(temp.name)
        ds=make_profile('deepseek',{'base_url':'https://ds.invalid','model':'ds'},'fake-ds')
        grok=make_profile('grok',{'protocol':'responses','base_url':'https://grok.invalid/v1','model':'grok',
                                 'capabilities':{'output_budget_scope':'visible'}},'fake-grok')
        cfg=WorldConfig(root/'brain',root/'room',root/'image',root/'audio','','','',
                        model_profiles={'deepseek':ds,'grok':grok},default_model_profile='deepseek',model_routes=dict(ROUTES))
        self.world=World(cfg,trace=null_trace(),mod_root=root/'mods')
        self.closed=False
        async def cleanup():
            if not self.closed:
                await self.world.close()
        self.addAsyncCleanup(cleanup)
        self.requests=[]
        self.grok_text='已完成'
        self.grok_calls=False
        def ds_response(request):
            self.requests.append(('deepseek',json.loads(request.content)))
            chunk={'choices':[{'delta':{'content':'DS完成'},'finish_reason':'stop'}]}
            return httpx.Response(200,content=('data: '+json.dumps(chunk)+'\n\ndata: [DONE]\n\n').encode())
        def grok_response(request):
            self.requests.append(('grok',json.loads(request.content)))
            output=[{'type':'reasoning','id':'r1','encrypted_content':'grok-only-history','summary':[]}]
            if self.grok_calls:
                self.grok_calls=False
                output.append({'type':'function_call','id':'f1','call_id':'grok_call','name':'read_messages','arguments':'{}'})
            else:
                output.append({'type':'message','id':'m1','role':'assistant','content':[{'type':'output_text','text':self.grok_text}]})
            event={'type':'response.completed','response':{'status':'completed','output':output}}
            return httpx.Response(200,content=('data: '+json.dumps(event)+'\n\n').encode())
        self.world.llm._client=httpx.AsyncClient(transport=httpx.MockTransport(ds_response))
        self.grok=self.world.model_for('group')
        self.grok._client=httpx.AsyncClient(transport=httpx.MockTransport(grok_response))

    async def test_default_and_scene_client_selection_and_pooling(self):
        for scene in ROUTES:
            self.assertIs(self.world.model_for(scene),self.grok)
        for scene in ('','tick','game','effect','custom_scene'):
            self.assertIs(self.world.model_for(scene),self.world.llm)
        self.assertEqual(self.world.memory_llm.profile.name,'deepseek')
        self.assertIsNot(self.world.memory_llm,self.world.llm)
        self.assertEqual(len(self.world._scene_models),1)

    async def test_chat_and_dialogue_requests_actually_use_grok_while_game_uses_ds(self):
        for scene in ('c2c','group','dialogue','resume','defer','tick','game','effect'):
            session=Session(Job('test'),scene=scene)
            await self.world._run([{'role':'system','content':'测试提示'},{'role':'user','content':'测试输入'}],
                                  ctx={'scene':scene},session=session,rounds=2)
            expected=ROUTES.get(scene,'deepseek')
            self.assertEqual(session.model_profile,expected)
            self.assertEqual(self.requests[-1][0],expected)
            self.assertEqual(self.world.context_effective[scene]['profile'],expected)

    async def test_tool_roundtrip_and_resumed_session_keep_grok(self):
        self.grok_calls=True
        session=Session(Job('test'),scene='group')
        await self.world._run([{'role':'system','content':'提示'},{'role':'user','content':'输入'}],
                              ctx={'scene':'group'},session=session,rounds=3)
        self.assertEqual([name for name,_ in self.requests],['grok','grok'])
        self.assertIn('grok-only-history',str(self.requests[-1][1]))
        self.world.cfg.model_routes['group']='deepseek'
        await self.world._run([{'role':'system','content':'新提示'},{'role':'user','content':'恢复输入'}],
                              ctx={'scene':'resume'},session=session,continue_context=True,rounds=2)
        self.assertEqual(session.model_profile,'grok')
        self.assertEqual(self.requests[-1][0],'grok')
        self.assertIn('grok-only-history',str(self.requests[-1][1]))
        fresh=Session(Job('test'),scene='group')
        self.assertIs(self.world.model_for('group',fresh),self.world.llm)
        self.assertEqual(fresh.model_profile,'deepseek')

    async def test_group_followup_uses_grok_even_without_run_loop(self):
        self.world.groups.log('g','user','群友','测试新消息')
        self.grok_text='{"action":"stop","why":"测试结束"}'
        result=await self.world.on_group_followup('g',0,0,conversation='group:g',reply_to='test:g')
        self.assertEqual(result['action'],'stop')
        self.assertEqual(self.requests[-1][0],'grok')
        self.assertEqual(self.world.context_effective['group_followup']['profile'],'grok')

    async def test_world_closes_all_profile_clients(self):
        ds_http=self.world.llm._client
        grok_http=self.grok._client
        await self.world.close()
        self.closed=True
        self.assertTrue(ds_http.is_closed)
        self.assertTrue(grok_http.is_closed)
        self.assertEqual(self.world._scene_models,{})
