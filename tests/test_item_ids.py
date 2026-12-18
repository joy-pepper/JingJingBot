"""物品实例身份贯通：列表、投递、使用、合拆和定位，不运行真实模型。"""
import json
from pathlib import Path
from types import SimpleNamespace
import tempfile
import unittest
from unittest.mock import patch

from world import items
from world.commands import _send_item
from world.config import WorldConfig
from world.engine import World, strip_ids
from world.room import Room, RoomError
from world.tools import Toolbox


class ItemIDTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        tmp=tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root=Path(tmp.name)
        self.world=World(WorldConfig(self.root/'brain',self.root/'room',self.root/'image',self.root/'audio','','',''),mod_root=self.root/'mods')
        self.addAsyncCleanup(self.world.close)
        self.room=self.world.room
        self.tb=Toolbox(self.world.state,self.room,self.world.memory,self.world.relations,ctx={'scene':'c2c','conversation':'dad'})

    def item(self,path='饼干.item',**changes):
        target=self.room.root/path
        data=dict(name='饼干',stackable=False,uses=1,id='a001',position=[300,300])
        data.update(changes)
        data=items.save(target,data)
        return target,data

    async def test_listing_check_and_use_share_same_id_and_consumed_id_cannot_hit_replacement(self):
        path,old=self.item()
        token=items.short_id(old)
        self.assertIn(token,self.room.index_text())
        self.assertIn(token,await self.tb.execute('item_check',{'where':token}))
        used=await self.tb.execute('item_use',{'where':token})
        self.assertIn('用了',used)
        self.assertIn(token,used)
        self.assertIn('用完了',used)
        self.assertFalse(path.exists())
        items.spawn(self.room.root,'',{'name':'饼干','stackable':False,'uses':1,'id':old['id']})
        new=items.load(path)
        self.assertNotEqual(new['id'],old['id'])
        missing=await self.tb.execute('item_use',{'where':token})
        self.assertIn('没有这个物品',missing)
        self.assertIn(items.short_id(new),missing)
        self.assertEqual(items.load(path)['uses'],1)

    async def test_ambiguous_name_returns_choices_without_consuming_either(self):
        first,a=self.item('盒子/饼干.item')
        second,b=self.item('邮箱/饼干_2.item',id='b002')
        result=await self.tb.execute('item_use',{'where':'饼干'})
        self.assertIn('多个同名',result)
        self.assertIn(items.short_id(a),result)
        self.assertIn(items.short_id(b),result)
        self.assertTrue(first.exists() and second.exists())
        self.assertEqual(items.find(self.room.root,'邮箱/饼干_2.item'),second)
        self.assertEqual(items.find(self.room.root,'邮箱/饼干_2'),second)
        result=await self.tb.execute('item_use',{'where':items.short_id(b)})
        self.assertIn(items.short_id(b),result)
        self.assertTrue(first.exists())
        self.assertFalse(second.exists())

    def test_old_item_missing_id_gets_persistent_id_without_losing_unknown_fields(self):
        path=self.room.root/'旧物品.item'
        path.write_text(json.dumps({'name':'旧饼干','custom_legacy':{'keep':True}}),encoding='utf-8')
        first=items.load(path)
        second=items.load(path)
        self.assertEqual(first['id'],second['id'])
        self.assertEqual(json.loads(path.read_text(encoding='utf-8'))['custom_legacy'],{'keep':True})
        self.assertIn(items.short_id(first),self.room.index_text())

    def test_existing_duplicate_ids_are_repaired_stably(self):
        _,a=self.item('甲.item')
        path,b=self.item('乙.item')
        rows=items.ensure_ids(self.room.root)
        self.assertEqual(len({d['id'] for _,d in rows}),2)
        before={p.name:d['id'] for p,d in rows}
        self.assertEqual(before,{p.name:d['id'] for p,d in items.ensure_ids(self.room.root)})

    def test_split_issues_new_id_and_merge_reports_surviving_and_consumed_ids(self):
        path,a=self.item(stackable=True,amount=5)
        output=items.split(self.room.root,items.short_id(a),2)
        rows=items.list_items(self.room.root)
        self.assertEqual(len(rows),2)
        other=next(row for row in rows if row['id']!=a['id'])
        self.assertIn(items.short_id(a),output)
        self.assertIn('#i'+other['id'],output)
        self.assertEqual(items.load(path)['amount'],3)
        merged=items.combine(self.room.root,items.short_id(a),'#i'+other['id'])
        self.assertIn(items.short_id(a),merged)
        self.assertIn('#i'+other['id'],merged)
        self.assertEqual(items.load(path)['amount'],5)
        self.assertIsNone(items.find(self.room.root,'#i'+other['id']))

    async def test_move_rename_and_position_keep_identity(self):
        _,a=self.item()
        token=items.short_id(a)
        (self.room.root/'箱子').mkdir()
        moved=await self.tb.execute('item_move',{'where':token,'to':'箱子','x':300,'y':300})
        self.assertIn(token,moved)
        self.assertEqual(items.find(self.room.root,token),self.room.root/'箱子'/'饼干.item')
        renamed=await self.tb._item_rename({'where':token,'name':'新饼干'})
        self.assertIn(token,renamed)
        positioned=await self.tb.execute('set_position',{'target':token,'x':400,'y':300})
        self.assertIn(token,positioned)
        self.assertEqual(items.load(items.find(self.room.root,token))['id'],a['id'])

    async def test_moving_successive_splits_keeps_all_coins_and_positions(self):
        stack_path, stack = self.item(
            '箱子/鲸鲸币.item', name='鲸鲸币', stackable=True, amount=4)
        source = stack_path.with_name('鲸鲸币(2).item')
        positions = {}
        for x in (500, 550, 600):
            split = await self.tb.execute('item_split', {'where': items.short_id(stack), 'count': 1})
            token = items.short_id(items.load(source))
            self.assertIn(token, split)
            receipt = await self.tb.execute('item_move', {'where': token, 'to': '/', 'x': x, 'y': 300})
            self.assertIn('移好了', receipt)
            self.assertIn(token, receipt)
            moved = items.find(self.room.root, token)
            self.assertEqual(moved.parent, self.room.root)
            self.assertIn(moved.name, receipt)
            self.assertFalse(source.exists())
            positions[token] = [x, 300]

        self.assertEqual(items.load(stack_path)['amount'], 1)
        self.assertEqual(len(list(self.room.root.glob('鲸鲸币*.item'))), 3)
        for token, position in positions.items():
            moved = items.load(items.find(self.room.root, token))
            self.assertEqual(moved['name'], '鲸鲸币')
            self.assertEqual(moved['amount'], 1)
            self.assertEqual(moved['position'], position)

        original_path = items.find(self.room.root, token)
        await self.tb.execute('item_move', {'where': token, 'x': 620, 'y': 320})
        self.assertEqual(items.find(self.room.root, token), original_path)
        self.assertEqual(items.load(original_path)['position'], [620, 320])

    def test_room_move_rejects_existing_item_path(self):
        source, _ = self.item('箱子/饼干.item')
        target, _ = self.item('饼干.item', id='b002')
        original_source, original_target = source.read_bytes(), target.read_bytes()
        with self.assertRaisesRegex(RoomError, '目标已存在物品'):
            self.room.move('箱子/饼干.item', '饼干.item')
        self.assertEqual(source.read_bytes(), original_source)
        self.assertEqual(target.read_bytes(), original_target)

    def test_delivery_ledger_event_and_reply_include_actual_new_instance_id(self):
        router=SimpleNamespace(world=self.world)
        result=_send_item(router,{'name':'饼干','id':'copied','stackable':False},'寄件人')
        path=next((self.room.root/'邮箱').glob('*.item'))
        actual=items.load(path)
        token=items.short_id(actual)
        self.assertNotEqual(actual['id'],'copied')
        self.assertIn(token,result)
        ledger=(self.room.root/'邮箱'/'物品记录（自动）.md').read_text(encoding='utf-8')
        self.assertIn(token,ledger)
        self.assertIn(token,self.room.check_path('邮箱'))

    def test_issued_ids_are_not_recycled_after_delete_and_restart(self):
        path,a=self.item(id='deadbeef')
        items.ensure_ids(self.room.root)
        path.unlink()
        Room(self.room.root)
        with patch('world.items.secrets.token_hex',side_effect=['deadbeef','1234abcd']):
            self.assertEqual(items.new_id(self.room.root),'1234abcd')
        self.assertNotIn('.item_ids.json',self.room.index_text())

    def test_room_scene_and_legacy_id_addressing(self):
        path,a=self.item()
        self.assertEqual(items.find(self.room.root,'#a001'),path)
        self.assertEqual(items.find(self.room.root,items.label(a)),path)
        entry=self.room.scene()['items'][0]
        self.assertEqual(entry['id'],a['id'])
        self.assertIn(items.short_id(a),entry['label'])
        self.assertNotIn('#ia001',strip_ids('用了 #ia001 这件物品'))

    def test_corrupted_item_does_not_display_random_fake_id(self):
        path=self.room.root/'坏物品.item'
        path.write_text('[]',encoding='utf-8')
        self.assertIsNone(items.load(path))
        self.assertIn('物品损坏，无法读取短 ID',self.room.index_text())

    def test_lookup_stays_inside_visible_room(self):
        self.item('.hidden/私有.item')
        outside=self.root/'outside.item'
        outside.write_text('{"name":"外部文件"}',encoding='utf-8')
        self.assertIsNone(items.find(self.room.root,'.hidden/私有.item'))
        self.assertIsNone(items.find(self.room.root,'../outside.item'))
        self.assertNotIn('id',json.loads(outside.read_text(encoding='utf-8')))


if __name__=='__main__':
    unittest.main()
