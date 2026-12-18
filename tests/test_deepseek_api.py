"""Chat 思考回传：真实协议编解码、Session 恢复、完整工具组与平台隔离。"""
import asyncio
from copy import deepcopy
import json
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest

import httpx
from config import ConfigError
from world.config import WorldConfig
from world.context_config import DEFAULTS
from world.engine import World
from world.jobs import Job
from world.llm import LLM
from world.model_config import make_profile, load_profiles, load_routes
from world.model_protocols import CONTEXT_FIELD, PROTOCOLS
from world.model_types import ModelRequest
from world.session_context import context_start, dated, estimate_tokens, slide_context
from world.stack import Session
from world.trace import null_trace


THOUGHT = '  原始思考\n保留全部空白。\n'
CALL = {'id':'call1', 'type':'function', 'function':{'name':'read_messages', 'arguments':'{}'}}
TOOL = {'type':'function', 'function':{'name':'read_messages', 'description':'测试工具',
                                    'parameters':{'type':'object', 'properties':{}}}}
CHAT = PROTOCOLS['chat_completions']


def profile():
    return make_profile('pro', dict(base_url='https://example.invalid', model='test-pro',
        capabilities={'chat_reasoning_content':True}, transport={'retries':0}), 'test-key')


def response(calls=False, thought=THOUGHT, finish=None):
    message = dict(role='assistant', content='正文', reasoning_content=thought)
    if calls:
        message['tool_calls'] = [deepcopy(CALL)]
    return dict(id='response1', model='test-pro', choices=[dict(message=message,
        finish_reason=finish or ('tool_calls' if calls else 'stop'))])


def packet(value):
    return ('data: '+json.dumps(value, ensure_ascii=False)+'\n\n').encode('utf-8')


class ChatThinkingTests(unittest.TestCase):
    def test_capability_requires_boolean_and_example_has_two_models(self):
        with self.assertRaises(ConfigError):
            make_profile('bad', dict(base_url='https://example.invalid', model='x',
                                    capabilities={'chat_reasoning_content':1}))
        root = Path(__file__).resolve().parents[1]
        app = json.loads((root/'config/app.example.json').read_text(encoding='utf-8'))
        secrets = json.loads((root/'config/secrets.example.json').read_text(encoding='utf-8'))
        profiles, default = load_profiles(app, secrets)
        self.assertEqual(profiles[default].model, 'deepseek-flash')
        self.assertEqual(profiles['deepseek_pro'].model, 'deepseek-v4-pro')
        self.assertEqual(profiles['grok'].model, 'grok-4.7')
        self.assertEqual(load_routes(app, profiles), {})

    def test_plain_thinking_is_exact_for_assistant_turns_with_and_without_tools(self):
        p = profile()
        rows = []
        for calls in (False, True):
            result = CHAT.plain(p, response(calls))
            self.assertEqual(result['reasoning'], THOUGHT.strip())
            self.assertEqual(result['provider_context']['reasoning_content'], THOUGHT)
            rows.append(dict(role='assistant', content='【时间】正文',
                             tool_calls=result['tool_calls'], **{CONTEXT_FIELD:result['provider_context']}))
        wire = CHAT.build(p, ModelRequest(rows, [TOOL], 500, 'low', False))
        self.assertTrue(all(row['reasoning_content']==THOUGHT for row in wire['messages']))
        self.assertNotIn(CONTEXT_FIELD, str(wire))
        self.assertEqual(wire['messages'][1]['tool_calls'], [CALL])
        self.assertEqual(result['response_diagnostics']['api_model'], 'test-pro')
        self.assertNotIn(THOUGHT, str(result['response_diagnostics']))

    def test_context_does_not_cross_model_endpoint_key_or_disabled_capability(self):
        p = profile()
        row = dict(role='assistant', content='正文', reasoning_content='伪造的直接字段',
                   **{CONTEXT_FIELD:CHAT.plain(p, response())['provider_context']})
        original = deepcopy(row)
        for field, value in (('model','other'), ('base_url','https://other.invalid'),
                             ('api_key','other-key')):
            other = deepcopy(p)
            setattr(other, field, value)
            wire = CHAT.build(other, ModelRequest([row], [TOOL], 500, 'low', False))
            self.assertEqual(wire['messages'][0]['reasoning_content'], '')
            self.assertNotIn(THOUGHT, str(wire))
        other = deepcopy(p)
        other.capabilities['chat_reasoning_content'] = False
        wire = CHAT.build(other, ModelRequest([row], [TOOL], 500, 'low', False))
        self.assertNotIn('reasoning_content', wire['messages'][0])
        self.assertNotIn('provider_context', CHAT.plain(other, response()))
        self.assertEqual(row, original)

    def test_legacy_assistant_gets_empty_field_but_user_and_tool_do_not(self):
        rows = [dict(role='user', content='输入'), dict(role='assistant', content='旧历史'),
                dict(role='tool', tool_call_id='call1', content='结果')]
        wire = CHAT.build(profile(), ModelRequest(rows, [TOOL], 500, 'low', True))
        self.assertEqual(wire['messages'][1]['reasoning_content'], '')
        self.assertNotIn('reasoning_content', wire['messages'][0])
        self.assertNotIn('reasoning_content', wire['messages'][2])

    def test_truncated_thought_is_not_executable_or_replayable(self):
        result = CHAT.plain(profile(), response(True, finish='length'))
        self.assertEqual(result['finish'], 'length')
        self.assertEqual(result['tool_calls'], [])
        self.assertNotIn('provider_context', result)

    def test_sliding_counts_thought_and_removes_it_with_complete_tool_group(self):
        p = profile()
        rows = [context_start('2026-12-02'), dict(role='user', content=dated('最新输入','输入'))]
        for n in range(6):
            call = deepcopy(CALL)
            call['id'] = str(n)
            rows.extend([dict(role='assistant', content='正文', tool_calls=[call],
                **{CONTEXT_FIELD:dict(key=p.context_key, reasoning_content=str(n)+'思'*500)}),
                dict(role='tool', tool_call_id=str(n), content='结果')])
        settings = dict(DEFAULTS, window_tokens=8000, reserve_tokens=500, max_history_messages=160)
        kept, dropped = slide_context(rows, [], [TOOL], 500, settings)
        self.assertGreater(dropped, 0)
        self.assertLessEqual(estimate_tokens(kept, [TOOL])+1000, 8000)
        calls = [r['tool_calls'][0]['id'] for r in kept if r.get('tool_calls')]
        self.assertEqual(calls, [r['tool_call_id'] for r in kept if r['role']=='tool'])
        self.assertEqual(calls, [r[CONTEXT_FIELD]['reasoning_content'][0] for r in kept if CONTEXT_FIELD in r])


