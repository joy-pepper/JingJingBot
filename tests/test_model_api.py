"""统一模型层：配置、真实 HTTP 编解码、原生历史、错误与中断。"""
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
from world.llm import LLM, LLMError
from world.model_config import load_profiles, make_profile
from world.model_protocols import PROTOCOLS, CONTEXT_FIELD
from world.model_types import ModelRequest, usage_of
from world.session_context import context_start, dated, slide_context, estimate_tokens
from world.stack import Session
from world.trace import null_trace


TOOL = {'type':'function','function':{'name':'read_messages','description':'读取测试消息',
                                   'parameters':{'type':'object','properties':{}}}}


def profile(protocol='responses', **extra):
    return make_profile('test',dict(protocol=protocol,base_url='https://example.invalid/v1',model='test',
                        transport={'retries':0},**extra),'fake-secret')


def completion(calls=False, **extra):
    items=[{'type':'reasoning','id':'rs1','encrypted_content':'opaque-ciphertext',
            'summary':[{'type':'summary_text','text':'测试推理摘要'}]}]
    if calls:
        items.append({'type':'function_call','id':'fc1','call_id':'call1','name':'read_messages','arguments':'{}','status':'completed'})
    else:
        items.append({'type':'message','id':'msg1','role':'assistant','status':'completed',
                      'content':[{'type':'output_text','text':'已完成'}]})
    return dict(status='completed',output=items,usage={'input_tokens':10,'output_tokens':3,
                'output_tokens_details':{'reasoning_tokens':7},'total_tokens':20},**extra)


def sse(data):
    return httpx.Response(200,content=('data: '+json.dumps({'type':'response.completed','response':data})+'\n\n').encode(),
                          headers={'content-type':'text/event-stream'})


class ProfileTests(unittest.TestCase):
    def test_named_configuration_merges_defaults_and_keeps_credentials_separate(self):
        app={'llm':{'default':'grok','defaults':{'common':{'stream':False},'transport':{'read_timeout':90}},
                    'profiles':{'grok':{'protocol':'responses','base_url':'https://example.invalid/v1','model':'grok',
                                      'transport':{'proxy':'http://127.0.0.1:1234'}}}}}
        profiles, selected=load_profiles(app,{'llm':{'profiles':{'grok':{'api_key':'private-key'}}}})
        p=profiles[selected]
        self.assertFalse(p.common['stream'])
        self.assertEqual(p.transport['read_timeout'],90)
        self.assertEqual(p.url,'https://example.invalid/v1/responses')
        self.assertEqual(p.api_key,'private-key')
        self.assertNotIn('private-key',repr(p))
        self.assertEqual(load_profiles({'llm':{'model':'old'}},{}),({},''))

    def test_invalid_configuration_and_native_collisions_are_rejected(self):
        for value in ({'protocol':'bad'}, {'transport':{'trust_env':1}}, {'transport':{'read_timeout':-1}},
                      {'common':{'stream':'yes'}},{'common':{'reasoning_effort':'unsupported'}},
                      {'native_options':{'input':[]}},{'native_options':{'max_tokens':5}},
                      {'native_options':{'previous_response_id':'old'}},{'native_options':{'store':True}},
                      {'capabilities':{'output_budget_scope':'unknown'}}, {'extra':3}):
            with self.subTest(value=value),self.assertRaises(ConfigError):
                make_profile('bad',dict(base_url='https://example.invalid',model='x',**value))

    def test_context_identity_changes_for_model_endpoint_protocol_and_credentials(self):
        p=profile()
        for key,value in (('model','other'),('base_url','https://else.invalid'),('protocol','chat_completions'),('api_key','other-key')):
            other=deepcopy(p);setattr(other,key,value)
            self.assertNotEqual(p.context_key,other.context_key)

    def test_usage_normalization_does_not_double_count_reasoning(self):
        for raw in ({'input_tokens':10,'output_tokens':3,'output_tokens_details':{'reasoning_tokens':7},'total_tokens':20},
                    {'prompt_tokens':10,'completion_tokens':10,'completion_tokens_details':{'reasoning_tokens':7},'total_tokens':20}):
            result=usage_of(raw)
            self.assertEqual(result['input_tokens'],10)
            self.assertEqual(result['output_tokens'],10)
            self.assertEqual(result['reasoning_tokens'],7)
            self.assertEqual(result['visible_output_tokens'],3)
            self.assertEqual(result['raw'],raw)
        self.assertIsNone(usage_of({})['reasoning_tokens'])


