"""群跟进预算、失败分类及成功决策的真实 Engine 路径。"""
from types import SimpleNamespace
from pathlib import Path
import tempfile
from datetime import datetime, timedelta
import unittest
from unittest.mock import AsyncMock, Mock, patch
from world.engine import World
from world.config import WorldConfig
from world.prompt import build_group_followup_messages, build_messages


class GroupFollowupResults(unittest.IsolatedAsyncioTestCase):
    def world(self, result):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        root = Path(temporary.name)
        world = World(WorldConfig(root/'brain',root/'room',root/'image',root/'audio','','',''),mod_root=root/'mods')
        self.addAsyncCleanup(world.close)
        world.groups.log('g','user','群友','你好',msg_id='new')
        world.relations.touch('user','群友')
        world.scheduler = SimpleNamespace(submit=AsyncMock())
        world.trace = SimpleNamespace(reasoning=Mock(),end_reasoning=Mock())
        world.llm.turn = AsyncMock(return_value=result)
        return world

    async def run_judge(self, world):
        return await World.on_group_followup(world,'g',0,0,conversation='group:g',reply_to='test:g')

    async def test_valid_continue_uses_1000_budget_and_submits(self):
        world=self.world({'content':'{"action":"continue","why":"有关"}','finish':'stop','usage':{'completion_tokens':8}})
        with self.assertLogs('world',level='INFO') as logs:
            result=await self.run_judge(world)
        self.assertEqual(result['action'],'continue')
        self.assertEqual(world.llm.turn.await_args.kwargs['max_tokens'],1000)
        world.scheduler.submit.assert_awaited_once()
        self.assertTrue(any('finish=stop' in row for row in logs.output))

    async def test_empty_truncated_malformed_and_invalid_actions_are_failures(self):
        for response in ({'content':'','finish':'length'}, {'content':'','finish':'stop'},
                         {'content':'{"action":','finish':'stop'}, {'content':'{"action":"maybe"}','finish':'stop'}):
            with self.subTest(response=response):
                world=self.world(response)
                with self.assertLogs('world',level='WARNING'):
                    result=await self.run_judge(world)
                self.assertEqual(result['action'],'failed')
                self.assertTrue(result['reason'])
                world.scheduler.submit.assert_not_awaited()
                world.trace.end_reasoning.assert_called_once()

    async def test_network_failure_is_not_model_stop(self):
        world=self.world({})
        world.llm.turn.side_effect=TimeoutError()
        with self.assertLogs('world',level='WARNING'):
            result=await self.run_judge(world)
        self.assertEqual(result['action'],'failed')
        self.assertIn('TimeoutError',result['reason'])

    async def test_model_stop_is_a_successful_decision(self):
        world=self.world({'content':'{"action":"stop"}','finish':'stop'})
        result=await self.run_judge(world)
        self.assertEqual(result['action'],'stop')
        self.assertNotIn('reason',result)

    async def test_blocked_user_cannot_trigger_followup_from_existing_rows(self):
        world=self.world({})
        world.relations.blocked=lambda user:True
        result=await self.run_judge(world)
        self.assertTrue(result['empty'])
        world.llm.turn.assert_not_awaited()

    async def test_judge_has_shared_persona_channel_identity_and_actual_spoken_timeline(self):
        world = self.world({'content':'{"action":"wait"}','finish':'stop'})
        world.persona['name'] = '鲸'
        world.persona['_interaction'] = '此处是聊天策略'
        world.mod_prompt_sections = Mock(return_value=['【自身账号】1972273052'])
        now = datetime.now().astimezone()
        world.memory.log('say','角色确实说过的前一句',{'conversation':'group:g','target':'test:g','via':'send_message'},dt=now-timedelta(seconds=5))
        await self.run_judge(world)
        messages = world.llm.turn.await_args.args[0]
        system, context = messages[0]['content'], messages[-1]['content']
        self.assertIn('【怎么工作】',system)
        self.assertIn('名字：鲸',system)
        self.assertIn('此处是聊天策略',system)
        self.assertIn('【自身账号】1972273052',system)
        self.assertIn('本次只有判断能力',system)
        self.assertIn('【提示词更新时间：',system)
        self.assertIn('【Session 上下文开始】',messages[1]['content'])
        self.assertIn('角色本人（鲸，已发送）',context)
        self.assertIn('角色确实说过的前一句',context)
        self.assertIn('[新消息',context)
        self.assertIn('【最后发言者】群友',context)
        self.assertLess(context.index('角色确实说过的前一句'),context.index('你好'))
        self.assertNotIn('tools',world.llm.turn.await_args.kwargs)
        world.mod_prompt_sections.assert_called_with('group')
        formal = build_messages(world.cfg,world.persona,world.state,world.relations,world.memory,world.room,now,ids=world.ids)[0]['content']
        for text in ('名字：鲸','【怎么工作】','【睡眠】'):
            self.assertIn(text,formal)

    async def test_context_is_bounded_and_filters_blocked_speakers(self):
        world = self.world({})
        for index in range(30):
            world.groups.log('g','user','群友','消息%02d '%index + '长'*600,msg_id=str(index))
        world.groups.log('g','hidden','隐藏用户','被屏蔽内容不应出现',msg_id='hidden')
        world.relations.set_blocked('hidden',True)
        rows = [row for row in world.groups.since_reply('g',limit=12) if row['member']!='hidden']
        messages = build_group_followup_messages(world,'g',rows,'group:g')
        context = messages[-1]['content']
        self.assertNotIn('被屏蔽内容',context)
        self.assertNotIn('消息00',context)
        self.assertIn('消息29',context)
        self.assertIn('…（截取）',context)
        self.assertLess(len(context),6500)

    async def test_context_distinguishes_old_new_and_refreshes_dynamic_state(self):
        world = self.world({})
        old = world.groups.messages('g')[-1]
        world.groups.mark_reply('g')
        # Windows 时钟精度可能让紧接 mark_reply 的消息同刻，显式模拟回复之后的到达。
        with patch('world.groups._now', return_value=datetime.now().astimezone()+timedelta(seconds=1)):
            world.groups.log('g','user','群友','新的回复',msg_id='reply')
        rows = world.groups.since_reply('g')
        world.mod_prompt_sections = Mock(return_value=['模式A'])
        first = build_group_followup_messages(world,'g',rows,'group:g')
        self.assertIn('模式A',first[0]['content'])
        self.assertIn('此前群消息',first[-1]['content'])
        self.assertIn('[新消息',first[-1]['content'])
        world.mod_prompt_sections.return_value = ['模式B']
        second = build_group_followup_messages(world,'g',rows,'group:g')
        self.assertIn('模式B',second[0]['content'])
        self.assertNotIn('模式A',second[0]['content'])

    async def test_followup_is_visible_in_prompts_view(self):
        from world.prompts_view import sections
        world = self.world({})
        snapshot = next(row for row in sections(world) if row['key']=='group_followup')
        self.assertIn('【人设】',snapshot['text'])
        self.assertIn('【当前群聊上下文】',snapshot['text'])

    async def test_actual_reply_survives_a_flood_of_input_and_never_uses_other_group(self):
        world = self.world({})
        now = datetime.now().astimezone()
        world.memory.log('say','自己的前一句',{'conversation':'group:g'},dt=now-timedelta(seconds=100))
        world.memory.log('say','另一个群的秘密',{'conversation':'group:other'},dt=now)
        for index in range(100):
            world.memory.log('msg','噪声消息',{'conversation':'group:g'},dt=now-timedelta(seconds=99-index))
        messages = build_group_followup_messages(world,'g',world.groups.since_reply('g'),'group:g')
        self.assertIn('自己的前一句',messages[-1]['content'])
        self.assertNotIn('另一个群的秘密',messages[-1]['content'])