class ChatThinkingClientTests(unittest.IsolatedAsyncioTestCase):
    async def test_fragmented_stream_preserves_full_thinking_and_empty_thinking(self):
        def handler(request):
            chunks = [dict(id='response1', model='test-pro', choices=[dict(delta={'reasoning_content':s})])
                      for s in ('  原始思考\n', '保留全部空白。\n')]
            chunks += [dict(choices=[dict(delta={'content':'正文', 'tool_calls':[dict(CALL,index=0)]},
                                         finish_reason='tool_calls')])]
            return httpx.Response(200, content=b''.join(packet(c) for c in chunks)+b'data: [DONE]\n\n')
        p = profile()
        client = LLM(SimpleNamespace(default_model_profile='pro', model_profiles={'pro':p}))
        client._client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
        self.addAsyncCleanup(client.close)
        result = await client.turn([dict(role='user', content='测试')], tools=[TOOL])
        self.assertEqual(result['provider_context']['reasoning_content'], THOUGHT)
        self.assertEqual(result['tool_calls'], [CALL])
        self.assertEqual(result['response_diagnostics']['api_model'], 'test-pro')
        self.assertEqual(CHAT.plain(p,response(thought=''))['provider_context']['reasoning_content'], '')

    async def test_interrupted_stream_never_returns_replayable_context(self):
        stop = asyncio.Event()
        class Body(httpx.AsyncByteStream):
            async def __aiter__(self):
                yield packet(dict(choices=[dict(delta={'reasoning_content':'未完成思考'})]))
                stop.set()
                await asyncio.Event().wait()
        p = profile()
        client = LLM(SimpleNamespace(default_model_profile='pro', model_profiles={'pro':p}))
        client._client = httpx.AsyncClient(transport=httpx.MockTransport(
            lambda request:httpx.Response(200, stream=Body())))
        self.addAsyncCleanup(client.close)
        result = await client.turn([], tools=[TOOL], interrupt_event=stop)
        self.assertEqual(result['finish'], 'interrupted')
        self.assertEqual(result['reasoning'], '未完成思考')
        self.assertNotIn('provider_context', result)

    async def test_session_tool_roundtrip_resume_and_plain_turn_keep_all_thoughts(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            p = profile()
            cfg = WorldConfig(root/'brain', root/'room', root/'image', root/'audio', '', '', '',
                              model_profiles={'pro':p}, default_model_profile='pro')
            world = World(cfg, trace=null_trace(), mod_root=root/'mods')
            requests = []
            def handler(request):
                payload = json.loads(request.content)
                requests.append(payload)
                for row in payload['messages']:
                    if row['role']=='assistant':
                        self.assertEqual(row['reasoning_content'], THOUGHT)
                return httpx.Response(200, json=response(calls=len(requests)==1))
            p.common['stream'] = False
            world.llm._client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
            session = Session(Job('custom'), scene='custom')
            try:
                await world._run([dict(role='system',content='首次提示'),dict(role='user',content='输入')],
                                 ctx={'scene':'custom'}, session=session, rounds=3)
                self.assertEqual(len(requests), 2)
                self.assertTrue(any(r['role']=='tool' for r in requests[-1]['messages']))
                session.resume_version += 1
                await world._run([dict(role='system',content='最新提示'),dict(role='user',content='恢复')],
                    ctx={'scene':'resume'}, session=session, continue_context=True, rounds=2,
                    prompt_factory=lambda:[dict(role='system',content='最新提示')])
                wire = requests[-1]['messages']
                self.assertEqual(len([r for r in wire if r['role']=='assistant']), 2)
                self.assertIn('最新提示', wire[0]['content'])
                self.assertNotIn('首次提示', str(wire))
                self.assertTrue(all(r[CONTEXT_FIELD]['reasoning_content']==THOUGHT
                                    for r in session.messages if r['role']=='assistant'))
            finally:
                await world.close()
