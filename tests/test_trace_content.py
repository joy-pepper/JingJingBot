"""正文在完成事件之前展示，与工具参数隔离，结束/降级/中断不重复输出。"""
import asyncio
from io import StringIO
import json
import logging
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest

import httpx
from world.config import WorldConfig
from world.engine import World
from world.llm import LLM
from world.model_config import make_profile
from world.trace import Trace


def packet(event):
    return ('data: ' + json.dumps(event, ensure_ascii=False) + '\n\n').encode()


def completed(text, calls=()):
    return {'status':'completed', 'output':[
        {'type':'message', 'id':'m1', 'role':'assistant', 'content':[{'type':'output_text', 'text':text}]},
        *calls]}


class ContentTraceTests(unittest.IsolatedAsyncioTestCase):
    def client(self, handler, protocol='responses'):
        profile = make_profile('test', {'protocol':protocol, 'base_url':'https://test.invalid/v1',
                               'model':'test', 'transport':{'retries':0}}, 'fake-key')
        client = LLM(SimpleNamespace(default_model_profile='test', model_profiles={'test':profile}))
        client._client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
        self.addAsyncCleanup(client.close)
        return client

    async def test_responses_text_is_visible_before_completion_and_tools_are_separate(self):
        ready, release = asyncio.Event(), asyncio.Event()
        call = {'type':'function_call', 'id':'fc1', 'call_id':'c1', 'name':'send_message',
                'arguments':'{"text":"仅工具参数"}', 'status':'completed'}

        class Stream(httpx.AsyncByteStream):
            async def __aiter__(self):
                yield packet({'type':'response.reasoning_summary_text.delta', 'delta':'判断是否回应'})
                yield packet({'type':'response.output_item.added', 'output_index':1,
                              'item':dict(call, arguments='', status='in_progress')})
                yield packet({'type':'response.function_call_arguments.delta', 'output_index':1,
                              'delta':call['arguments']})
                yield packet({'type':'response.output_text.delta', 'delta':'普通'})
                ready.set()
                await release.wait()
                yield packet({'type':'response.output_text.delta', 'delta':'正文'})
                yield packet({'type':'response.completed', 'response':completed('普通正文', [call])})

        out, sink = StringIO(), []
        trace = Trace(out=out, sink=lambda kind, payload:sink.append((kind, payload)))
        client = self.client(lambda request:httpx.Response(200, stream=Stream()))
        task = asyncio.create_task(client.turn([], on_reasoning=trace.reasoning,
                                              on_content=trace.content, on_output_end=trace.end_output))
        try:
            await asyncio.wait_for(ready.wait(), 1)
            self.assertFalse(task.done())
            self.assertIn('正文（未发送）  普通', out.getvalue())
            self.assertNotIn('仅工具参数', out.getvalue())
            release.set()
            result = await asyncio.wait_for(task, 1)
        finally:
            release.set()
            if not task.done():
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
        self.assertEqual(out.getvalue().count('普通正文'), 1)
        self.assertEqual(len(result['tool_calls']), 1)
        self.assertEqual([kind for kind, _ in sink], ['reasoning', 'content'])
        trace.tool('send_message', call['arguments'], '模拟结果')
        self.assertEqual(out.getvalue().count('工具  send_message'), 1)
        self.assertEqual(out.getvalue().count('仅工具参数'), 1)
        self.assertNotIn('说话', out.getvalue())

    async def test_chat_content_callback_never_receives_function_arguments(self):
        chunks = [
            {'choices':[{'delta':{'content':'前'}}]},
            {'choices':[{'delta':{'tool_calls':[{'index':0, 'id':'c1', 'type':'function',
                'function':{'name':'send_message', 'arguments':'{"text":"不属于正文"}'}}]}}]},
            {'choices':[{'delta':{'content':'后'}, 'finish_reason':'tool_calls'}]},
        ]
        raw = b''.join(packet(chunk) for chunk in chunks)
        client = self.client(lambda request:httpx.Response(200, content=raw), 'chat_completions')
        pieces, ends = [], []
        result = await client.turn([], on_content=pieces.append, on_output_end=lambda:ends.append(True))
        self.assertEqual(pieces, ['前', '后'])
        self.assertEqual(result['content'], '前后')
        self.assertEqual(len(result['tool_calls']), 1)
        self.assertEqual(ends, [True])

    async def test_terminal_only_plain_and_partial_delta_show_text_once(self):
        for mode in ('terminal', 'plain', 'partial'):
            with self.subTest(mode=mode):
                data = completed('完整正文')
                raw = packet({'type':'response.completed', 'response':data})
                if mode == 'partial':
                    raw = packet({'type':'response.output_text.delta', 'delta':'完整'}) + raw
                response = httpx.Response(200, json=data) if mode == 'plain' else httpx.Response(200, content=raw)
                client = self.client(lambda request:response)
                pieces, ends = [], []
                await client.turn([], stream=mode != 'plain', on_content=pieces.append,
                                  on_output_end=lambda:ends.append(True))
                self.assertEqual(''.join(pieces), '完整正文')
                self.assertEqual(ends, [True])

    async def test_interrupt_keeps_partial_body_and_closes_line_once(self):
        ready = asyncio.Event()

        class Stream(httpx.AsyncByteStream):
            async def __aiter__(self):
                yield packet({'type':'response.output_text.delta', 'delta':'半句话'})
                ready.set()
                await asyncio.Event().wait()

        client = self.client(lambda request:httpx.Response(200, stream=Stream()))
        stop, out = asyncio.Event(), StringIO()
        trace = Trace(out=out)
        task = asyncio.create_task(client.turn([], interrupt_event=stop,
                    on_content=trace.content, on_output_end=trace.end_output))
        await asyncio.wait_for(ready.wait(), 1)
        stop.set()
        result = await asyncio.wait_for(task, 1)
        self.assertEqual(result['finish'], 'interrupted')
        self.assertEqual(out.getvalue().count('半句话'), 1)
        self.assertTrue(out.getvalue().endswith('\n'))

    async def test_fallback_and_diagnostics_start_on_new_lines(self):
        def handler(request):
            if json.loads(request.content)['stream']:
                return httpx.Response(200, content=packet({'type':'response.output_text.delta', 'delta':'未完成片段'}))
            return httpx.Response(200, json=completed('降级后正文'))
        client, out = self.client(handler), StringIO()
        trace = Trace(out=out)
        logger = logging.getLogger('world.llm')
        old_level = logger.level
        handler = logging.StreamHandler(out)
        handler.setFormatter(logging.Formatter('LOG:%(message)s'))
        logger.addHandler(handler)
        logger.setLevel(logging.INFO)
        try:
            result = await client.turn([], on_content=trace.content, on_output_end=trace.end_output)
        finally:
            logger.removeHandler(handler)
            logger.setLevel(old_level)
        text = out.getvalue()
        self.assertEqual(result['content'], '降级后正文')
        self.assertIn('未完成片段\nLOG:模型流式响应核对失败', text)
        self.assertIn('降级后正文\nLOG:模型响应核对', text)
        self.assertEqual(text.count('降级后正文'), 1)

    async def test_engine_displays_body_without_sending_or_recording_speech(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg = WorldConfig(root/'brain', root/'room', root/'image', root/'audio',
                              'fake-key', 'https://test.invalid/v1', 'test')
            out = StringIO()
            world = World(cfg, trace=Trace(out=out), mod_root=root/'mods')
            chunk = {'choices':[{'delta':{'content':'没有调用发送工具'}, 'finish_reason':'stop'}]}
            world.llm._client = httpx.AsyncClient(transport=httpx.MockTransport(
                lambda request:httpx.Response(200, content=packet(chunk))))
            try:
                _, toolbox, spoke = await world._run([{'role':'user', 'content':'测试'}], rounds=2)
                self.assertEqual(spoke, 0)
                self.assertEqual(toolbox.outbox, [])
                self.assertEqual(out.getvalue().count('没有调用发送工具'), 1)
                self.assertFalse(any(row.get('kind') == 'say' for row in world.memory.recent()))
            finally:
                await world.close()

    def test_tools_only_and_off_levels_hide_body_and_reasoning(self):
        for level in ('tools', 'off'):
            out = StringIO()
            trace = Trace(level=level, out=out)
            trace.reasoning('隐藏思考')
            trace.content('隐藏正文')
            trace.end_output()
            self.assertEqual(out.getvalue(), '')
