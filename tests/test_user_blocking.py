"""屏蔽通过统一服务生效，验证消息在任何归档和命令处理前丢弃。"""
import json
from pathlib import Path
from types import SimpleNamespace
import tempfile
import unittest
from unittest.mock import AsyncMock, Mock, patch

from world.config import WorldConfig
from world.engine import World
from world.scheduler import IncomingMessage, Scheduler
from world.state import Relationships
from world.tools import Toolbox
from mod.napcat.config import NapCatConfig
from mod.napcat.transport import NapCatTransport
import mod.napcat.mod as napcat


class UserBlockingTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        self.world = World(WorldConfig(root/'brain', root/'room', root/'image', root/'audio', '', '', ''), mod_root=root/'mods')
        self.addAsyncCleanup(self.world.close)
        self.world.relations.owner = 'owner'
        self.world.relations.touch('owner', '管理员')
        self.world.relations.touch('dad', '群友')
        self.world.aliases.bind('napcat:12345:user:67890', 'dad')
        self.code = self.world.ids.person_code('dad')

    async def test_commands_tools_and_persistence_share_canonical_identity(self):
        reply = AsyncMock()
        await self.world.commands.handle('owner', '', '%set_user_blocked '+self.code+' on', reply=reply)
        self.assertTrue(self.world.relations.blocked('dad'))
        self.assertIn('已屏蔽', reply.await_args.args[0])
        restored = Relationships(self.world.cfg.relations_file)
        restored.load()
        self.assertTrue(restored.blocked('dad'))
        toolbox = Toolbox(self.world.state, self.world.room, self.world.memory, self.world.relations)
        toolbox.ids, toolbox.mods = self.world.ids, self.world.mods
        self.assertIn('已取消屏蔽', await toolbox.execute('set_user_blocked', {'who':'napcat:12345:user:67890','blocked':False}))
        self.assertFalse(self.world.relations.blocked('dad'))
        self.assertIn('已屏蔽', await toolbox.execute('set_user_blocked', {'who':self.code,'blocked':True}))
        self.assertTrue(self.world.relations.blocked('dad'))
        self.assertIn('无法唯一', await toolbox.execute('set_user_blocked', {'who':'group:test','blocked':True}))

    async def test_napcat_dispatch_checks_both_permissions_and_calls_core_operation(self):
        self.world.commands.register('napcat','napcat','NapCat 入口')(napcat.command)
        transport = SimpleNamespace(settings=NapCatConfig(enabled=True,self_id='12345'))
        self.world.relations.touch('operator','操作员')['permissions']=['napcat']
        reply = AsyncMock()
        with patch.object(napcat,'_transport',transport):
            await self.world.commands.handle('operator','','%napcat block 67890 on',reply=reply)
            self.assertIn('set_user_blocked 权限',reply.await_args.args[0])
            self.assertFalse(self.world.relations.blocked('dad'))
            await self.world.commands.handle('owner','','%napcat block 67890 on',reply=reply)
            self.assertTrue(self.world.relations.blocked('dad'))
            await self.world.commands.handle('owner','','%napcat block 67890 off',reply=reply)
            self.assertFalse(self.world.relations.blocked('dad'))
            await self.world.commands.handle('owner','','%napcat block abc on',reply=reply)
            self.assertIn('正整数',reply.await_args.args[0])
            await self.world.commands.handle('owner','','%napcat block 12345 on',reply=reply)
            self.assertIn('登录账号',reply.await_args.args[0])

    async def test_napcat_drops_private_and_group_messages_without_records_or_observation(self):
        self.world.relations.set_blocked('dad',True)
        submit = AsyncMock()
        transport = NapCatTransport(self.world,submit,NapCatConfig(enabled=True,self_id='12345',enable_group=True))
        self.world.observe_group_member = Mock()
        self.world.commands.handle = AsyncMock()
        for kind in ('private','group'):
            event={'self_id':12345,'user_id':67890,'post_type':'message','message_type':kind,'group_id':11111,
                   'message_id':1,'message':[{'type':'at','data':{'qq':'12345'}},{'type':'text','data':{'text':'%help 不该记录'}}]}
            await transport.on_message(event)
        submit.assert_not_awaited()
        self.world.commands.handle.assert_not_awaited()
        self.world.observe_group_member.assert_not_called()
        self.assertFalse(transport._seen)
        self.assertFalse(self.world.groups.data)
        self.assertFalse(list(self.world.groups.msg_dir.glob('*.jsonl')))

    async def test_core_queue_and_direct_batch_drop_blocked_users(self):
        self.world.relations.set_blocked('dad',True)
        scheduler = Scheduler(self.world)
        msg = IncomingMessage('napcat:12345:user:67890','不能记录',reply_to='test:target')
        await scheduler.submit(msg)
        self.assertEqual(scheduler.queue.qsize(),0)
        self.world.llm.turn = AsyncMock()
        result = await self.world.on_batch([msg])
        self.assertEqual(result['spoke'],0)
        self.world.llm.turn.assert_not_awaited()
        self.assertFalse(self.world.memory.chat_log(msg.user_id))

    async def test_qq_drops_before_images_dedup_or_commands(self):
        from mod.qq.adapter import QQBot
        self.world.aliases.bind('openid','dad')
        self.world.relations.set_blocked('dad',True)
        client = object.__new__(QQBot)
        client.world = self.world
        client.settings = SimpleNamespace(enable_group=True)
        client._dupe = Mock()
        client._image_marks = AsyncMock()
        client.submit = AsyncMock()
        await client.on_c2c_message_create(SimpleNamespace(author=SimpleNamespace(user_openid='openid')))
        await client._handle_group_message(SimpleNamespace(group_openid='g',author={'member_openid':'openid'}))
        client._dupe.assert_not_called()
        client._image_marks.assert_not_awaited()
        client.submit.assert_not_awaited()

    async def test_web_drops_before_command_and_message_logging(self):
        from world.webchat import WebHub
        self.world.relations.set_blocked('dad',True)
        self.world.commands.handle = AsyncMock()
        hub = object.__new__(WebHub)
        hub.world = self.world
        hub._ok = lambda request:True
        hub._console_identity = lambda body,account:('room','群友','dad')
        hub.submit = AsyncMock()
        class Request(dict):
            json = AsyncMock(return_value={'text':'%help 不记录'})
        result = await hub.handle_say(Request())
        self.assertTrue(json.loads(result.text)['ok'])
        self.world.commands.handle.assert_not_awaited()
        hub.submit.assert_not_awaited()

    async def test_messages_blocked_after_queueing_are_removed_from_drain(self):
        scheduler = Scheduler(self.world)
        msg = IncomingMessage('dad','入队后被屏蔽')
        await scheduler.submit(msg)
        scheduler._buffers[msg.conv] = [msg]
        self.world.relations.set_blocked('dad',True)
        self.assertEqual(scheduler._drain(msg.conv),[])

    async def test_ambiguous_names_are_not_blocked_by_guessing(self):
        self.world.relations.touch('other','群友')
        reply = AsyncMock()
        await self.world.commands.handle('owner','','%set_user_blocked 群友 on',reply=reply)
        self.assertIn('无法唯一',reply.await_args.args[0])
        self.assertFalse(self.world.relations.blocked('dad'))
        self.assertFalse(self.world.relations.blocked('other'))

    async def test_unified_operation_requires_explicit_state_and_removes_old_tools(self):
        names = [row['function']['name'] for row in self.world._schemas('group')]
        self.assertEqual(names.count('set_user_blocked'),1)
        self.assertNotIn('block_user',names)
        self.assertNotIn('unblock_user',names)
        self.assertNotIn('block_user',self.world.commands.commands)
        self.assertNotIn('unblock_user',self.world.commands.commands)
        toolbox = Toolbox(self.world.state,self.world.room,self.world.memory,self.world.relations)
        toolbox.ids,toolbox.mods = self.world.ids,self.world.mods
        for state in ('false',1,None):
            result = await toolbox.execute('set_user_blocked',{'who':self.code,'blocked':state})
            self.assertIn('布尔值',result)
            self.assertFalse(self.world.relations.blocked('dad'))
        reply = AsyncMock()
        await self.world.commands.handle('owner','','%set_user_blocked '+self.code,reply=reply)
        self.assertIn('on|off',reply.await_args.args[0])

    async def test_creating_blocked_profile_does_not_grant_owner_permissions(self):
        self.world.relations.owner = 'unseen-owner'
        self.world.relations.set_blocked('unseen-owner',True)
        self.assertEqual(self.world.relations.get('unseen-owner')['permissions'],[])


if __name__ == '__main__':
    unittest.main()