class ProtocolTests(unittest.TestCase):
    def test_native_history_is_exact_and_not_duplicated_or_sent_to_another_profile(self):
        p=profile();native=completion(True)['output']
        messages=[{'role':'system','content':'最新提示词'},
                  {'role':'assistant','content':'旧回复的时间封套','tool_calls':[PROTOCOLS['responses'].call(native[-1])],
                   CONTEXT_FIELD:{'key':p.context_key,'items':native,'recorded_at':'2026-12-01 14:00:00'}},
                  {'role':'tool','tool_call_id':'call1','content':'查询结果'}]
        request=ModelRequest(messages,[TOOL],500,'low',True)
        wire=PROTOCOLS['responses'].build(p,request)
        self.assertEqual([x for x in wire['input'] if x.get('type')=='reasoning'],native[:1])
        self.assertEqual(sum(x.get('type')=='function_call' for x in wire['input']),1)
        self.assertEqual(wire['input'][-1]['type'],'function_call_output')
        self.assertIn('14:00:00',str(wire['input']))
        self.assertEqual(wire['input'][0]['content'],'最新提示词')
        self.assertFalse(wire['store'])
        other=deepcopy(p);other.api_key='changed'
        self.assertNotIn('opaque-ciphertext',str(PROTOCOLS['responses'].build(other,request)))
        chat=PROTOCOLS['chat_completions'].build(profile('chat_completions'),request)
        self.assertNotIn(CONTEXT_FIELD,str(chat))
        self.assertNotIn('opaque-ciphertext',str(chat))
        self.assertEqual(native,completion(True)['output'])

    def test_incomplete_function_calls_are_not_executable_or_replayable(self):
        data=completion(True);data['status']='incomplete';data['output'][-1]['arguments']='{"partial":'
        result=PROTOCOLS['responses'].plain(profile(),data)
        self.assertEqual(result['finish'],'length')
        self.assertEqual(result['tool_calls'],[])
        self.assertNotIn('provider_context',result)

    def test_sliding_context_removes_native_items_with_their_tool_group(self):
        p=profile();rows=[context_start('2026-12-01'),{'role':'user','content':dated('当前要求','输入')}]
        for index in range(15):
            item={'type':'function_call','call_id':str(index),'name':'x','arguments':'{}'}
            rows.extend([{'role':'assistant','content':'计划','tool_calls':[{'id':str(index)}],
                          CONTEXT_FIELD:{'key':p.context_key,'items':[dict(type='reasoning',encrypted_content='密'*300),item]}},
                         {'role':'tool','tool_call_id':str(index),'content':'结果'}])
        kept,count=slide_context(rows,[],[],500,dict(DEFAULTS,window_tokens=8000,reserve_tokens=500,max_history_messages=10))
        self.assertGreater(count,0)
        self.assertLess(estimate_tokens(kept),estimate_tokens(rows))
        calls=[row['tool_calls'][0]['id'] for row in kept if row.get('tool_calls')]
        results=[row['tool_call_id'] for row in kept if row.get('role')=='tool']
        self.assertEqual(calls,results)
        self.assertEqual(calls,[row[CONTEXT_FIELD]['items'][-1]['call_id'] for row in kept if CONTEXT_FIELD in row])


