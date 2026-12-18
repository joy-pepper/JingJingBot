"""验证真实提示词入口与关系写入回执；不接触运行中的角色档案或模型。"""
from copy import deepcopy
from datetime import datetime
from pathlib import Path
import tempfile
import unittest
from unittest.mock import AsyncMock, patch

from world.config import WorldConfig
from world.engine import World
from world.prompt import build_messages, build_group_followup_messages
from world.scheduler import IncomingMessage
from world.state import Relationships
from world.tools import Toolbox


class RelationshipContextTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.world = World(WorldConfig(self.root/'brain', self.root/'room', self.root/'image',
                                      self.root/'audio', '', '', ''), mod_root=self.root/'mods')
        self.addAsyncCleanup(self.world.close)
        self.world.persona['name'] = '鲸'
        self.rel = self.world.relations
        self.rel.items = [{'user_id':'owner', 'nickname':'爸爸', 'tags':['管理员'], 'closeness':99, 'trust':98}]
        self.rel.owner = 'owner'
        self.rel.members = {
            'other': {'member': {'user_id':'member', 'nickname':'别群称呼', 'tags':['不可混入的别群标签']}},
            'here': {'member': {'user_id':'member', 'nickname':'Null', 'tags':['角色想叫对方妈妈'],
                                'notes':['角色期待该用户的拥抱'], 'familiarity':70},
                     'second': {'user_id':'second', 'nickname':'另一人', 'tags':['角色对该用户保持距离'],
                                'notes':['不要把别人的关系套到这个用户上'], 'familiarity':10}}}
        self.world.groups.ensure('here', '本群')
        self.world.groups.ensure('other', '别群')
        self.box = Toolbox(self.world.state, self.world.room, self.world.memory, self.rel,
                           ctx={'scene':'group', 'conversation':'group:here', 'user_id':'member', 'reply_to':'group:here'})
        self.box.world, self.box.ids, self.box.groups = self.world, self.world.ids, self.world.groups

    def build(self, scene='group', **kwargs):
        world = self.world
        return build_messages(world.cfg, world.persona, world.state, self.rel, world.memory, world.room,
                              datetime.now().astimezone(), scene=scene, contact_id='member',
                              conversation='group:here' if scene == 'group' else 'member',
                              ids=world.ids, groups=world.groups, preview=True, **kwargs)

    def persisted(self):
        relations = Relationships(self.rel.people_path)
        relations.load()
        return relations

    async def test_group_profiles_are_scoped_and_each_batch_speaker_has_own_subject(self):
        text = self.build(contact_ids=['member', 'second'])[0]['content']
        self.assertIn('### 本次发言用户资料', text)
        self.assertIn('资料对象：Null '+self.world.ids.person_code('member'), text)
        self.assertIn('资料对象：另一人 '+self.world.ids.person_code('second'), text)
        self.assertIn('- 角色想叫对方妈妈', text)
        self.assertIn('- 角色期待该用户的拥抱', text)
        self.assertIn('记录视角：鲸（当前模拟角色）', text)
        self.assertNotIn('不可混入的别群标签', text)
        self.assertNotIn('别群称呼', text)

    async def test_group_global_identity_keeps_global_relationship_and_group_statistics(self):
        self.rel.items.append({'user_id':'member', 'nickname':'全局名', 'tags':['全局标签'],
                               'notes':['全局备注'], 'closeness':80, 'trust':60})
        text = self.build()[0]['content']
        self.assertIn('资料对象：全局名', text)
        self.assertIn('亲近度：80', text)
        self.assertIn('信任度：60', text)
        self.assertIn('群内熟悉度：70', text)
        self.assertIn('群昵称：Null', text)
        self.assertIn('- 全局备注', text)
        self.assertNotIn('角色期待该用户的拥抱', text)

    async def test_recent_speakers_do_not_duplicate_current_speaker_tags(self):
        self.world.groups.log('here', 'member', 'Null', '消息')
        self.world.groups.log('here', 'second', '另一人', '消息')
        self.world.groups.log('here', 'member', 'Null', '又一条消息')
        text = self.build()[0]['content']
        recent = text.split('### 近期发言者', 1)[1].split('【群里的最近消息】', 1)[0]
        self.assertIn('Null '+self.world.ids.person_code('member')+'，详见本次发言用户资料', recent)
        self.assertNotIn('角色想叫对方妈妈', recent)
        self.assertIn('- 角色对该用户保持距离', recent)
        self.assertNotIn('不要把别人的关系套到这个用户上', recent)

    async def test_private_and_voice_summaries_bound_lists_and_separate_group_scopes(self):
        target = self.rel.members['here']['member']
        target['tags'] = ['标签'+str(i) for i in range(12)]
        target['notes'] = ['备注'+str(i)+'长'*100 for i in range(10)]
        target['events'] = [{'at':'2026-12-01T12:00:00+08:00','text':'事件'+str(i)} for i in range(10)]
        for scene in ('c2c', 'dialogue'):
            text = self.build(scene)[0]['content']
            self.assertIn('### 当前交互用户资料', text)
            self.assertIn('各群资料分开展示', text)
            self.assertIn('另有 6 条未显示', text)
            self.assertIn('另有 7 条较早事件未显示', text)
            self.assertIn('已截断', text)
            self.assertNotIn('- 标签6', text)
            self.assertNotIn('- 亲近度：0', text)

    async def test_refresh_keeps_batch_subjects_but_reads_new_relationships(self):
        messages = self.build(contact_ids=['member', 'second'])
        self.rel.members['here']['second']['notes'] = ['恢复时的新备注']
        text = messages.refresh(self.world)[0]['content']
        self.assertIn('资料对象：另一人', text)
        self.assertIn('- 恢复时的新备注', text)
        self.assertNotIn('不可混入的别群标签', text)

    async def test_engine_passes_all_batch_participants_and_uses_current_group_names(self):
        batch = [IncomingMessage(user_id=uid, nickname='外部名字', text='你好', scene='group', conversation='group:here')
                 for uid in ('owner', 'member', 'second')]
        runner = AsyncMock(return_value=({}, self.box, 0))
        with patch.object(self.world, '_run', runner), patch.object(self.world, '_record'):
            await self.world.on_batch(batch)
        messages = runner.await_args.args[0]
        self.assertEqual(messages.recipe['contact_ids'], ['owner', 'member', 'second'])
        self.assertIn('资料对象：另一人', messages[0]['content'])
        self.assertEqual([row.nickname for row in batch], ['爸爸', 'Null', '另一人'])

    async def test_followup_gets_bounded_scoped_tags_and_note_without_invented_trust(self):
        member = self.rel.members['here']['member']
        member['tags'] += ['第二标签', '不显示的第三标签']
        member['notes'] += ['本次跟进读取这条新备注']
        row = self.world.groups.log('here', 'member', 'Null', '你好')
        messages = build_group_followup_messages(self.world, 'here', [row], 'group:here')
        text = messages[0]['content']
        self.assertIn('本次新消息发言者关系摘要', text)
        self.assertIn('- 角色想叫对方妈妈', text)
        self.assertIn('- 本次跟进读取这条新备注', text)
        self.assertNotIn('不显示的第三标签', text)
        self.assertNotIn('不可混入的别群标签', text)
        self.assertNotIn('- 信任度：0', text)
        self.assertIn('不意味着必须回复', text)
        self.assertIn('【最后发言者】Null '+self.world.ids.person_code('member'), messages[-1]['content'])

    async def test_note_receipt_reports_persisted_tag_cap_and_duplicate_not_requested_changes(self):
        member = self.rel.members['here']['member']
        member['tags'] = ['旧标签'+str(i) for i in range(8)]
        text = await self.box.execute('note_relationship', {'tags':['旧标签0', '被上限拒绝的新标签']})
        self.assertIn('资料对象：Null '+self.world.ids.person_code('member'), text)
        self.assertIn('1 个请求标签已存在', text)
        self.assertIn('1 个新标签因 8 条上限未保存', text)
        self.assertNotIn('实际新增的标签', text)
        self.assertEqual(self.persisted().members['here']['member']['tags'], member['tags'])

    async def test_note_receipt_returns_saved_note_and_retention_instead_of_full_requested_text(self):
        member = self.rel.members['here']['member']
        member['notes'] = ['旧备注'+str(i) for i in range(12)]
        note = '新'*120+'未保存的尾巴'
        text = await self.box.execute('note_relationship', {'tags':['新关系'], 'note':note})
        self.assertIn('实际新增的标签（原文）\n\n- 新关系', text)
        self.assertIn('实际新增的备注（原文）\n\n- '+'新'*120, text)
        self.assertIn('超出部分未保存', text)
        self.assertIn('较早记录已移出', text)
        self.assertNotIn('未保存的尾巴', text)
        saved = self.persisted().members['here']['member']
        self.assertEqual(saved['notes'][-1], '新'*120)
        self.assertEqual(len(saved['notes']), 12)

    async def test_adjust_defaults_to_current_user_not_group_reply_address(self):
        text = await self.box.execute('adjust_relationship', {'closeness_delta':50, 'trust_delta':10})
        self.assertIn('群内熟悉度：70 → 100（已达上限）', text)
        self.assertIn('trust_delta 未应用', text)
        self.assertNotIn('信任度：0 → 10', text)
        self.assertEqual(self.persisted().members['here']['member']['familiarity'], 100)
        self.assertNotIn('trust', self.rel.members['here']['member'])

    async def test_global_adjust_receipt_does_not_mislabel_global_as_member(self):
        self.rel.items[0]['is_member'] = True
        self.box.ctx['user_id'] = 'owner'
        text = await self.box.execute('adjust_relationship', {'closeness_delta':5, 'trust_delta':-250})
        self.assertIn('全局用户资料', text)
        self.assertIn('亲近度：99 → 100（已达上限）', text)
        self.assertIn('信任度：98 → -100（已达下限）', text)
        self.assertNotIn('群内熟悉度', text)

    async def test_protected_owner_name_and_actual_addition_are_both_reported(self):
        self.box.ctx['user_id'] = 'owner'
        text = await self.box.execute('note_relationship', {'nickname':'不允许的名字', 'tags':['新标签']})
        self.assertIn('管理员称呼受保护', text)
        self.assertIn('实际新增的标签（原文）\n\n- 新标签', text)
        self.assertEqual(self.persisted().items[0]['nickname'], '爸爸')

    async def test_profile_only_in_another_group_cannot_be_written_in_current_group(self):
        self.box.ctx['conversation'] = 'group:missing'
        original = deepcopy(self.rel.members)
        for tool in ('note_relationship', 'adjust_relationship'):
            result = await self.box.execute(tool, {'note':'不应写入'})
            self.assertIn('群里没见过这个人', result)
        self.assertEqual(original, self.rel.members)

    async def test_member_name_write_resolves_current_group_and_returns_short_id(self):
        self.box.ctx['user_id'] = 'owner'
        text = await self.box.execute('note_relationship', {'who':'Null', 'note':'本群新增备注'})
        self.assertIn('资料对象：Null '+self.world.ids.person_code('member'), text)
        self.assertIn('- 本群新增备注', text)
        self.assertEqual(self.persisted().members['here']['member']['notes'][-1], '本群新增备注')
        self.assertNotIn('本群新增备注', self.rel.members['other']['member'].get('notes', []))

    async def test_ambiguous_write_does_not_select_first_user_or_change_data(self):
        self.rel.members['here']['second']['nickname'] = 'Null同名'
        original = deepcopy(self.rel.members)
        for tool in ('note_relationship', 'adjust_relationship'):
            text = await self.box.execute(tool, {'who':'Null', 'note':'不应写入'})
            self.assertIn('未修改关系资料；请先消歧', text)
            self.assertIn(self.world.ids.person_code('second'), text)
        self.assertEqual(original, self.rel.members)

    async def test_group_route_cannot_be_created_as_person_by_relationship_tools(self):
        self.box.ctx.pop('user_id')
        for tool in ('note_relationship', 'adjust_relationship'):
            text = await self.box.execute(tool, {'note':'不应创建用户'})
            self.assertIn('不能使用群发送地址', text)
        self.assertFalse(any(row['user_id'] == 'group:here' for row in self.rel.items))

    async def test_raw_internal_user_id_is_resolved_before_nickname_matching(self):
        text = await self.box.execute('note_relationship', {'who':'owner', 'note':'明确用户ID'})
        self.assertIn('资料对象：爸爸 '+self.world.ids.person_code('owner'), text)
        self.assertEqual(self.persisted().items[0]['notes'], ['明确用户ID'])

    async def test_group_and_followup_person_counts_are_bounded_and_latest_speaker_is_retained(self):
        rows = []
        for index in range(10):
            uid = 'visitor'+str(index)
            self.rel.members['here'][uid] = {'user_id':uid, 'nickname':'访客'+str(index),
                                               'tags':['访客标签'+str(index)]}
            rows.append(self.world.groups.log('here', uid, '访客'+str(index), '你好'))
        text = self.build(contact_ids=[row['member'] for row in rows])[0]['content']
        self.assertIn('另有 6 位本次发言用户未注入关系摘要', text)
        recent = text.split('### 近期发言者', 1)[1].split('【群里的最近消息】', 1)[0]
        self.assertEqual(recent.count('#### 资料对象：'), 5)
        self.assertIn('资料对象：访客9', recent)
        self.assertNotIn('资料对象：访客0', recent)
        followup = build_group_followup_messages(self.world, 'here', rows, 'group:here')[0]['content']
        self.assertEqual(followup.count('#### 资料对象：'), 5)
        self.assertIn('资料对象：访客9', followup)
        self.assertIn('另有 5 位新消息发言者未注入关系摘要', followup)


if __name__ == '__main__':
    unittest.main()
