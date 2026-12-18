"""用户关系资料的对象绑定、群范围与有界展示；不读取真实角色数据。"""
from copy import deepcopy
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
import tempfile
import unittest
from unittest.mock import patch

from world.groups import GroupBox
from world.ids import IdBox
from world.state import Relationships
from world.tools import Toolbox


class RelationshipViewTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        self.relations = Relationships(root/'relations'/'people.json')
        self.groups = GroupBox(root)
        self.ids = IdBox(root)
        self.gid = 'channel_account_group_42'
        self.other_gid = 'channel_account_group_99'
        self.owner = 'channel:owner'
        self.target = 'channel:member'
        self.relations.items = [{'user_id':self.owner,'nickname':'爸爸','tags':['管理员'],'closeness':100,'trust':100}]
        self.groups.ensure(self.gid,'测试群')
        self.groups.ensure(self.other_gid,'另一个群')
        self.relations.members = {self.gid:{self.target:{
            'user_id':self.target,'nickname':'Null','tags':['角色想要叫对方妈妈'],
            'notes':['角色希望得到该用户的摸摸和抱抱'],'familiarity':70,'msg_count':42,
            'last_seen':'2020-01-02T03:04:05+08:00'}}}
        self.box = Toolbox(None,None,None,self.relations,ctx={'scene':'group','user_id':self.owner,
                           'conversation':'group:'+self.gid})
        self.box.ids,self.box.groups = self.ids,self.groups
        self.box.world = SimpleNamespace(cfg=None,display_name=lambda:'鲸')

    def test_member_profile_binds_character_target_and_current_user_without_rewriting_data(self):
        original = deepcopy(self.relations.members)
        text = self.box._who_is('Null')
        self.assertIn('## 用户关系档案',text)
        self.assertIn('资料对象：Null '+self.ids.person_code(self.target),text)
        self.assertIn('记录视角：鲸（当前模拟角色）',text)
        self.assertIn('当前交互用户：爸爸 '+self.ids.person_code(self.owner)+'（不是资料对象）',text)
        self.assertIn('不是资料对象的人物卡',text)
        self.assertIn('角色对该用户的标签（原文）\n\n- 角色想要叫对方妈妈',text)
        self.assertIn('### 备注（原文）\n\n- 角色希望得到该用户的摸摸和抱抱',text)
        self.assertIn('群内熟悉度：70',text)
        self.assertEqual(self.relations.members,original)

    def test_group_name_and_full_group_short_id_replace_unusable_prefix(self):
        text = self.box._who_is('Null')
        self.assertIn('资料范围：群成员资料；群：测试群 '+self.ids.group_code(self.gid),text)
        self.assertNotIn(self.gid[:8]+'，',text)

    def test_id_query_uses_current_group_instead_of_first_group_with_same_user(self):
        other = dict(self.relations.members[self.gid][self.target],tags=['另一个群的私有关系'])
        self.relations.members = {self.other_gid:{self.target:other}, **self.relations.members}
        code = self.ids.person_code(self.target)
        text = self.box._who_is(code)
        self.assertIn('角色想要叫对方妈妈',text)
        self.assertNotIn('另一个群的私有关系',text)
        self.box.ctx['conversation'] = 'group:'+self.other_gid
        text = self.box._who_is(code)
        self.assertIn('另一个群的私有关系',text)
        self.assertNotIn('- 角色想要叫对方妈妈',text)

    def test_id_query_does_not_pull_another_group_profile_when_missing_here(self):
        self.box.ctx['conversation'] = 'group:'+self.other_gid
        text = self.box._who_is(self.ids.person_code(self.target))
        self.assertIn('当前群没有这个用户的资料',text)

    def test_global_profile_keeps_global_notes_and_scores_when_matching_group_alias(self):
        self.relations.items.append({'user_id':self.target,'nickname':'全局称呼','tags':['全局标签'],
                                     'notes':['全局关系备注'],'closeness':88,'trust':66,'privacy':'private'})
        text = self.box._who_is('Null')
        self.assertIn('资料对象：全局称呼',text)
        self.assertIn('全局用户资料',text)
        self.assertIn('群昵称：Null',text)
        self.assertIn('亲近度：88',text)
        self.assertIn('信任度：66',text)
        self.assertIn('群内熟悉度：70',text)
        self.assertIn('- 全局标签',text)
        self.assertIn('- 全局关系备注',text)
        self.assertNotIn('角色希望得到该用户的摸摸和抱抱',text)

    def test_ambiguous_members_list_candidates_instead_of_selecting_first(self):
        second = 'channel:other_member'
        self.relations.members[self.gid][second] = {'user_id':second,'nickname':'Null同名',
                                                    'tags':['不能擅自选这个人的标签']}
        text = self.box._who_is('Null')
        self.assertIn('找到 2 个候选',text)
        self.assertIn(self.ids.person_code(self.target),text)
        self.assertIn(self.ids.person_code(second),text)
        self.assertNotIn('资料对象：',text)
        self.assertNotIn('不能擅自选这个人的标签',text)

    def test_empty_query_can_find_group_members_without_global_contacts(self):
        self.relations.items = []
        text = self.box._who_is('')
        self.assertIn('最近用户资料',text)
        self.assertIn('Null '+self.ids.person_code(self.target),text)

    def test_same_user_in_multiple_groups_is_shown_in_separate_scopes(self):
        self.relations.members[self.other_gid] = {self.target:dict(
            self.relations.members[self.gid][self.target],tags=['另一个群的关系'])}
        self.box.ctx['conversation'] = self.owner
        text = self.box._who_is(self.ids.person_code(self.target))
        self.assertIn('同一用户有 2 份群成员资料',text)
        self.assertIn('测试群 '+self.ids.group_code(self.gid),text)
        self.assertIn('另一个群 '+self.ids.group_code(self.other_gid),text)
        self.assertEqual(text.count('## 用户关系档案'),2)

    def test_lookup_and_interaction_times_are_distinct_without_inventing_update_time(self):
        now = datetime(2026,12,8,1,2,3).astimezone()
        with patch('world.tools.datetime') as clock:
            clock.now.return_value = now
            text = self.box._who_is('Null')
        self.assertIn('查询时间：2026-12-08 01:02:03',text)
        self.assertIn('最近互动：2020-01-02',text)
        self.assertNotIn('修改时间',text)

    def test_long_records_are_bounded_and_omissions_are_explicit(self):
        member = self.relations.members[self.gid][self.target]
        member['tags'] = ['标签'+str(n)+'\n'+'长'*2000 for n in range(30)]
        member['notes'] = ['备注'+str(n)+'\n'+'记'*2000 for n in range(30)]
        member['events'] = [{'at':'2020-01-02T03:04:05+08:00','kind':'互动','text':'事件'+str(n)} for n in range(12)]
        original = deepcopy(member)
        text = self.box._who_is('Null')
        self.assertIn('已截断',text)
        self.assertIn('另有 24 条未显示',text)
        self.assertIn('另有 22 条未显示',text)
        self.assertIn('另有 7 条较早事件未显示',text)
        self.assertLess(len(text),4000)
        self.assertIn('\n  长',text)
        self.assertEqual(member,original)


if __name__ == '__main__':
    unittest.main()