class ClientTests(unittest.IsolatedAsyncioTestCase):
    def client(self, handler, p=None):
        p=p or profile()
        cfg=SimpleNamespace(default_model_profile='test',model_profiles={'test':p})
        client=LLM(cfg)
        client._client=httpx.AsyncClient(transport=httpx.MockTransport(handler))
        self.addAsyncCleanup(client.close)
        return client

    async def test_streaming_responses_handles_multiple_calls_and_returns_canonical_usage(self):
        data=completion(True)
        data['output'].append(dict(data['output'][-1],id='fc2',call_id='call2'))
        requests=[]
        def handler(request):
            requests.append(json.loads(request.content));return sse(data)
        result=await self.client(handler).turn([{'role':'user','content':'测试'}],tools=[TOOL])
        self.assertEqual(result['finish'],'tool_calls')
        self.assertEqual([x['id'] for x in result['tool_calls']],['call1','call2'])
        self.assertEqual(result['usage']['output_tokens'],10)
        self.assertEqual(requests[0]['tools'][0]['name'],'read_messages')
        self.assertNotIn('stream_options',requests[0])

    async def test_chat_stream_preserves_legacy_request_and_usage(self):
        def handler(request):
            payload=json.loads(request.content)
            self.assertEqual(payload['max_tokens'],500)
            self.assertEqual(payload['stream_options'],{'include_usage':True})
            chunk={'choices':[{'delta':{'content':'OK'},'finish_reason':'stop'}],
                   'usage':{'prompt_tokens':10,'completion_tokens':2,'total_tokens':12}}
            return httpx.Response(200,content=('data: '+json.dumps(chunk)+'\n\ndata: [DONE]\n\n').encode())
        result=await self.client(handler,profile('chat_completions')).turn([],max_tokens=500)
        self.assertEqual(result['content'],'OK')
        self.assertEqual(result['usage']['total_tokens'],12)

    async def test_plain_responses_and_profile_native_options(self):
        def handler(request):
            payload=json.loads(request.content)
            self.assertFalse(payload['stream'])
            self.assertEqual(payload['include'],['reasoning.encrypted_content'])
            self.assertEqual(payload['metadata'],{'test':'value'})
            return httpx.Response(200,json=completion())
        client=self.client(handler,profile(native_options={'include':['reasoning.encrypted_content']}))
        result=await client.turn([],stream=False,native_options={'metadata':{'test':'value'}})
        self.assertEqual(result['content'],'已完成')
        self.assertIn('provider_context',result)

    async def test_invalid_auth_and_parameters_are_not_retried_and_secret_is_redacted(self):
        for code,kind in ((400,'invalid_request'),(401,'auth'),(402,'quota'),(403,'auth')):
            requests=[]
            def handler(request):
                requests.append(request);return httpx.Response(code,json={'error':{'message':'failed fake-secret'}})
            client=self.client(handler)
            with self.subTest(code=code),self.assertRaises(LLMError) as error:
                await client.turn([])
            self.assertEqual(error.exception.kind,kind)
            self.assertNotIn('fake-secret',str(error.exception))
            self.assertEqual(len(requests),1)

    async def test_budget_and_native_conflicts_fail_before_network(self):
        def handler(request):raise AssertionError('不应发起请求')
        client=self.client(handler)
        for args in ({'native_options':{'tools':[]}},{'budget_scope':'visible'},{'stream':'true'},
                     {'effort':'impossible'},{'max_tokens':True}):
            with self.subTest(args=args),self.assertRaises(ConfigError):await client.turn([],**args)

    async def test_network_errors_are_normalized_even_after_plain_fallback(self):
        calls=[]
        def handler(request):
            calls.append(request);raise httpx.ConnectError('network',request=request)
        with self.assertRaises(LLMError) as error:
            await self.client(handler).turn([])
        self.assertEqual(error.exception.kind,'network')
        self.assertEqual(len(calls),2)

    async def test_common_reasoning_default_and_non_reasoning_capability(self):
        for level in ('high',None):
            p=profile(common={'reasoning_effort':level},capabilities={'reasoning_efforts':['low','high'] if level else []})
            def handler(request):
                wire=json.loads(request.content)
                if level:self.assertEqual(wire['reasoning']['effort'],level)
                else:self.assertNotIn('reasoning',wire)
                return sse(completion())
            await self.client(handler,p).turn([])

    def event_client(self, events):
        raw = ''.join('data: ' + json.dumps(event) + '\n\n' for event in events).encode()
        return self.client(lambda request: httpx.Response(200, content=raw))

    async def test_stream_completed_items_restore_missing_empty_or_partial_output(self):
        original = completion(True)
        original['output'].append(completion()['output'][-1])
        for output in ('missing', None, [], original['output'][:1]):
            with self.subTest(output=output):
                final = dict(original, id='response-recovered')
                if output == 'missing':
                    final.pop('output')
                else:
                    final['output'] = output
                events = [{'type':'response.output_item.done', 'output_index':index, 'item':item}
                          for index, item in enumerate(original['output'])]
                events.append({'type':'response.completed', 'response':final})
                client = self.event_client(events)
                with self.assertLogs('world.llm', level='INFO') as logs:
                    result = await client.turn([], tools=[TOOL])
                self.assertEqual(result['finish'], 'tool_calls')
                self.assertEqual(result['tool_calls'][0]['id'], 'call1')
                self.assertEqual(result['content'], '已完成')
                self.assertEqual(result['provider_context']['items'], original['output'])
                diag = result['response_diagnostics']
                self.assertEqual((diag['stream_calls_seen'], diag['stream_calls_done'], diag['terminal_calls'],
                                  diag['recovered_calls'], diag['final_calls']), (1, 1, 0, 1, 1))
                self.assertIn(result['request_id'], '\n'.join(logs.output))
                self.assertNotIn('opaque-ciphertext', '\n'.join(logs.output))
                self.assertNotIn('fake-secret', '\n'.join(logs.output))
                wire = PROTOCOLS['responses'].input_items(client.profile, [
                    {'role':'assistant', '_model_context':result['provider_context'], 'tool_calls':result['tool_calls']},
                    {'role':'tool', 'tool_call_id':'call1', 'content':'done'}])
                self.assertEqual(sum(item.get('type') == 'function_call' for item in wire), 1)
                self.assertEqual(wire[-1]['call_id'], 'call1')

    async def test_full_terminal_output_does_not_duplicate_stream_items(self):
        data = completion(True)
        events = [{'type':'response.output_item.done', 'output_index':index, 'item':item}
                  for index, item in enumerate(data['output'])]
        events.append({'type':'response.completed', 'response':data})
        result = await self.event_client(events).turn([], tools=[TOOL])
        self.assertEqual(result['provider_context']['items'], data['output'])
        self.assertEqual(len(result['tool_calls']), 1)
        self.assertEqual(result['response_diagnostics']['recovered_items'], 0)

    async def test_partial_terminal_preserves_multiple_call_order_and_identity(self):
        data = completion(True)
        second = dict(data['output'][-1], id='fc2', call_id='call2')
        original = data['output'] + [second]
        events = [{'type':'response.output_item.done', 'output_index':index, 'item':item}
                  for index, item in enumerate(original)]
        events.append({'type':'response.completed', 'response':data})
        result = await self.event_client(events).turn([], tools=[TOOL])
        self.assertEqual([call['id'] for call in result['tool_calls']], ['call1', 'call2'])
        self.assertEqual(result['provider_context']['items'], original)
        self.assertEqual(result['response_diagnostics']['terminal_calls'], 1)
        self.assertEqual(result['response_diagnostics']['recovered_calls'], 1)

    async def test_equivalent_arguments_keep_terminal_original_without_false_conflict(self):
        item = dict(completion(True)['output'][-1], arguments='{"a":1,"b":2}')
        terminal = dict(item, arguments='{ "b": 2, "a": 1 }')
        events = [{'type':'response.output_item.done', 'output_index':0, 'item':item},
                  {'type':'response.completed', 'response':{'status':'completed', 'output':[terminal]}}]
        result = await self.event_client(events).turn([], tools=[TOOL])
        self.assertEqual(result['provider_context']['items'], [terminal])
        self.assertEqual(result['response_diagnostics']['conflicting_calls'], 0)
        self.assertEqual(len(result['tool_calls']), 1)

    async def test_incomplete_terminal_never_executes_recovered_complete_call(self):
        item = completion(True)['output'][-1]
        events = [{'type':'response.output_item.done', 'output_index':0, 'item':item},
                  {'type':'response.incomplete', 'response':{'status':'incomplete'}}]
        result = await self.event_client(events).turn([], tools=[TOOL])
        self.assertEqual(result['finish'], 'length')
        self.assertEqual(result['tool_calls'], [])
        self.assertNotIn('provider_context', result)
        self.assertEqual(result['response_diagnostics']['final_calls'], 0)

    async def test_unfinished_or_conflicting_call_is_not_reported_as_stop(self):
        item = completion(True)['output'][-1]
        variants = [
            [{'type':'response.output_item.added', 'output_index':0, 'item':dict(item, arguments='')},
             {'type':'response.function_call_arguments.delta', 'output_index':0, 'delta':'{"partial":'},
             {'type':'response.completed', 'response':{'status':'completed'}}],
            [{'type':'response.output_item.done', 'output_index':0, 'item':item},
             {'type':'response.completed', 'response':{'status':'completed',
                 'output':[dict(item, arguments='{"different":true}')]}}],
            [{'type':'response.output_item.done', 'output_index':0, 'item':item}],
            [{'type':'response.completed', 'response':{'status':'completed',
                'output':[dict(item, status='in_progress')]}}],
        ]
        for events in variants:
            with self.subTest(events=events):
                with self.assertLogs('world.llm', level='WARNING') as logs:
                    with self.assertRaises(LLMError):
                        await self.event_client(events)._stream({}, None)
                self.assertIn('核对失败', '\n'.join(logs.output))

    async def test_plain_text_stop_has_unambiguous_response_diagnostics(self):
        data = completion()
        result = await self.event_client([{'type':'response.completed', 'response':data}]).turn([], tools=[TOOL])
        diag = result['response_diagnostics']
        self.assertEqual(result['finish'], 'stop')
        self.assertEqual((diag['stream_calls_seen'], diag['stream_calls_done'], diag['terminal_calls'],
                          diag['recovered_calls'], diag['final_calls']), (0, 0, 0, 0, 0))
        self.assertEqual(diag['terminal_output_types'], ['reasoning', 'message'])
        self.assertEqual(diag['tools_offered'], 1)
        self.assertEqual(diag['tool_choice'], 'auto')

    async def test_recovered_refusal_is_not_mistaken_for_silence(self):
        item = {'type':'message', 'id':'refusal', 'role':'assistant',
                'content':[{'type':'refusal', 'refusal':'not allowed'}]}
        events = [{'type':'response.output_item.done', 'output_index':0, 'item':item},
                  {'type':'response.completed', 'response':{'status':'completed'}}]
        with self.assertRaises(LLMError) as error:
            await self.event_client(events)._stream({}, None)
        self.assertEqual(error.exception.kind, 'refusal')

    async def test_interrupted_responses_keeps_partial_text_and_never_replays_partial_calls(self):
        ready,closed=asyncio.Event(),asyncio.Event()
        class Stream(httpx.AsyncByteStream):
            async def __aiter__(self):
                events=[{'type':'response.output_text.delta','delta':'半句话'},
                        {'type':'response.output_item.added','output_index':1,'item':{'type':'function_call','call_id':'partial','name':'x','arguments':''}},
                        {'type':'response.function_call_arguments.delta','output_index':1,'delta':'{"x":'}]
                for event in events:yield ('data: '+json.dumps(event)+'\n\n').encode()
                ready.set();await asyncio.Event().wait()
            async def aclose(self):closed.set()
        client=self.client(lambda request:httpx.Response(200,stream=Stream()))
        stop=asyncio.Event();task=asyncio.create_task(client.turn([],interrupt_event=stop))
        await asyncio.wait_for(ready.wait(),1);stop.set()
        result=await asyncio.wait_for(task,1)
        self.assertEqual(result['finish'],'interrupted')
        self.assertEqual(result['content'],'半句话')
        self.assertEqual(result['tool_calls'][0]['function']['arguments'],'{"x":')
        self.assertNotIn('provider_context',result)
        self.assertTrue(closed.is_set())


