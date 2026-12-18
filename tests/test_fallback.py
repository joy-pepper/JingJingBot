"""离线验证失败收尾：提示词完整、失败信息有界、动作不可重放及语音连续性。"""
import asyncio
from copy import deepcopy
from datetime import datetime
import json
from pathlib import Path
from types import SimpleNamespace
import tempfile
import unittest
from unittest.mock import AsyncMock, Mock, patch

from config import ConfigError
from world.config import WorldConfig
from world.engine import World
from world.fallback import DEFAULTS, FallbackState, compact_packet, failure_reason, load_settings, packet
from world.jobs import Job
from world.model_types import LLMError
from world.prompt import build_messages
from world.session_context import ContextBudgetError, estimate_tokens
from world.stack import Session


def tc(name, **args):
    return {"id": name, "type": "function", "function": {"name": name, "arguments": json.dumps(args, ensure_ascii=False)}}


def reply(*calls, **extra):
    return dict(finish="tool_calls" if calls else "stop", tool_calls=list(calls), **extra)


class FallbackTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        self.world = World(WorldConfig(root/'brain', root/'room', root/'image', root/'audio', '', '', ''),
                           emitter=AsyncMock(), mod_root=root/'mods')
        self.addAsyncCleanup(self.world.close)
        self.world._dump_prompt = lambda *args: None
        # 固定测试使用的收尾策略，避免本机配置影响场景预期。
        self.world.fallback_settings = dict(deepcopy(DEFAULTS), scenes=['group', 'dialogue', 'c2c'])
        self.session = Session(Job('test'))
        self.requests = []

    async def run_turn(self, responses, scene='group', messages=None, **kwargs):
        iterator = iter(responses)
        async def turn(rows, **options):
            self.requests.append((deepcopy(rows), dict(options, tools=deepcopy(options.get('tools')))))
            result = next(iterator)
            if isinstance(result, BaseException):
                raise result
            if callable(result):
                return await result(rows, **options)
            return result
        self.world.llm.turn = AsyncMock(side_effect=turn)
        messages = messages or [{'role': 'system', 'content': '人物、房间、长期记忆、流水均保留。'},
                                {'role': 'user', 'content': '请帮我判断这个问题'}]
        kwargs.setdefault('prompt_factory', lambda: [m for m in messages if m['role']=='system'])
        conversation = {'group': 'group:g', 'c2c': 'dad'}.get(scene, 'voice:test')
        reply_to = 'test:user:dad' if scene == 'c2c' else 'test:group:g'
        return await self.world._run(messages, session=self.session, ctx={'scene':scene, 'user_id':'dad',
                    'reply_to':reply_to, 'conversation':conversation}, **kwargs)

    async def test_real_full_prompt_preserved_without_failed_trace_or_raw_error(self):
        w = self.world
        w.memory.add_long([{'text':'长期事实标记：喜欢晴天', 'sensitivity':'public', 'people':[]}])
        w.memory.log('think', '近期流水标记：窗外下雨了')
        (w.cfg.room_dir/'房间物品标记.txt').write_text('测试', encoding='utf-8')
        rows = build_messages(w.cfg,w.persona,w.state,w.relations,w.memory,w.room,datetime.now().astimezone(),
                              scene='group',incoming='帮我想想',conversation='group:g',groups=w.groups,ids=w.ids,preview=True)
        original = [m['content'] for m in rows if m['role']=='system']
        secret = 'SENSITIVE_RAW_FAILURE_' + '很长的错误' * 30000
        result, toolbox, spoke = await self.run_turn([
            LLMError('maximum context length ' + secret), reply(tc('send_message', text='我这会儿想不明白，先放一放。'))], messages=rows)
        recovery = self.requests[1][0]
        prompt = recovery[0]['content']
        for block in original:
            self.assertIn(block, prompt)
        for marker in ('长期事实标记', '近期流水标记', '房间物品标记'):
            self.assertIn(marker, prompt)
        self.assertNotIn('SENSITIVE_RAW_FAILURE_', str(recovery))
        self.assertTrue(result['failed'])
        self.assertEqual(result['fallback_status'], 'delivered')
        self.assertEqual(spoke, 1)
        self.world.emitter.assert_awaited_once_with('test:group:g', '我这会儿想不明白，先放一放。')

    async def test_huge_tool_result_replaced_with_bounded_failure_context(self):
        huge = '不可全部回灌的历史正文' * 30000
        with patch('world.tools.Toolbox.execute', AsyncMock(return_value=huge)) as execute:
            result, _, _ = await self.run_turn([
                reply(tc('search_history', query='昨天')), reply(tc('send_message', text='没理清，先到这吧。'))], allow_tools_last=True)
        execute.assert_awaited_once()
        self.assertEqual(result['failure_reason'], 'context_limit')
        self.assertLess(len(str(self.requests[1][0])), 13000)
        self.assertLess(len(str(self.session.messages)), 5000)
        self.assertNotIn(huge[:1000], str(self.session.messages))
        request, options = self.requests[1]
        self.assertLessEqual(estimate_tokens(request, options['tools']) + options['max_tokens'] + 2048, 64000)

    async def test_unfit_normal_prompt_never_sent_or_trimmed(self):
        result, _, _ = await self.run_turn([], messages=[{'role':'system','content':'房间事实'*30000},
                                                        {'role':'user','content':'问题'}])
        self.assertFalse(self.requests)
        self.assertEqual(result['fallback_status'], 'input_unfit')
        self.assertEqual(result['failure_reason'], 'context_limit')

    async def test_truncated_tool_call_never_executed(self):
        with patch('world.tools.Toolbox.execute', AsyncMock()) as execute:
            result, _, _ = await self.run_turn([
                dict(finish='length',tool_calls=[tc('use',path='食物')]), reply(tc('send_message',text='暂时弄不清。'))])
        execute.assert_not_awaited()
        self.assertEqual(result['failure_reason'], 'output_limit')

    async def test_original_send_receipt_visible_and_never_resent(self):
        result, _, spoke = await self.run_turn([
            reply(tc('send_message', text='这句已经发过')), LLMError('HTTP 500'), reply()])
        self.assertIn('这句已经发过', str(self.requests[2][0]))
        self.world.emitter.assert_awaited_once()
        self.assertEqual(spoke, 1)
        self.assertEqual(result['fallback_status'], 'silent')

    async def test_failed_delivery_is_unknown_not_evidence_message_was_never_sent(self):
        self.world.emitter.side_effect = OSError('connection lost before acknowledgment')
        result, _, spoke = await self.run_turn([
            reply(tc('send_message', text='原来尝试发送的话')), LLMError('HTTP 500'), reply()])
        context = str(self.requests[2][0])
        self.assertIn('原来尝试发送的话',context)
        self.assertIn('结果未知',context)
        self.world.emitter.assert_awaited_once()
        self.assertEqual(spoke,0)
        self.assertEqual(result['fallback_status'],'silent')

    async def test_no_tools_other_target_or_multiple_speeches(self):
        result, _, _ = await self.run_turn([LLMError('failure'), reply(
            tc('use', path='食物'), tc('send_message', text='给别人', who='other'),
            tc('send_message', text='当前对象的收尾'), tc('send_message', text='不应再发一次'))])
        self.world.emitter.assert_awaited_once_with('test:group:g', '当前对象的收尾')
        self.assertEqual(result['fallback_status'], 'delivered')
        names = {row['function']['name'] for row in self.requests[1][1]['tools']}
        self.assertEqual(names, {'send_message','make_face'})

    async def test_recovery_failure_not_recursive_and_safe_for_next_turn(self):
        result, _, _ = await self.run_turn([ContextBudgetError('bad'), LLMError('second failure')])
        self.assertEqual(len(self.requests), 2)
        self.assertEqual(result['fallback_status'], 'failed')
        self.assertLess(len(str(self.session.messages)), 5000)
        self.assertTrue(self.session.fallback_state.attempted)
        self.assertFalse(self.session.fallback_state.raw_prompt)
        self.requests.clear()
        result, _, _ = await self.run_turn([reply()], continue_context=True)
        self.assertNotIn('failed', result)
        self.assertFalse(self.session.fallback_state.attempted)
        self.assertEqual(len(self.requests), 1)

    async def test_normal_stop_wait_and_user_interrupt_do_not_trigger(self):
        result, _, _ = await self.run_turn([reply(content='暂时不说话')])
        self.assertNotIn('failed', result)
        self.assertEqual(len(self.requests), 1)
        self.requests.clear()
        async def hang(*args):
            self.session.control.hang('等一等')
            return '已挂起'
        with patch('world.tools.Toolbox.execute', AsyncMock(side_effect=hang)):
            result, _, _ = await self.run_turn([reply(tc('hang',reason='等一等'))], rounds=1,allow_tools_last=True)
        self.assertNotIn('failed', result)
        self.assertEqual(len(self.requests), 1)
        self.session.control.reset()
        self.session.turn_interrupt_event.set()
        self.requests.clear()
        result, _, _ = await self.run_turn([])
        self.assertEqual(result['finish'], 'turn_interrupted')
        self.assertFalse(self.requests)

    async def test_cancellation_not_converted_to_fallback(self):
        with self.assertRaises(asyncio.CancelledError):
            await self.run_turn([asyncio.CancelledError()])
        self.assertEqual(len(self.requests), 1)
        self.assertFalse(self.session.fallback_state.attempted)

    async def test_round_limit_triggers_without_repeating_action(self):
        with patch('world.tools.Toolbox.execute', AsyncMock(return_value='检查已完成')) as execute:
            result, _, _ = await self.run_turn([reply(tc('check',path='一个对象')),
                reply(tc('send_message',text='我没能看明白。'))],rounds=1,allow_tools_last=True)
        self.assertEqual(execute.await_count, 1)
        self.assertEqual(result['failure_reason'], 'round_limit')

    async def test_time_limit_triggers(self):
        with patch('world.engine.time', SimpleNamespace(time=Mock(side_effect=[0,100]))):
            result, _, _ = await self.run_turn([reply(tc('send_message',text='这会儿弄不明白了。'))])
        self.assertEqual(result['failure_reason'], 'time_limit')
        self.assertEqual(len(self.requests), 1)

    async def test_plaintext_feedback_bounded_and_native_context_kept_for_second_call(self):
        result, _, _ = await self.run_turn([LLMError('failure'),
            reply(content='现在有点搞不清了。',provider_context={'protocol':'test','items':[{'opaque':'abc'}]}),
            reply(tc('send_message',text='先放一放吧。'))])
        second = self.requests[2][0]
        self.assertTrue(any(m.get('_model_context',{}).get('items') for m in second))
        self.assertLess(len(str(second)), 15000)
        self.assertEqual(result['fallback_status'], 'delivered')

    async def test_large_opaque_context_not_reused_in_known_overbudget_request(self):
        result, _, _ = await self.run_turn([LLMError('failure'),
            reply(content='普通正文',provider_context={'opaque':'cipher'*20000})])
        self.assertEqual(result['fallback_status'], 'input_unfit')
        self.assertEqual(len(self.requests), 2)
        self.assertNotIn('cipher', str(self.session.messages))

    async def test_model_request_timeout_is_terminal(self):
        async def slow(*args,**kwargs):
            await asyncio.Event().wait()
        self.world.fallback_settings['model_timeout_seconds'] = .02
        result, _, _ = await self.run_turn([LLMError('failure'),slow])
        self.assertEqual(result['fallback_status'], 'failed')
        self.assertEqual(len(self.requests), 2)

    async def test_fallback_bypasses_mod_replacement(self):
        with patch.object(self.world.mods,'execute_tool',new=AsyncMock()) as replacement, \
                patch('world.tools.Toolbox._who_is') as who_is, \
                patch('world.tools.Toolbox._read_messages') as read_messages:
            result, _, _ = await self.run_turn([LLMError('failure'), reply(
                tc('who_is', query='爸爸'), tc('read_messages', mark_read=True),
                tc('send_message', text='先这样。'))])
        replacement.assert_not_awaited()
        who_is.assert_not_called()
        read_messages.assert_not_called()
        self.world.emitter.assert_awaited_once_with('test:group:g', '先这样。')
        self.assertEqual(result['fallback_status'], 'delivered')

    async def test_c2c_context_limit_delivers_fallback_to_private_chat(self):
        text = '这次没能想清楚，先放一放吧。'
        result, _, _ = await self.run_turn([
            LLMError('maximum context length exceeded'),
            reply(tc('send_message', text=text)),
        ], scene='c2c')
        self.assertEqual(result['failure_reason'], 'context_limit')
        self.assertEqual(result['fallback_status'], 'delivered')
        self.assertEqual(len(self.requests), 2)
        self.world.emitter.assert_awaited_once_with('test:user:dad', text)

    async def test_only_enabled_scenes_recover(self):
        self.world.fallback_settings['scenes'].remove('c2c')
        with self.assertRaises(LLMError):
            await self.run_turn([LLMError('failure')],scene='c2c')
        self.assertIsNone(self.session.fallback_state)

    async def test_dialogue_recovery_uses_actual_played_text_and_can_take_next_turn(self):
        self.world.speech.speak = AsyncMock(return_value={'played_text':'先歇一下吧。', 'status':'completed',
                                                        'playback_seconds':1, 'settled_at':'2026-12-07 10:00:00'})
        result, _, spoke = await self.run_turn([LLMError('failure'),reply(tc('speak_out',text='先歇一下吧。'))],scene='dialogue')
        self.assertEqual(spoke, 1)
        self.assertNotEqual(self.session.phase, 'finished')
        self.assertIn('先歇一下吧。', str(self.session.messages))
        self.assertEqual({r['function']['name'] for r in self.requests[1][1]['tools']}, {'speak_out','make_face'})
        self.world.emitter.assert_not_awaited()
        self.assertTrue(result['failed'])
        result, _, _ = await self.run_turn([reply()],scene='dialogue',continue_context=True)
        self.assertEqual(result['finish'], 'stop')

    async def test_interrupt_during_fallback_generation_prevents_send(self):
        async def interrupted(*args,**kwargs):
            self.session.interrupt_turn('新的讲话')
            return reply(tc('send_message',text='不应送达'))
        result, _, _ = await self.run_turn([LLMError('failure'),interrupted])
        self.world.emitter.assert_not_awaited()
        self.assertEqual(result['fallback_status'], 'interrupted')

    async def test_preempted_before_recovery_refreshes_normal_prompt(self):
        current = ['旧的正常世界快照']
        async def fail(*args,**kwargs):
            self.session.interrupt_event.set()
            raise LLMError('failure')
        async def resume(*args):
            current[0] = '恢复后的房间、记忆、流水和直播状态'
            self.session.resume_version += 1
            self.session.resumed_at = '2026-12-07 10:00:00'
        self.session.waiter = resume
        result, _, _ = await self.run_turn([fail,reply(tc('send_message',text='这次没能弄清楚。'))],
            prompt_factory=lambda:[{'role':'system','content':current[0]}])
        self.assertIn(current[0], self.requests[1][0][0]['content'])
        self.assertIn('恢复时间', str(self.requests[1][0]))
        self.assertEqual(result['fallback_status'], 'delivered')

    async def test_unicode_escaped_arguments_respect_decoded_text_limit(self):
        call = tc('send_message', text='我'*500)
        call['function']['arguments'] = json.dumps({'text':'我'*500}, ensure_ascii=True)
        result, _, _ = await self.run_turn([LLMError('failure'),reply(call)])
        self.assertEqual(result['fallback_status'],'delivered')
        self.world.emitter.assert_awaited_once()


