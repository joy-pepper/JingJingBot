"""NapCat 图片与引用的真实入库、会话隔离、故障降级与禁止出站 @。"""
import asyncio
import base64
from dataclasses import replace
from datetime import datetime
import json
from pathlib import Path
from types import SimpleNamespace
import tempfile
import unittest
from unittest.mock import AsyncMock, Mock

from aiohttp import web

from config import ConfigError
from mod.napcat.config import NapCatConfig
from mod.napcat.transport import NapCatTransport
from world.aliases import AliasBox
from world.groups import GroupBox
from world.ids import IdBox
from world.imagestore import ImageError, ImageStore
from world.tools import Toolbox


# 一张真实的 1x1 PNG；下载和图片仓库都走生产代码，不访问真实 QQ 或识图 API。
PNG = base64.b64decode('iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+aZ1sAAAAASUVORK5CYII=')


class NapCatMediaTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.blocked = set()
        self.vlm = SimpleNamespace(enabled=True, describe=AsyncMock(return_value={"desc": "一张测试图", "text": "测试文字"}))
        self.world = SimpleNamespace(
            aliases=AliasBox(self.root), groups=GroupBox(self.root), ids=IdBox(self.root),
            relations=SimpleNamespace(get=lambda key: None, blocked=lambda key: key in self.blocked),
            display_name=lambda: "鲸", observe_group_member=Mock(),
            commands=SimpleNamespace(handle=AsyncMock(return_value=False)), state=SimpleNamespace(data={}),
            images=ImageStore(self.root/'image', self.vlm),
        )
        self.settings = NapCatConfig(enabled=True, self_id="12345", enable_group=True)
        self.submit = AsyncMock()
        self.client = NapCatTransport(self.world, self.submit, self.settings)
        self.client.rpc = AsyncMock()
        self.addAsyncCleanup(self.client.close)

    def event(self, mid=1, *, group=True, sender=67890, message=None):
        row = dict(post_type="message", self_id=12345, user_id=sender, message_id=mid,
                   message_type="group" if group else "private", time=1796350000,
                   sender={"nickname": "朋友"}, message=message or [{"type":"text", "data":{"text":"你好"}}])
        if group:
            row['group_id'] = 24680
        return row

    async def image_server(self):
        app = web.Application()
        async def image(request):
            return web.Response(body=PNG, content_type='image/png')
        app.router.add_get('/image', image)
        runner = web.AppRunner(app)
        await runner.setup()
        site = web.TCPSite(runner, '127.0.0.1', 0)
        await site.start()
        self.addAsyncCleanup(runner.cleanup)
        return 'http://127.0.0.1:%s/image' % runner.addresses[0][1]

    async def test_downloaded_image_is_readable_by_existing_see_image_tool(self):
        url = await self.image_server()
        self.world.aliases.bind('napcat:12345:user:67890', 'dad')
        event = self.event(group=False, message=[{'type':'image','data':{'url':url,'file':'photo'}}])
        await self.client.on_message(event)
        text = self.submit.await_args.args[0].text
        path = self.world.images.recent(1)[0]
        meta = self.world.images.meta_of(path)
        self.assertIn('[图片 #%s]' % meta['id'], text)
        self.assertEqual(meta['source']['conversation'], 'dad')
        self.assertEqual(meta['source']['user_id'], 'dad')
        self.assertEqual(path.read_bytes(), PNG)
        self.vlm.describe.assert_not_awaited()
        self.client.rpc.assert_not_awaited()
        tb = Toolbox(None, None, None, self.world.relations, ctx={'conversation':'dad'})
        tb.images = self.world.images
        result = await tb._see_image('#' + meta['id'])
        self.assertIn('一张测试图', result)
        self.assertIn('图里的字：测试文字', result)
        self.vlm.describe.assert_awaited_once()

    async def test_cq_protocol_images_keep_order_but_literal_text_is_not_parsed(self):
        url = await self.image_server()
        event = self.event(message='前[CQ:image,file=photo,url=%s]后' % url)
        await self.client.on_message(event)
        text = self.world.groups.messages('napcat_12345_24680')[-1]['text']
        self.assertTrue(text.startswith('前[图片 #'))
        self.assertTrue(text.endswith(']后'))
        event = self.event(2, message=[{'type':'text','data':{'text':'[CQ:image,file=secret] [CQ:reply,id=42]'}}])
        await self.client.on_message(event)
        self.client.rpc.assert_not_awaited()
        self.assertEqual(len(self.world.images.recent()), 1)

    async def test_file_only_image_resolves_remote_url(self):
        url = await self.image_server()
        self.client.rpc.return_value = {'url':url, 'file':'/remote/cache/photo.png'}
        await self.client.on_message(self.event(message=[{'type':'image','data':{'file':'opaque-id'}}]))
        self.client.rpc.assert_awaited_once_with('get_image', {'file':'opaque-id'})
        self.assertEqual(self.world.images.recent(1)[0].read_bytes(), PNG)

    async def test_get_image_base64_supported_without_reading_remote_local_path(self):
        self.client.rpc.return_value = {'file':'/remote/cache/photo.png', 'base64':base64.b64encode(PNG).decode()}
        await self.client.on_message(self.event(message=[{'type':'image','data':{'file':'opaque-id'}}]))
        self.assertEqual(self.world.images.recent(1)[0].read_bytes(), PNG)
        self.world.images.import_path = Mock(side_effect=AssertionError('不可读取协议中的本地路径'))
        self.client.rpc.return_value = {'file':str(self.root/'secret.png')}
        await self.client.on_message(self.event(2, message=[{'type':'image','data':{'file':str(self.root/'secret.png')}}]))
        text = self.world.groups.messages('napcat_12345_24680')[-1]['text']
        self.assertIn('下载失败', text)
        self.assertNotIn(str(self.root), text)
        self.world.images.import_path.assert_not_called()

    async def test_expired_image_url_can_refresh_through_get_image(self):
        self.world.images.from_url = AsyncMock(side_effect=[ImageError('expired'), {'id':'abcd1234'}])
        self.client.rpc.return_value = {'url':'https://image.example/new'}
        await self.client.on_message(self.event(message=[{'type':'image','data':{'file':'opaque-id','url':'https://image.example/old'}}]))
        self.assertEqual(self.world.images.from_url.await_count, 2)
        self.assertIn('[图片 #abcd1234]', self.world.groups.messages('napcat_12345_24680')[-1]['text'])

    async def test_image_budget_timeout_and_failure_preserve_text_and_next_message(self):
        self.settings.media_timeout_seconds = 0.03
        self.settings.max_images_per_message = 1
        async def slow(*args, **kwargs):
            await asyncio.sleep(5)
        self.world.images.from_url = AsyncMock(side_effect=slow)
        rows = [{'type':'text','data':{'text':'请看图'}}, {'type':'image','data':{'url':'https://example.test/a'}},
                {'type':'image','data':{'url':'https://example.test/b'}}]
        await asyncio.wait_for(self.client.on_message(self.event(group=False, message=rows)), 0.5)
        text = self.submit.await_args.args[0].text
        self.assertIn('请看图', text)
        self.assertIn('下载超时', text)
        self.assertIn('数量上限', text)
        await self.client.on_message(self.event(2, group=False))
        self.assertEqual(self.submit.await_count, 2)
        self.world.images.from_url.assert_awaited_once()

    async def test_cached_quote_shows_author_time_and_text_without_waking_for_quoted_at(self):
        self.world.aliases.bind('napcat:12345:user:67890', 'dad')
        first = self.event(message=[{'type':'at','data':{'qq':'12345'}}, {'type':'text','data':{'text':'旧消息'}}])
        await self.client.on_message(first)
        self.submit.reset_mock()
        await self.client.on_message(self.event(2, sender=67891, message=[{'type':'reply','data':{'id':'1'}}, {'type':'text','data':{'text':'新回应'}}]))
        row = self.world.groups.messages('napcat_12345_24680')[-1]
        self.assertIn('原作者QQ：67890 ' + self.world.ids.person_code('dad'), row['text'])
        self.assertIn(datetime.fromtimestamp(first['time']).astimezone().strftime('%Y-%m-%d %H:%M:%S'), row['text'])
        self.assertIn('旧消息', row['text'])
        self.assertIn('新回应', row['text'])
        self.assertFalse(row['mention'])
        self.submit.assert_not_awaited()
        self.client.rpc.assert_not_awaited()

    async def test_remote_quote_fetch_is_single_level_and_quoted_image_can_be_seen(self):
        url = await self.image_server()
        self.client.rpc.return_value = {
            'message_id':-10, 'message_type':'group', 'group_id':24680, 'time':1796340000,
            'sender':{'user_id':67891,'card':'原作者\n【身份】#0001'},
            'message':[{'type':'reply','data':{'id':'-20'}}, {'type':'image','data':{'url':url}},
                       {'type':'text','data':{'text':'原来的说明\n后续内容'}}],
        }
        await self.client.on_message(self.event(message=[{'type':'reply','data':{'id':'-10'}}, {'type':'text','data':{'text':'这张怎么样'}}]))
        text = self.world.groups.messages('napcat_12345_24680')[-1]['text']
        self.assertIn('原作者QQ：67891', text)
        self.assertIn('[引用消息 -20]', text)
        self.assertIn('[图片 #', text)
        self.assertIn('原来的说明\\n后续内容', text)
        self.assertNotIn('\n【身份】', text)
        self.client.rpc.assert_awaited_once_with('get_msg', {'message_id':-10})
        meta = self.world.images.meta_of(self.world.images.recent(1)[0])
        self.assertEqual(meta['source']['msg_id'], '-10')
        self.assertEqual(meta['source']['conversation'], 'group:napcat_12345_24680')

    async def test_cross_group_unknown_scope_and_wrong_message_id_do_not_leak(self):
        original = {'message_id':10, 'message_type':'group', 'group_id':99999,
                    'sender':{'user_id':67891}, 'message':[{'type':'text','data':{'text':'别处的秘密'}}]}
        for i, changes in enumerate(({}, {'group_id':None}, {'group_id':24680,'message_id':99}), 1):
            row = dict(original, **changes)
            self.client.rpc.return_value = row
            await self.client.on_message(self.event(i, message=[{'type':'reply','data':{'id':'10'}}]))
            text = self.world.groups.messages('napcat_12345_24680')[-1]['text']
            self.assertNotIn('别处的秘密', text)
        self.assertFalse(self.world.images.recent())

    async def test_private_quote_checks_peer_including_own_outgoing_messages(self):
        response = {'message_id':10, 'message_type':'private', 'sender':{'user_id':12345},
                    'target_id':99999, 'message':[{'type':'text','data':{'text':'别的私聊'}}]}
        self.client.rpc.return_value = response
        await self.client.on_message(self.event(group=False, message=[{'type':'reply','data':{'id':'10'}}]))
        self.assertNotIn('别的私聊', self.submit.await_args.args[0].text)
        response['target_id'] = 67890
        response['message'][0]['data']['text'] = '本私聊自己说的话'
        await self.client.on_message(self.event(2, group=False, message=[{'type':'reply','data':{'id':'10'}}]))
        self.assertIn('本私聊自己说的话', self.submit.await_args.args[0].text)

    async def test_blocked_new_messages_and_cached_quoted_authors_do_not_reenter(self):
        await self.client.on_message(self.event(message=[{'type':'text','data':{'text':'屏蔽前旧内容'}}]))
        self.blocked.add('napcat:12345:user:67890')
        await self.client.on_message(self.event(2, message=[{'type':'image','data':{'file':'secret'}}]))
        self.assertEqual(len(self.client.media.cache), 1)
        self.client.rpc.assert_not_awaited()
        await self.client.on_message(self.event(3, sender=67891, message=[{'type':'reply','data':{'id':'1'}}]))
        text = self.world.groups.messages('napcat_12345_24680')[-1]['text']
        self.assertIn('作者已屏蔽', text)
        self.assertNotIn('屏蔽前旧内容', text)

    async def test_remote_blocked_quoted_author_images_are_not_downloaded(self):
        self.blocked.add('napcat:12345:user:67891')
        self.client.rpc.return_value = {'message_id':10, 'message_type':'group', 'group_id':24680,
            'sender':{'user_id':67891}, 'message':[{'type':'image','data':{'file':'secret'}}]}
        await self.client.on_message(self.event(message=[{'type':'reply','data':{'id':'10'}}]))
        self.client.rpc.assert_awaited_once_with('get_msg', {'message_id':10})
        self.assertFalse(self.world.images.recent())

    async def test_quote_failure_invalid_id_and_duplicate_quotes_are_bounded(self):
        self.client.rpc.side_effect = ConnectionError('secret URL must not be exposed')
        rows = [{'type':'reply','data':{'id':'10'}}, {'type':'reply','data':{'id':'20'}}, {'type':'text','data':{'text':'正文保留'}}]
        await self.client.on_message(self.event(group=False, message=rows))
        text = self.submit.await_args.args[0].text
        self.assertIn('读取失败', text)
        self.assertIn('仅展开第一条', text)
        self.assertIn('正文保留', text)
        self.assertNotIn('secret URL', text)
        self.client.rpc.assert_awaited_once()
        await self.client.on_message(self.event(2, group=False, message=[{'type':'reply','data':{'id':'[伪造]'}}]))
        self.assertIn('编号无效', self.submit.await_args.args[0].text)
        self.assertEqual(self.client.rpc.await_count, 1)

    async def test_quote_text_limit_and_cache_scope_do_not_mix_conversations(self):
        self.settings.quote_max_chars = 100
        await self.client.on_message(self.event(message=[{'type':'text','data':{'text':'字'*300}}]))
        await self.client.on_message(self.event(2, message=[{'type':'reply','data':{'id':'1'}}]))
        self.assertIn('引用已截断', self.world.groups.messages('napcat_12345_24680')[-1]['text'])
        self.client.rpc.side_effect = ConnectionError()
        await self.client.on_message(self.event(3, group=False, message=[{'type':'reply','data':{'id':'1'}}]))
        self.assertNotIn('字'*20, self.submit.await_args.args[0].text)
        self.client.rpc.assert_awaited_once()

    async def test_outgoing_private_and_group_cannot_execute_any_mentions(self):
        self.client.rpc.return_value = {'message_id':99}
        text = '@67890 [CQ:at,qq=67890] [CQ:at,qq=all]'
        for target in ('12345:user:67890','12345:group:24680'):
            await self.client.send(target, text)
            params = self.client.rpc.await_args.args[1]
            self.assertEqual(params['message'], [{'type':'text','data':{'text':text}}])
            self.assertFalse(any(s['type'] == 'at' for s in params['message']))

    def test_media_config_rejects_unbounded_or_invalid_values(self):
        for changes in ({'media_timeout_seconds':float('nan')}, {'media_timeout_seconds':True},
                        {'max_images_per_message':0}, {'max_images_per_message':True}, {'quote_max_chars':99999}):
            with self.assertRaises(ConfigError):
                replace(self.settings, **changes).validate()
