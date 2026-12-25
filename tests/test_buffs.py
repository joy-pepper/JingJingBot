"""持续效果的时效、容量、持久化、物品消耗及模型下一轮可见性。"""
from copy import deepcopy
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch

from config import ConfigError
from world.buffs import BuffError, definitions, prompt_messages, settings_of
from world.config import WorldConfig
from world.engine import World
from world.item_templates import validate_item
from world import items
from world.jobs import Job
from world.mods import ModContext
from world.prompt import build_messages, build_group_followup_messages
from world.stack import Session
from world.scheduler import Scheduler
from world.state import State
from world.tools import Toolbox
from world.trace import null_trace

NOW = datetime(2026, 12, 3, 12, 0, tzinfo=timezone(timedelta(hours=8)))


def buff(buff_id='focus', duration=300, **extra):
    return dict(id=buff_id, name='精神集中', description='注意力更集中，做事时更愿意保持专注。',
                duration_seconds=duration, **extra)


def call(name, args, key='call1'):
    return dict(id=key, type='function', function=dict(name=name, arguments=json.dumps(args, ensure_ascii=False)))


class BuffStateTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.state = State(self.root/'world.json', {'max_active':2})
        self.state.load(NOW)

    def test_expiry_is_immediate_and_survives_restart_and_offline_time(self):
        receipt = self.state.buffs.add(buff(), '测试物品', NOW)
        self.assertFalse(receipt['refreshed'])
        restarted = State(self.state.path, {'max_active':2})
        restarted.load(NOW+timedelta(seconds=299))
        self.assertEqual(len(restarted.buffs.active(NOW+timedelta(seconds=299))), 1)
        self.assertEqual(restarted.buffs.active(NOW+timedelta(seconds=300)), [])
        restarted.load(NOW+timedelta(seconds=600))
        self.assertEqual(restarted.data['buffs'], [])

    def test_refresh_replaces_description_and_restarts_duration_without_stacking(self):
        self.state.buffs.add(buff(), '旧来源', NOW)
        value = buff(duration=30)
        value['description'] = '更新后的状态'
        receipt = self.state.buffs.add(value, '新来源', NOW+timedelta(seconds=60))
        self.assertTrue(receipt['refreshed'])
        active = self.state.buffs.active(NOW+timedelta(seconds=61))
        self.assertEqual(len(active), 1)
        self.assertEqual(active[0]['source'], '新来源')
        self.assertEqual(active[0]['description'], '更新后的状态')
        self.assertEqual(datetime.fromisoformat(active[0]['expires_at']), NOW+timedelta(seconds=90))

    def test_capacity_and_batch_validation_do_not_partially_register(self):
        self.state.buffs.add(buff('a'), now=NOW)
        before = deepcopy(self.state.data)
        with self.assertRaises(BuffError):
            self.state.buffs.add_many([buff('b'), buff('c')], now=NOW)
        self.assertEqual(self.state.data, before)
        self.state.buffs.add(buff('b'), now=NOW)
        self.assertTrue(self.state.buffs.add(buff('a'), now=NOW)['refreshed'])
        with self.assertRaises(BuffError):
            self.state.buffs.add_many([buff('a'), buff('a')], now=NOW)

    def test_expired_entries_free_capacity_and_no_other_character_is_affected(self):
        self.state.buffs.add_many([buff('a',1),buff('b',1)], now=NOW)
        self.state.buffs.add(buff('c'), now=NOW+timedelta(seconds=2))
        self.assertEqual([r['id'] for r in self.state.data['buffs']], ['c'])
        other = State(self.root/'other.json')
        other.load(NOW)
        self.assertEqual(other.buffs.active(NOW), [])

    def test_invalid_fields_duration_and_limits_are_rejected(self):
        for changes in ({'duration_seconds':0}, {'duration_seconds':True}, {'duration_seconds':1.5},
                        {'duration_seconds':10**100}, {'description':'x'*201}, {'id':'bad id'},
                        {'name':''}, {'extra':True}):
            value = buff()
            value.update(changes)
            with self.subTest(changes=changes), self.assertRaises(BuffError):
                self.state.buffs.add(value, now=NOW)
        for raw in ({'max_active':True}, {'max_active':0}, {'max_description_chars':0}, {'extra':8}):
            with self.subTest(raw=raw), self.assertRaises(ConfigError):
                settings_of(raw)
        self.assertEqual(self.state.buffs.active(NOW), [])

    def test_save_failure_rolls_back_registration_and_removal(self):
        self.state.buffs.add(buff('a'), now=NOW)
        before = deepcopy(self.state.data)
        with patch.object(self.state, 'save', side_effect=OSError('模拟落盘失败')):
            with self.assertRaises(OSError):
                self.state.buffs.add(buff('b'), now=NOW)
            self.assertEqual(self.state.data, before)
            with self.assertRaises(OSError):
                self.state.buffs.remove('a', now=NOW)
            self.assertEqual(self.state.data, before)
        self.assertTrue(self.state.buffs.remove('a', now=NOW))
        self.assertFalse(self.state.buffs.remove('a', now=NOW))

    def test_reducing_capacity_does_not_silently_hide_active_effects(self):
        self.state.buffs.add_many([buff('a'), buff('b')], now=NOW)
        reduced = State(self.state.path, {'max_active':1})
        with self.assertRaises(ConfigError):
            reduced.load(NOW)
        reduced = State(self.state.path, {'max_description_chars':1})
        with self.assertRaises(ConfigError):
            reduced.load(NOW)

    def test_prompt_is_absent_when_empty_or_expired_and_has_local_times(self):
        cfg = SimpleNamespace()
        self.assertEqual(prompt_messages(cfg,self.state,NOW), [])
        self.state.buffs.add(buff(), now=NOW)
        text = prompt_messages(cfg,self.state,NOW)[0]['content']
        self.assertIn('【当前效果】', text)
        self.assertIn('<|效果的描述应内化为角色状态，角色不应把效果描述直接念出来|>', text)
        self.assertIn('剩余约 300 秒', text)
        self.assertIn('精神集中', text)
        self.assertNotIn('T12:', text)
        self.assertEqual(prompt_messages(cfg,self.state,NOW+timedelta(seconds=300)), [])


class BuffItemAndSessionTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        cfg = WorldConfig(self.root/'brain',self.root/'room',self.root/'image',self.root/'audio',
                          '', '', '', buff_settings={'max_active':2})
        self.world = World(cfg, trace=null_trace(), mod_root=self.root/'mods')
        self.addAsyncCleanup(self.world.close)

    def toolbox(self, scene='group'):
        tb = Toolbox(self.world.state,self.world.room,self.world.memory,self.world.relations,ctx={'scene':scene})
        tb.mods = self.world.mods
        return tb

    def item(self, effect, name='饮料', **extra):
        path = self.world.room.root/(name+'.item')
        items.save(path, dict(name=name,use_effect=effect,uses=1,stackable=False,**extra))
        return path

    async def test_item_returns_exact_changes_buff_and_consumption(self):
        path = self.item(dict(buff=buff(),think={'text':'觉得精神好多了'},
            remember={'text':'今天试用了饮料'},mood={'energy':10},
            write={'path':'日记.md','content':'喝完感觉很好'}))
        item_token = items.short_id(items.load(path))
        text = await items.use(path,self.toolbox())
        for expected in ('获得效果「精神集中」','持续 300 秒','使用后的感受：觉得精神好多了',
                         '记住了：今天试用了饮料','日记.md','喝完感觉很好','energy 70 → 80','用完了'):
            self.assertIn(expected,text)
        self.assertFalse(path.exists())
        active = self.world.state.buffs.active()
        self.assertIn('<|效果的描述应内化为角色状态，角色不应把效果描述直接念出来|>', text)
        self.assertEqual(active[0]['source'], '物品「饮料」%s：饮料.item' % item_token)
        self.assertIn(item_token, text)

    async def test_rejected_buff_does_not_consume_or_apply_other_effects(self):
        self.world.state.buffs.add_many([buff('a'),buff('b')])
        path = self.item(dict(buff=buff('c'), mood={'energy':20}, write={'path':'不该生成.md','content':'内容'}))
        before = path.read_bytes()
        text = await items.use(path,self.toolbox())
        self.assertIn('容量上限',text)
        self.assertIn('物品未消耗',text)
        self.assertEqual(path.read_bytes(),before)
        self.assertEqual(self.world.state.mood['energy'],70)
        self.assertFalse((self.world.room.root/'不该生成.md').exists())

    async def test_invalid_batch_is_atomic_and_full_capacity_still_allows_refresh(self):
        path = self.item({'buff':[buff('a'),buff('b',0)]})
        text = await items.use(path,self.toolbox())
        self.assertIn('用不了',text)
        self.assertTrue(path.exists())
        self.assertEqual(self.world.state.buffs.active(),[])
        self.world.state.buffs.add_many([buff('a'),buff('b')])
        path = self.item({'buff':buff('a')},name='另一件物品')
        self.assertIn('刷新效果',await items.use(path,self.toolbox()))
        self.assertFalse(path.exists())

    async def test_partial_failure_keeps_verified_results_visible(self):
        path = self.item(dict(buff=buff(),think={'text':'很清醒'},
                             write={'path':'../外面.md','content':'不能写'}))
        text = await items.use(path,self.toolbox())
        self.assertIn('获得效果',text)
        self.assertIn('使用后的感受：很清醒',text)
        self.assertIn('没写成',text)
        self.assertFalse(path.exists())

    async def test_mod_action_without_consumption_can_apply_buff_and_return_result(self):
        tb = self.toolbox()
        tb.mods = SimpleNamespace(action=lambda *args:lambda *args:{'consume':False,'result':'启动成功'},
                                  context=lambda *args:None)
        path = self.item({'mod':'test','action':'use','buff':buff()})
        text = await items.use(path,tb)
        self.assertIn('启动成功',text)
        self.assertIn('获得效果',text)
        self.assertTrue(path.exists())
        self.assertEqual(items.load(path)['uses'],1)

    async def test_mod_and_effect_tool_share_service_but_normal_model_cannot_add(self):
        normal = self.toolbox()
        self.assertIn('未执行',await normal.execute('add_buff',buff()))
        self.assertEqual(self.world.state.buffs.active(),[])
        for scene in ('group','c2c','dialogue','game'):
            self.assertNotIn('add_buff',{r['function']['name'] for r in self.world._schemas(scene)})
        effect = self.toolbox('effect')
        result = await effect.execute('add_buff',buff())
        self.assertIn('获得效果',result)
        self.assertIn('<|效果的描述应内化为角色状态，角色不应把效果描述直接念出来|>',result)
        ctx = ModContext(self.world,None,mod_name='example')
        self.assertTrue(ctx.add_buff(buff())['refreshed'])
        self.assertEqual(ctx.buffs.active()[0]['source'],'mod:example')
        self.assertTrue(ctx.remove_buff('focus'))

    async def test_template_rejects_invalid_buff_and_preview_does_not_apply_it(self):
        data = dict(name='饮料',use_effect={'buff':buff(duration=0)})
        with self.assertRaises(BuffError):
            validate_item(data,self.world.mods,self.world.images)
        data['use_effect']['buff']=buff()
        validate_item(data,self.world.mods,self.world.images)
        self.assertEqual(self.world.state.buffs.active(),[])

    async def test_effect_child_returns_actual_results_and_reports_noop(self):
        self.world.llm.turn=AsyncMock(side_effect=[{'tool_calls':[
            call('add_buff',buff()),call('write_room_file',{'path':'../bad','content':'内容'},'call2')]},
            {'tool_calls':[],'finish':'stop'}])
        text = await self.world.run_effect('施加精神集中，持续300秒；写文件。','饮料','饮料.item')
        self.assertIn('获得效果「精神集中」',text)
        self.assertIn('失败',text)
        self.assertNotIn('效果发生了',text)
        self.world.llm.turn=AsyncMock(return_value={'tool_calls':[],'finish':'stop'})
        self.assertIn('未产生可确认的效果',await self.world.run_effect('什么也不做'))

    async def test_real_child_result_reaches_parent_before_next_model_turn(self):
        self.world.scheduler = Scheduler(self.world)
        path = self.item({'freeform':'施加精神集中效果，持续300秒。'})
        parent_turns, child_turns = [], []
        async def turn(messages, **kwargs):
            effect = any(r['function']['name']=='add_buff' for r in kwargs.get('tools') or [])
            turns = child_turns if effect else parent_turns
            turns.append(deepcopy(messages))
            if len(turns)==1:
                return {'tool_calls':[call('add_buff',buff()) if effect else call('item_use',{'where':path.name})]}
            return {'tool_calls':[],'finish':'stop'}
        self.world.llm.turn = turn
        session = Session(Job('custom'),scene='group')
        await self.world._run([{'role':'system','content':'父提示'},{'role':'user','content':'使用物品'}],
                              ctx={'scene':'group'},session=session,rounds=3)
        self.assertEqual(len(parent_turns),2)
        self.assertEqual(len(child_turns),2)
        self.assertIn('获得效果「精神集中」',str(parent_turns[1]))
        self.assertIn('【当前效果】',parent_turns[1][0]['content'])
        self.assertIsNone(session.active_child)
        self.assertFalse(path.exists())

    async def test_effect_feedback_is_bounded_and_hides_new_item_effect_source(self):
        tb = self.toolbox('effect')
        for i in range(15):
            await tb.execute('think',{'text':'思考'+str(i)})
        self.assertEqual(tb.effect_results_total,15)
        self.assertEqual(len(tb.effect_results),12)
        tb.effect_results.clear()
        text = await tb.execute('item_spawn',{'name':'新饮料','use_effect':{'buff':buff(duration=0)}})
        self.assertIn('物品未生成',text)
        self.assertFalse((self.world.room.root/'新饮料.item').exists())
        text = await tb.execute('item_spawn',{'name':'新饮料','use_effect':{'think':{'text':'隐藏效果原文'}}})
        self.assertIn('生成了',text)
        self.assertNotIn('隐藏效果原文',str(tb.effect_results))

    async def test_prompt_preview_group_followup_and_session_share_current_buffs(self):
        self.world.state.buffs.add(buff(),now=NOW)
        world = self.world
        msgs = build_messages(world.cfg,world.persona,world.state,world.relations,world.memory,world.room,NOW,preview=True)
        self.assertIn('精神集中','\n'.join(r['content'] for r in msgs))
        with patch('world.buffs.now_local',return_value=NOW):
            followup = build_group_followup_messages(world,'g',[],'group:g',now=NOW)
        self.assertIn('精神集中',followup[0]['content'])
        later = NOW+timedelta(seconds=301)
        msgs = build_messages(world.cfg,world.persona,world.state,world.relations,world.memory,world.room,later,preview=True)
        self.assertNotIn('【当前效果】','\n'.join(r['content'] for r in msgs))

    async def test_next_request_updates_after_item_use_expiry_and_resume_without_stale_prompt(self):
        path = self.item({'buff':buff(duration=1)})
        sent = []
        clock = [NOW]
        async def turn(messages, **kwargs):
            sent.append(deepcopy(messages))
            if len(sent)==1:
                return {'tool_calls':[call('item_use',{'where':path.name})]}
            if len(sent)==2:
                self.assertIn('【当前效果】',messages[0]['content'])
                clock[0] += timedelta(seconds=2)
                return {'tool_calls':[call('think',{'text':'继续观察'},'call2')]}
            return {'tool_calls':[],'finish':'stop'}
        self.world.llm.turn = turn
        session = Session(Job('custom'),scene='group')
        with patch('world.buffs.now_local',side_effect=lambda:clock[0]):
            await self.world._run([{'role':'system','content':'固定人物设定'},{'role':'user','content':'使用饮料'}],
                                  ctx={'scene':'group'},session=session,rounds=4)
            self.assertNotIn('【当前效果】',sent[0][0]['content'])
            self.assertNotIn('【当前效果】',sent[2][0]['content'])
            self.assertIn('获得效果',str(sent[1][1:]))
            self.world.state.buffs.add(buff('new'))
            session.resume_version += 1
            await self.world._run([{'role':'system','content':'恢复后的设定'},{'role':'user','content':'新输入'}],
                ctx={'scene':'resume'},session=session,continue_context=True,rounds=2,
                prompt_factory=lambda:[{'role':'system','content':'恢复后的设定'}])
            self.assertEqual(sent[-1][0]['content'].count('【当前效果】'),1)
            self.assertIn('恢复后的设定',sent[-1][0]['content'])
        self.assertNotIn('【当前效果】',str([r for r in session.messages if r['role']=='system']))