class EngineHistoryTests(unittest.IsolatedAsyncioTestCase):
    async def test_session_retains_native_history_across_resume_and_refreshes_prompt(self):
        with tempfile.TemporaryDirectory() as temp:
            root=Path(temp)
            cfg=WorldConfig(root/'brain',root/'room',root/'image',root/'audio','','','',
                            model_profiles={'test':profile(common={'reasoning_effort':'high'})},default_model_profile='test')
            world=World(cfg,trace=null_trace(),mod_root=root/'mods')
            requests=[]
            def handler(request):
                requests.append(json.loads(request.content))
                return sse(completion(len(requests)==1))
            world.llm._client=httpx.AsyncClient(transport=httpx.MockTransport(handler))
            session=Session(Job('custom'),scene='custom')
            try:
                await world._run([{'role':'system','content':'首次提示词'},{'role':'user','content':'测试输入'}],
                                 session=session,ctx={'scene':'custom'},rounds=3)
                self.assertEqual(len(requests),2)
                self.assertTrue(all(r['reasoning']['effort']=='high' for r in requests))
                self.assertTrue(any(CONTEXT_FIELD in row for row in session.messages))
                session.resume_version+=1
                await world._run([{'role':'system','content':'恢复后的最新提示词'},{'role':'user','content':'新的输入'}],
                                 session=session,ctx={'scene':'custom'},continue_context=True,rounds=2,
                                 prompt_factory=lambda:[{'role':'system','content':'恢复后的最新提示词'}])
                wire=requests[-1]['input']
                self.assertIn('恢复后的最新提示词',str(wire))
                self.assertNotIn('首次提示词',str(wire))
                self.assertEqual(sum(x.get('type')=='function_call' for x in wire),1)
                self.assertTrue(any(x.get('encrypted_content')=='opaque-ciphertext' for x in wire))
                self.assertIn('历史生成完成时间',str(wire))
            finally:await world.close()
