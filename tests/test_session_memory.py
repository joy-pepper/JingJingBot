"""关联记忆的 Session 策略、提示词预算、隐私和生成前刷新，不联网。"""
import asyncio
from copy import deepcopy
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
import tempfile
import time
import unittest
from unittest.mock import AsyncMock

from world.config import WorldConfig
from world.engine import World
from world.jobs import Job
from world.prompt import build_messages, apply_related_memory
from world.stack import Session
from world.session_context import dated


class SessionMemoryTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.world = World(WorldConfig(self.root/'brain',self.root/'room',self.root/'image',self.root/'audio','','',''), mod_root=self.root/'mods')
        self.addAsyncCleanup(self.world.close)
        self.world.state.data.setdefault('settings', {})['sleep'] = 'off'
        self.service = SimpleNamespace(running=True, model_key='model-test',
            settings={'max_query_chars':500,'prompt_wait_seconds':1.}, search=AsyncMock(return_value=[]), close=AsyncMock())
        self.world.memory.vectors = self.service
        self.session = Session(Job('test'))
        self.ctx = {'scene':'c2c','conversation':'dad','user_id':'dad'}
        self.settings = self.world.execution_settings('c2c')
        self.history = [{'role':'user','content':dated('你怎么每次说完还问问题','输入')}]

    def add(self, text, private=False, people=()):
        self.world.memory.add_long([{'text':text,'people':list(people),'sensitivity':'private' if private else 'public'}])
        return next(r for r in self.world.memory.long_store.active(200) if r['text']==text)

    def messages(self, text='你怎么每次说完还问问题', scene='c2c', conversation='dad'):
        w=self.world
        return build_messages(w.cfg,w.persona,w.state,w.relations,w.memory,w.room,datetime.now().astimezone(),
                              incoming=text,scene=scene,conversation=conversation,groups=w.groups,ids=w.ids,preview=True)

    async def prepare(self, session=None, history=None, ctx=None):
        return await (session or self.session).memory_context.prepare(session or self.session, self.world,
                    self.history if history is None else history, self.ctx if ctx is None else ctx, self.settings)

    async def test_auto_queries_input_not_system_tools_or_assistant_and_reuses_between_tools(self):
        row=self.add('爸爸不喜欢被连续追问')
        self.service.search.return_value=[row]
        history=self.history+[{'role':'assistant','content':'模型自己的猜测'}, {'role':'tool','content':'不相关的工具结果'}]
        snap=await self.prepare(history=history)
        self.assertEqual(snap['items'], [row])
        query=self.service.search.await_args.args[0]
        self.assertIn('问问题',query)
        self.assertNotIn('猜测',query)
        self.assertNotIn('工具结果',query)
        history.append({'role':'assistant','content':'继续猜测'})
        await self.prepare(history=history)
        self.service.search.assert_awaited_once()

    async def test_new_external_event_and_resume_change_query_inputs(self):
        await self.prepare()
        new=self.history+[{'role':'user','content':dated('现在讨论下棋', '事件发生')}]
        await self.prepare(history=new)
        self.assertEqual(self.service.search.await_count,2)
        self.assertIn('讨论下棋',self.service.search.await_args.args[0])
        # 恢复时资料变化必须重新检索，而不是拿同一句话的旧缓存冒充最新资料。
        self.add('下棋的最新约定')
        self.session.resume_version += 1
        await self.prepare(history=new)
        self.assertEqual(self.service.search.await_count,3)

    async def test_resume_retries_empty_result_after_index_becomes_ready(self):
        row=self.add('爸爸不喜欢被连续追问')
        self.service.search.side_effect=[[],[row]]
        await self.prepare()
        self.session.resume_version += 1
        snap=await self.prepare()
        self.assertEqual(snap['items'],[row])
        self.assertEqual(self.service.search.await_count,2)

    async def test_once_manual_and_off_have_independent_meanings(self):
        row=self.add('爸爸不喜欢被连续追问')
        self.service.search.return_value=[row]
        self.session.configure_memory(mode='once')
        await self.prepare()
        await self.prepare(history=self.history+[{'role':'user','content':dated('换了个话题','输入')}])
        self.service.search.assert_awaited_once()
        self.session.request_memory_refresh()
        await self.prepare()
        self.assertEqual(self.service.search.await_count,2)
        self.session.configure_memory(mode='manual')
        self.assertEqual(await self.prepare(),{})
        self.assertEqual(self.service.search.await_count,2)
        self.session.request_memory_refresh()
        await self.prepare()
        self.assertEqual(self.service.search.await_count,3)
        self.session.configure_memory(mode='off')
        self.session.request_memory_refresh()
        self.assertEqual(await self.prepare(),{})
        self.assertEqual(self.service.search.await_count,3)

    async def test_mod_query_callback_and_filters_are_per_session(self):
        self.session.mod_state['sample']={'topic':'当前棋局中的残局约定'}
        events=[]
        def query(session,event):
            events.append(event)
            return {'query':session.mod_state['sample']['topic'],'people':['爸爸'],'start':'2026-01-01'}
        self.session.configure_memory(query_builder=query,limit=3,timeout_seconds=.2)
        await self.prepare()
        self.assertEqual(self.service.search.await_args.args,('当前棋局中的残局约定',3))
        self.assertEqual(self.service.search.await_args.kwargs['people'],['爸爸'])
        self.assertEqual(events[0]['reason'],'start')
        other=Session(Job('other'))
        await self.prepare(session=other)
        self.assertNotEqual(self.service.search.await_args.args[0],'当前棋局中的残局约定')
        self.assertIsNot(self.session.memory_context,other.memory_context)

    async def test_group_and_conversation_scope_cannot_reuse_private_snapshot(self):
        private=self.add('私下的重要约定',private=True)
        public=self.add('公开的相关约定')
        self.service.search.return_value=[private,public]
        self.session.configure_memory(mode='once', query_builder=lambda s,e:{'query':'相关约定','public_only':False})
        await self.prepare()
        group=dict(self.ctx,scene='game',conversation='group:g')
        snap=await self.prepare(ctx=group)
        self.assertTrue(self.service.search.await_args.kwargs['public_only'])
        self.assertEqual(snap['items'],[public])
        block=apply_related_memory(self.messages(scene='group',conversation='group:g'),self.world.cfg,
                                  self.world.memory,self.settings,snap,group)
        self.assertNotIn('私下的重要约定','\n'.join(m['content'] for m in block))

    async def test_stale_snapshot_removed_even_in_frozen_mode(self):
        row=self.add('爸爸不喜欢被连续追问')
        self.service.search.return_value=[row]
        self.session.configure_memory(mode='once')
        await self.prepare()
        source=dict(ref='source',kind='manual',text='约定改变了',people=[],sensitivity='public',observed_at='2030-01-01T00:00:00+00:00')
        self.world.memory.apply_long_changes([dict(op='update',id=row['id'],version=1,text='对于提问现在有新的约定',sources=['S1'],reason='变更')],
            'update',{'S1':source},[row])
        self.assertEqual((await self.prepare())['items'],[])
        self.service.search.assert_awaited_once()

    async def test_timeout_and_bad_callback_preserve_ordinary_prompt(self):
        row=self.add('必须保留的普通长期事实')
        async def slow(*a,**kw):
            await asyncio.sleep(2)
        self.service.search.side_effect=slow
        self.session.configure_memory(timeout_seconds=.03)
        snap=await asyncio.wait_for(self.prepare(),.3)
        self.assertEqual(snap['items'],[])
        self.assertEqual(self.session.memory_context.last_error,'timeout')
        self.session.configure_memory(query_builder=lambda s,e:1/0)
        snap=await self.prepare()
        text=apply_related_memory(self.messages(),self.world.cfg,self.world.memory,self.settings,snap,self.ctx)[0]['content']
        self.assertIn(row['text'],text)
        self.assertNotIn('【与当前话题相关的记忆】',text)

    async def test_default_wait_budget_is_one_second(self):
        async def slow(*args,**kwargs):
            await asyncio.sleep(2)
        self.service.search.side_effect=slow
        started=time.monotonic()
        snap=await asyncio.wait_for(self.prepare(),1.5)
        elapsed=time.monotonic()-started
        self.assertGreater(elapsed,.8)
        self.assertLess(elapsed,1.5)
        self.assertEqual(snap['items'],[])
        self.assertEqual(self.session.memory_context.last_error,'timeout')

    async def test_prompt_slots_deduplicate_and_keep_manual_memory(self):
        a=self.add('普通事实甲')
        b=self.add('关联事实乙')
        self.add('普通事实丙')
        (self.world.cfg.brain_dir/'memory'/'injected.md').write_text('人工必须保留',encoding='utf-8')
        settings=deepcopy(self.settings)
        settings['prompt']['long_memory']['limit']=2
        settings['prompt']['related_memory']['limit']=1
        snap={'items':[b,b],'retrieved_at':'2026-12-05 12:00:00'}
        rows=apply_related_memory(self.messages(),self.world.cfg,self.world.memory,settings,snap,self.ctx)
        text=rows[0]['content']
        self.assertEqual(text.count(b['text']),1)
        self.assertEqual(sum(text.count(t) for t in ('普通事实甲','关联事实乙','普通事实丙')),2)
        self.assertIn('人工必须保留',text)
        self.assertIn('事件时间：',text)
        self.assertIn('2026-12-05 12:00:00',text)
        twice=apply_related_memory(rows,self.world.cfg,self.world.memory,settings,snap,self.ctx)
        self.assertEqual(rows,twice)

    async def test_engine_injects_once_and_does_not_add_memory_to_history(self):
        row=self.add('爸爸不喜欢被连续追问')
        self.service.search.return_value=[row]
        self.world.llm.turn=AsyncMock(side_effect=[{'tool_calls':[{'id':'x','type':'function','function':{'name':'check_room','arguments':'{}'}}]}, {'tool_calls':[]}])
        await self.world._run(self.messages(),session=self.session,ctx=self.ctx,conversation='dad',rounds=3)
        self.service.search.assert_awaited_once()
        for call in self.world.llm.turn.await_args_list:
            request=call.args[0]
            self.assertEqual(request[0]['content'].count('【与当前话题相关的记忆】'),1)
            self.assertIn('【Session 提示词结束】',request[0]['content'])
            self.assertFalse(any('【与当前话题相关的记忆】' in m.get('content','') for m in request[1:]))

    async def test_mod_manual_refresh_from_tool_updates_on_next_generation(self):
        a=self.add('前一阶段的关联约定')
        b=self.add('下一阶段的关联约定')
        self.service.search.side_effect=[[a],[b]]
        self.session.configure_memory(mode='once')
        async def turn(*args,**kw):
            if self.world.llm.turn.await_count==1:
                self.session.request_memory_refresh()
                return {'tool_calls':[{'id':'x','type':'function','function':{'name':'check_room','arguments':'{}'}}]}
            return {'tool_calls':[]}
        self.world.llm.turn=AsyncMock(side_effect=turn)
        await self.world._run(self.messages(),session=self.session,ctx=self.ctx,conversation='dad',rounds=3)
        self.assertEqual(self.service.search.await_count,2)
        part=self.world.llm.turn.await_args.args[0][0]['content'].split('【与当前话题相关的记忆】')[1]
        self.assertIn(b['text'],part)
        self.assertNotIn(a['text'],part)

    async def test_explicit_mod_policy_supports_custom_prompt_without_rewriting_it(self):
        row=self.add('自定义任务应该记得的事实')
        self.service.search.return_value=[row]
        self.session.configure_memory(query_builder=lambda s,e:'模组自选主题')
        self.world.llm.turn=AsyncMock(return_value={'tool_calls':[]})
        await self.world._run([{'role':'system','content':'模组固定指令保留'}, {'role':'user','content':'局面内容'}],
                              session=self.session,ctx=self.ctx,conversation='dad',rounds=1)
        text=self.world.llm.turn.await_args.args[0][0]['content']
        self.assertIn('模组固定指令保留',text)
        self.assertIn('【与当前话题相关的记忆】',text)

    async def test_finish_during_retrieval_prevents_model_generation(self):
        async def finish(*args,**kwargs):
            self.session.finish({'reason':'finished while retrieving'})
            return []
        self.service.search.side_effect=finish
        self.world.llm.turn=AsyncMock(return_value={'tool_calls':[]})
        await self.world._run(self.messages(),session=self.session,ctx=self.ctx,conversation='dad',rounds=1)
        self.world.llm.turn.assert_not_awaited()

    async def test_preemption_during_retrieval_reaches_checkpoint_before_generation(self):
        order=[]
        async def search(*args,**kwargs):
            self.session.interrupt_event.set()
            return []
        async def pause(*args):
            order.append('checkpoint')
            self.session.resume_version += 1
            self.service.search.side_effect=None
            self.service.search.return_value=[]
        async def turn(*args,**kwargs):
            order.append('generate')
            return {'tool_calls':[]}
        self.service.search.side_effect=search
        self.session.waiter=pause
        self.world.llm.turn=AsyncMock(side_effect=turn)
        await self.world._run(self.messages(),session=self.session,ctx=self.ctx,conversation='dad',rounds=1)
        self.assertEqual(order,['checkpoint','generate'])

    def test_policy_validation_and_child_defaults(self):
        for policy in ({'mode':'bad'},{'timeout_seconds':2},{'limit':True},{'query_builder':AsyncMock()}, {'filters':{'archived':True}}):
            with self.assertRaises(ValueError):
                self.session.configure_memory(**policy)
        self.session.configure_memory(mode='off')
        child=Session(Job('child'),parent=self.session)
        self.assertEqual(child.memory_context.mode,'auto')
        self.assertIsNot(child.memory_context,self.session.memory_context)


if __name__=='__main__':
    unittest.main()
