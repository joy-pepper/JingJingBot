"""发言含义不出站、受众记录只随真实发送落盘、提及历史有界且不猜测旧回复对象。"""
from copy import deepcopy
from datetime import datetime, timedelta
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import AsyncMock, patch

from world.config import WorldConfig
from world.engine import World
from world.memory import Memory
from world.prompt import build_group_followup_messages, build_messages
from world.scheduler import IncomingMessage
from world.tools import Toolbox


class MessageMeaningTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.emitter = AsyncMock()
        self.world = World(WorldConfig(self.root/'brain', self.root/'room', self.root/'image',
                                      self.root/'audio', '', '', ''), emitter=self.emitter, mod_root=self.root/'mods')
        self.addAsyncCleanup(self.world.close)
        self.world.persona['name'] = '鲸'
        self.world.groups.ensure('g', '本群')
        self.world.groups.ensure('other', '别群')
        self.world.relations.touch_member('g', 'a', '甲')
        self.world.relations.touch_member('g', 'b', '乙')
        self.world.relations.touch_member('other', 'outsider', '别群人')
        self.world.state.data['reply_routes'] = {'group:g':'test:group', 'group:other':'test:other'}
        self.box = Toolbox(self.world.state, self.world.room, self.world.memory, self.world.relations,
                           ctx={'scene':'group', 'conversation':'group:g', 'reply_to':'test:group', 'user_id':'a'})
        self.box.world, self.box.ids, self.box.groups = self.world, self.world.ids, self.world.groups
        self.now = datetime.now().astimezone()
        self.before = self.now - timedelta(seconds=20)
        settings = deepcopy(self.world.context_settings)
        settings['scenes']['group']['prompt'] = {'chat':{'limit':0}, 'group_chat':{'limit':0}}
        self.world.cfg._context_policy = settings

    def trigger(self, users=None):
        return {'users': users or ['a'], 'before':self.before.isoformat(), 'message_ids':['trigger']}

    def build(self, *, trigger=True):
        world = self.world
        return build_messages(world.cfg, world.persona, world.state, world.relations, world.memory, world.room,
                              self.now, scene='group', contact_id='a', conversation='group:g', ids=world.ids,
                              groups=world.groups, preview=True, group_trigger=self.trigger() if trigger else None)

    def incoming(self, uid='a', text='用户此前群发言', *, when=None, message_id='old', gid='g'):
        with patch('world.groups._now', return_value=when or self.before-timedelta(seconds=5)):
            return self.world.groups.log(gid, uid, uid, text, msg_id=message_id)

    def reply(self, text='角色此前回复', *, audience=None, when=None, conv='group:g', meaning='亲近地调侃'):
        self.world.memory.log('say', text, {'conversation':conv, 'meaning':meaning,
                                          'audience':audience if audience is not None else ['a']},
                              dt=when or self.before-timedelta(seconds=4))

    async def test_metadata_travels_with_queue_entry_but_only_text_reaches_transport(self):
        code = self.world.ids.person_code('a')
        result = await self.box.execute('send_message', {'text':'行行行，你最厉害。',
                                        'meaning':'亲近地调侃，不是嫌弃', 'audience':[code]})
        self.assertIn('排队', result)
        self.box.outbox = deepcopy(self.box.outbox)
        self.assertEqual(self.box.outbox, [('test:group','行行行，你最厉害。')])
        self.assertEqual(self.world.memory.chat_log('group:g'), [])
        sent = await self.world._flush_outbox(self.box)
        self.assertEqual(sent, 1)
        self.emitter.assert_awaited_once_with('test:group', '行行行，你最厉害。')
        saved = self.world.memory.chat_log('group:g')[0]
        self.assertEqual(saved['meta']['meaning'], '亲近地调侃，不是嫌弃')
        self.assertEqual(saved['meta']['audience'], ['a'])
        self.assertEqual(saved['text'], '行行行，你最厉害。')

    async def test_outbound_meaning_suffix_is_rejected_and_can_be_retried(self):
        for suffix in ('[含义：开玩笑]', '〔含义:开玩笑〕', '\n  ↳ 内部意图：开玩笑'):
            with self.subTest(suffix=suffix):
                result = await self.box.execute('send_message', {'text':'你又来啦。' + suffix})
                self.assertIn('消息未发送', result)
                self.assertIn('meaning', result)
                self.assertFalse(self.box.outbox)
        self.emitter.assert_not_awaited()
        body = '「[含义：开玩笑]」这句有什么含义？'
        result = await self.box.execute('send_message', {'text':body, 'meaning':'确认解释'})
        self.assertIn('排队', result)
        self.assertEqual(await self.world._flush_outbox(self.box), 1)
        self.emitter.assert_awaited_once_with('test:group', body)

    async def test_failed_delivery_does_not_create_spoken_history_or_audience_record(self):
        self.emitter.side_effect = ConnectionError('模拟失败')
        await self.box.execute('send_message', {'text':'不会真正发出', 'meaning':'测试内部说明',
                                              'audience':[self.world.ids.person_code('a')]})
        with self.assertLogs('world', level='ERROR'):
            self.assertEqual(await self.world._flush_outbox(self.box), 0)
        self.assertFalse(self.world.memory.chat_log('group:g'))
        self.assertFalse(self.world.memory.directed_replies('group:g', ['a'], self.now.isoformat()))

    async def test_all_and_legacy_unmarked_replies_are_not_inferred_as_personal_replies(self):
        self.reply('对全群说的', audience=['all'])
        self.reply('旧回复对象未知', audience=[])
        self.reply('明确对甲说的')
        rows = self.world.memory.directed_replies('group:g', ['a'], self.before.isoformat())
        self.assertEqual([row['text'] for row in rows], ['明确对甲说的'])

    async def test_invalid_audience_and_oversized_meaning_never_queue_or_send(self):
        cases = [{'audience':['all','#0001']}, {'audience':['a','b','c','d']}, {'audience':'all'},
                 {'audience':[self.world.ids.person_code('outsider')]}, {'meaning':'长'*201},
                 {'meaning':42}, {'audience':['不存在的人']}]
        for args in cases:
            with self.subTest(args=args):
                text = await self.box.execute('send_message', dict(text='不能发送', **args))
                self.assertIn('消息未发送', text)
                self.assertFalse(self.box.outbox)
        self.emitter.assert_not_awaited()

    async def test_private_message_keeps_meaning_and_ignores_audience(self):
        self.box.ctx = {'scene':'c2c','conversation':'a','user_id':'a','reply_to':'test:private'}
        result = await self.box.execute('send_message', {'text':'你好', 'meaning':'关心', 'audience':['all']})
        self.assertIn('audience 未应用', result)
        await self.world._flush_outbox(self.box)
        saved = self.world.memory.chat_log('a')[0]
        self.assertEqual(saved['meta']['meaning'], '关心')
        self.assertEqual(saved['meta']['audience'], [])

    async def test_other_group_target_validates_members_in_destination_not_current_group(self):
        code = self.world.ids.person_code('outsider')
        result = await self.box.execute('send_message', {'who':'test:other', 'text':'另一群', 'audience':[code]})
        self.assertIn('排队', result)
        await self.world._flush_outbox(self.box)
        row = self.world.memory.chat_log('group:other')[0]
        self.assertEqual(row['meta']['audience'], ['outsider'])
        self.assertFalse(self.world.memory.chat_log('group:g'))

    async def test_ambiguous_group_nickname_does_not_choose_first_member(self):
        for row in self.world.relations.members['g'].values():
            row['nickname'] = '同名'
        text = await self.box.execute('send_message', {'text':'你好','audience':['同名']})
        self.assertIn('同名', text)
        self.assertFalse(self.box.outbox)

    async def test_queue_metadata_never_crosses_legacy_tuple_or_duplicate_text_messages(self):
        for meaning in ('第一句意图','第二句意图'):
            await self.box.execute('send_message', {'text':'相同正文','meaning':meaning,'audience':['a']})
        self.box.outbox.insert(1, ('test:group','相同正文'))
        await self.world._flush_outbox(self.box)
        rows = self.world.memory.chat_log('group:g')
        self.assertEqual([row['meta']['meaning'] for row in rows], ['第一句意图','','第二句意图'])

    async def test_related_history_is_compact_and_uses_unhandled_group_messages_and_directed_replies(self):
        self.incoming()
        self.reply()
        text = self.build()[0]['content']
        self.assertIn('【本群相关历史｜甲 '+self.world.ids.person_code('a')+'】', text)
        history = text.split('【本群相关历史',1)[1].split('【这个群】',1)[0]
        self.assertIn('甲 '+self.world.ids.person_code('a')+'：用户此前群发言', history)
        self.assertIn('鲸→'+self.world.ids.person_code('a')+'：角色此前回复\n  ↳ 内部意图：亲近地调侃', history)
        self.assertEqual(sum('用户此前群发言' in line for line in history.splitlines()), 1)
        self.assertIn('并非实际发送给用户的内容', text)
        self.assertFalse(self.world.memory.chat_log('group:g',kind='msg'))

    async def test_nonmention_session_does_not_add_history_even_when_body_contains_at(self):
        self.incoming(text='@角色 的普通文字')
        self.reply()
        self.assertNotIn('【本群相关历史', self.build(trigger=False)[0]['content'])

    async def test_related_history_rejects_other_group_other_audience_future_and_current_batch(self):
        self.incoming(text='有效旧发言')
        self.incoming(text='当前批次不能再显示',message_id='trigger')
        self.incoming(text='未来群消息',when=self.before+timedelta(seconds=1),message_id='future')
        self.incoming(text='别群发言',gid='other')
        self.reply('乙的回复',audience=['b'])
        self.reply('全群的回复',audience=['all'])
        self.reply('未来回复',when=self.before+timedelta(seconds=1))
        text = self.build()[0]['content'].split('【本群相关历史',1)[1].split('【这个群】',1)[0]
        self.assertIn('有效旧发言',text)
        for hidden in ('当前批次不能再显示','未来群消息','别群发言','乙的回复','全群的回复','未来回复'):
            self.assertNotIn(hidden,text)

    async def test_recent_dialogue_and_group_followup_display_meaning_on_a_separate_line(self):
        self.reply('已有最近对话中的回复')
        self.incoming(text='已有近期群窗口的发言')
        settings = self.world.cfg._context_policy
        settings['scenes']['group']['prompt'].update(chat={'limit':10},group_chat={'limit':20})
        text = self.build()[0]['content']
        reply = '已有最近对话中的回复\n  ↳ 内部意图：亲近地调侃'
        self.assertIn(reply,text)
        self.assertNotIn('【本群相关历史',text)
        self.assertEqual(text.count('已有最近对话中的回复'),1)
        followup = build_group_followup_messages(self.world, 'g', [], 'group:g', now=self.now)
        self.assertIn(reply, followup[-1]['content'])

    async def test_extra_history_and_meaning_have_independent_limits_and_total_budget(self):
        for index in range(12):
            self.incoming(text='用户内容'+str(index)+'长'*300,message_id=str(index),
                          when=self.before-timedelta(seconds=20-index))
            self.reply('回复'+str(index)+'长'*300,meaning='含义'*100,
                       when=self.before-timedelta(seconds=19.5-index))
        limits = self.world.cfg._context_policy['scenes']['group']['prompt']
        limits['mention_history'] = {'max_chars':50,'meaning_chars':10,'max_total_chars':400}
        text = self.build()[0]['content']
        history = text[text.index('【本群相关历史'):].split('【场景】',1)[0]
        self.assertLessEqual(len(history.rstrip()),400)
        self.assertIn('…（截取）',history)
        self.assertIn('较早记录已省略',history)
        self.assertNotIn('用户内容0',history)

    async def test_refresh_keeps_original_mention_boundary(self):
        self.incoming()
        messages = self.build()
        self.incoming(text='触发之后的新消息',when=self.now,message_id='later')
        self.reply('触发之后的新回复',when=self.now)
        history = messages.refresh(self.world)[0]['content'].split('【本群相关历史',1)[1].split('【这个群】',1)[0]
        self.assertIn('用户此前群发言',history)
        self.assertNotIn('触发之后的新',history)

    async def test_engine_preserves_real_mention_source_and_only_triggers_on_structured_flag(self):
        for mention in (False,True):
            message = IncomingMessage('a','@角色 你好','甲','group',reply_to='test:group',
                                      conversation='group:g',mention=mention,message_id='source',ts=self.now.timestamp())
            runner = AsyncMock(return_value=({},self.box,0))
            with patch.object(self.world,'_run',runner), patch.object(self.world,'_record'):
                await self.world.on_batch([message])
            recipe = runner.await_args.args[0].recipe
            self.assertEqual(bool(recipe['group_trigger']),mention)
            saved = self.world.memory.chat_log('group:g',kind='msg')[-1]
            self.assertEqual(saved['meta']['message_id'],'source')
            self.assertEqual(saved['meta']['mention'],mention)

    async def test_metadata_and_audience_index_survive_database_reopen(self):
        self.reply()
        self.world.memory._chat.commit()
        reader = Memory(self.world.cfg.brain_dir)
        try:
            rows = reader.directed_replies('group:g',['a'],self.before.isoformat())
            self.assertEqual(rows[0]['meta']['meaning'],'亲近地调侃')
        finally:
            reader.close()

    async def test_old_six_column_chat_table_migrates_without_replaying_or_inventing_metadata(self):
        brain = self.root/'legacy'
        (brain/'memory').mkdir(parents=True)
        table = self.world.memory._chat_table('group:legacy')
        db = sqlite3.connect(str(brain/'memory'/'chat.db'))
        db.execute('CREATE TABLE conversations (conversation TEXT PRIMARY KEY,scene TEXT,table_name TEXT,updated_at REAL)')
        db.execute('INSERT INTO conversations VALUES(?,?,?,?)',('group:legacy','group',table,0))
        db.execute('CREATE TABLE "%s" (id INTEGER PRIMARY KEY,ts TEXT,kind TEXT,role TEXT,speaker TEXT,text TEXT)'%table)
        db.execute('INSERT INTO "%s" VALUES(1,?,?,?,?,?)'%table,
                   (self.before.isoformat(),'say','assistant','旧称呼','旧正文'))
        db.commit()
        db.close()
        reader = Memory(brain)
        try:
            rows = reader.chat_log('group:legacy')
            self.assertEqual([row['text'] for row in rows],['旧正文'])
            self.assertNotIn('meaning',rows[0]['meta'])
            self.assertFalse(reader.directed_replies('group:legacy',['a'],self.now.isoformat()))
        finally:
            reader.close()

    async def test_multiple_mentioners_share_limits_without_losing_one_person_to_a_flood(self):
        for index in range(12):
            self.incoming(uid='a', text='甲的历史'+str(index), message_id='a'+str(index),
                          when=self.before-timedelta(seconds=15-index))
        self.incoming(uid='b', text='乙唯一的历史',message_id='b',when=self.before-timedelta(seconds=20))
        world = self.world
        messages = build_messages(world.cfg,world.persona,world.state,world.relations,world.memory,world.room,
                                  self.now,scene='group',conversation='group:g',ids=world.ids,groups=world.groups,
                                  preview=True,group_trigger=self.trigger(['a','b']))
        history = messages[0]['content'].split('【本群相关历史',1)[1].split('【场景】',1)[0]
        self.assertIn('乙唯一的历史',history)
        self.assertEqual(sum('甲的历史' in row for row in history.splitlines()),3)

    async def test_zero_budgets_hide_supplement_and_internal_meaning_without_hiding_text(self):
        self.incoming()
        self.reply('保留正文')
        policy = self.world.cfg._context_policy['scenes']['group']['prompt']
        policy.update(chat={'limit':10,'meaning_chars':0},mention_history={'max_total_chars':0})
        text = self.build()[0]['content']
        self.assertNotIn('【本群相关历史',text)
        recent = text.split('【最近的对话】',1)[1].split('<|',1)[0]
        self.assertIn('保留正文',recent)
        self.assertNotIn('↳ 内部意图：',recent)

    async def test_user_message_metadata_cannot_be_rendered_as_character_meaning(self):
        self.world.memory.log('msg','用户正文',{'conversation':'group:g','user_id':'a','who':'甲',
                                              'meaning':'不应成为角色的意图说明'},dt=self.before)
        self.world.cfg._context_policy['scenes']['group']['prompt']['chat'] = {'limit':10}
        recent = self.build()[0]['content'].split('【最近的对话】',1)[1].split('<|',1)[0]
        self.assertIn('用户正文',recent)
        self.assertNotIn('↳ 内部意图：',recent)


if __name__ == '__main__':
    unittest.main()