class FallbackPacketTests(unittest.TestCase):
    def test_mixed_receipts_sorted_by_time_and_delivery_counts_survive_omission(self):
        state = FallbackState(reason='execution_error')
        state.receipts = [{'tool':'use', 'at':'2026-12-07 10:03:00','result':'最近的动作'}]
        toolbox = type('Toolbox',(),{'sent_messages':['【发送时间：2026-12-07 10:02:00】\n发过的文字'],
                    'spoken_messages':[json.dumps({'settled_at':'2026-12-07 10:01:00','played_text':'说过的话'})]})()
        data = packet(state,toolbox,dict(DEFAULTS,max_receipts=1))
        self.assertEqual(data['confirmed_receipts'][0]['tool'],'use')
        self.assertEqual(data['already_delivered_messages'],1)
        self.assertEqual(data['already_played_speeches'],1)
        self.assertEqual(data['omitted_receipts'],2)

    def test_escaped_and_huge_feedback_stays_within_cap(self):
        state = FallbackState(reason='execution_error',question='"\n\\问题'*10000,failed_at='现在')
        for n in range(30):
            state.record('tool', '"\n\\结果'*10000, str(n))
        toolbox = type('Toolbox',(),{'sent_messages':[], 'spoken_messages':[]})()
        text = compact_packet(packet(state, toolbox, DEFAULTS), 600)
        self.assertLessEqual(len(text), 600)
        self.assertEqual(json.loads(text)['reason'], 'execution_error')

    def test_config_and_reason_classification(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp)/'fallback.json'
            for values in ({'max_model_calls':3},{'max_packet_chars':0},{'enabled':1},{'scenes':['group',2]}):
                path.write_text(json.dumps(values),encoding='utf-8')
                with self.assertRaises(ConfigError):
                    load_settings(path)
        self.assertEqual(failure_reason(LLMError('HTTP 400 context_length_exceeded')), 'context_limit')
        self.assertEqual(failure_reason(result={'finish':'stop'}), '')


if __name__ == '__main__':
    unittest.main()
