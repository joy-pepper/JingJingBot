"""使用真实本机 WebSocket 验证开机回执、三秒超时及启动/取消竞态。"""
import asyncio
import json
import time
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from aiohttp import web
from mod.game import mod as game
from mod.game.logs import GameLogBuffer
from world.jobs import Job
from world.stack import Session


class GameStartupFixture(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.saved = game.STATE.copy()
        self.fallback = dict(game.FALLBACK_STATE)
        self.scheduler = SimpleNamespace(schedule=Mock(return_value=True), cancel=Mock())
        self.world = SimpleNamespace(scheduler=self.scheduler)
        game.STATE.update(ws=None, session=None, game=None, waiting=None, inbox=None,
                          processor_task=None, recv_task=None, start_task=None, startup=None,
                          start_lock=None, session_obj=None, pending_notify=None, recovery_task=None,
                          world=self.world, connection_id=100, logs=GameLogBuffer())
        game.FALLBACK_STATE.reset()
        self.mode = "ready"
        self.connected = asyncio.Event()
        self.handshaking = asyncio.Event()
        self.release = asyncio.Event()
        self.connections = 0
        self.tasks = []
        app = web.Application()
        app.router.add_get('/game', self.server)
        self.runner = web.AppRunner(app)
        await self.runner.setup()
        site = web.TCPSite(self.runner, '127.0.0.1', 0)
        await site.start()
        port = site._server.sockets[0].getsockname()[1]
        self.games = [{'id': ident, 'name': '游戏'+ident, 'url': f'ws://127.0.0.1:{port}/game?id={ident}'}
                      for ident in ('alpha', 'beta')]
        self.patchers = [patch.object(game, '_cfg', return_value={'games': self.games}),
                         patch.object(game, 'load_secrets', return_value=SimpleNamespace(get=lambda *args: 'test'))]
        for p in self.patchers:
            p.start()

    async def asyncTearDown(self):
        self.release.set()
        for task in self.tasks:
            if not task.done():
                task.cancel()
        await asyncio.gather(*self.tasks, return_exceptions=True)
        await game.shutdown()
        await self.runner.cleanup()
        for p in reversed(self.patchers):
            p.stop()
        game.STATE.clear()
        game.STATE.update(self.saved)
        game.FALLBACK_STATE.clear()
        game.FALLBACK_STATE.update(self.fallback)

    async def server(self, request):
        if self.mode == 'reject':
            raise web.HTTPForbidden(text='拒绝握手')
        self.handshaking.set()
        if self.mode == 'handshake_delay' or (self.mode == 'replace' and request.query.get('id') == 'alpha'):
            await self.release.wait()
            if request.transport is None or request.transport.is_closing():
                return web.Response(status=499)
        ws = web.WebSocketResponse()
        await ws.prepare(request)
        self.connections += 1
        hello = await ws.receive()
        if hello.type != web.WSMsgType.TEXT:
            return ws
        start_message = await ws.receive()
        if start_message.type != web.WSMsgType.TEXT:
            return ws
        start = json.loads(start_message.data)
        self.connected.set()
        mode = self.mode
        if mode in ('replace', 'handshake_delay'):
            mode = 'ready'
        if mode == 'delay':
            await ws.send_json({'type': 'frame', 'awaiting_input': False, 'text': '尚不可操作'})
            await self.release.wait()
            mode = 'ready'
        if mode == 'ready':
            await ws.send_json({'type': 'frame', 'awaiting_input': True, 'text': start['session']+'第一帧'})
        elif mode == 'end':
            await ws.send_json({'type': 'end', 'reason': '读取状态在 2 秒内未返回'})
        elif mode == 'error':
            await ws.send_json({'type': 'error', 'message': '游戏拒绝接入'})
        elif mode == 'disconnect':
            await ws.close()
            return ws
        async for _ in ws:
            pass
        return ws

    def start(self, ident='alpha', ctx=None):
        task = asyncio.create_task(game.console(ctx, {}, {'op': 'start', 'game': ident}))
        self.tasks.append(task)
        return task

    async def wait_until(self, condition):
        async def wait():
            while not condition():
                await asyncio.sleep(.001)
        await asyncio.wait_for(wait(), 1)


class GameStartupTests(GameStartupFixture):
    async def test_connection_returns_before_operable_frame_then_schedules_once(self):
        self.mode = 'delay'
        result = await asyncio.wait_for(self.start(), 1)
        await asyncio.wait_for(self.connected.wait(), 1)
        self.assertIn('连接成功', result['result'])
        self.assertIn(game.END_TAIL, result['result'])
        self.assertEqual(game._job_state()['status'], 'running')
        self.assertFalse(game._job_state()['awaiting'])
        self.scheduler.schedule.assert_not_called()
        self.assertIn('已连接，等待游戏画面', game._summary())
        self.release.set()
        await self.wait_until(lambda:self.scheduler.schedule.call_count == 1)
        self.assertEqual(game._job_state()['frame']['text'], 'alpha第一帧')
        self.assertIsNone(game.STATE['startup'])
        self.assertIsNone(game.STATE['start_task'])

    async def test_no_frame_for_longer_than_three_seconds_keeps_connection(self):
        self.mode = 'pending'
        started = time.monotonic()
        result = await asyncio.wait_for(self.start(), 1)
        self.assertIn('连接成功', result['result'])
        self.assertLess(time.monotonic()-started, 1)
        await asyncio.sleep(3.1)
        self.assertEqual(game._job_state()['status'], 'running')
        self.assertIsNotNone(game.STATE['ws'])
        self.assertFalse(game.STATE['ws'].closed)
        self.scheduler.schedule.assert_not_called()

    async def test_connection_rejection_returns_failure_without_new_session(self):
        self.mode = 'reject'
        result = await asyncio.wait_for(self.start(), 1)
        self.assertIn('连接失败', result['error'])
        self.assertIn('403', result['error'])
        self.assertEqual(game._job_state()['status'], 'idle')
        self.assertIsNone(game.STATE['ws'])
        self.scheduler.schedule.assert_not_called()

    async def test_later_end_error_and_disconnect_are_reported_separately(self):
        for mode, text in [('end', '读取状态'), ('error', '游戏拒绝接入'), ('disconnect', '断开')]:
            with self.subTest(mode=mode):
                self.mode = mode
                self.scheduler.schedule.reset_mock()
                result = await asyncio.wait_for(self.start(), 1)
                self.assertIn('连接成功', result['result'])
                await self.wait_until(lambda:self.scheduler.schedule.called)
                self.assertIn(text, self.scheduler.schedule.call_args.args[1]['text'])
                await game.shutdown()

    async def test_three_second_timeout_is_for_websocket_handshake(self):
        self.mode = 'handshake_delay'
        started = time.monotonic()
        task = self.start()
        await asyncio.wait_for(self.handshaking.wait(), 1)
        result = await asyncio.wait_for(task, 4)
        self.assertEqual(game.START_TIMEOUT, 3)
        self.assertGreaterEqual(time.monotonic()-started, 2.9)
        self.assertIn('连接超时', result['error'])
        self.assertIsNone(game.STATE['ws'])
        self.scheduler.schedule.assert_not_called()
        self.release.set()
        self.mode = 'ready'
        self.assertIn('连接成功', (await self.start('beta'))['result'])
        await self.wait_until(lambda:self.scheduler.schedule.call_count == 1)

    async def test_old_connection_late_frame_cannot_change_new_connection(self):
        self.mode = 'pending'
        await self.start()
        old_inbox, old_id = game.STATE['inbox'], game.STATE['connection_id']
        self.mode = 'ready'
        await self.start('beta')
        await self.wait_until(lambda:self.scheduler.schedule.call_count == 1)
        old_inbox.put_nowait({'type': 'frame', 'text': '旧连接迟到画面'})
        await asyncio.wait_for(game._processor_loop(old_inbox, old_id), 1)
        self.assertEqual(game.STATE['game'], 'beta')
        self.assertEqual(game._job_state()['frame']['text'], 'beta第一帧')
        self.scheduler.schedule.assert_called_once()

    async def test_concurrent_same_game_shares_connection_result(self):
        self.mode = 'handshake_delay'
        first = self.start()
        await asyncio.wait_for(self.handshaking.wait(), 1)
        second = self.start()
        await asyncio.sleep(.02)
        self.release.set()
        results = await asyncio.wait_for(asyncio.gather(first, second), 1)
        self.assertTrue(all('连接成功' in r['result'] and game.END_TAIL in r['result'] for r in results))
        self.assertEqual(self.connections, 1)
        await self.wait_until(lambda:self.scheduler.schedule.call_count == 1)

    async def test_start_again_without_frame_does_not_reconnect_and_keeps_instruction(self):
        self.mode = 'pending'
        await self.start()
        result = await self.start()
        self.assertIn('已连接，等待游戏画面', result['result'])
        self.assertIn(game.END_TAIL, result['result'])
        self.assertEqual(result['result'].count(game.END_TAIL),1)
        self.assertEqual(self.connections, 1)
        self.scheduler.schedule.assert_not_called()

    async def test_switching_game_cancels_old_attempt_without_closing_new_connection(self):
        self.mode = 'replace'
        first = self.start()
        await asyncio.wait_for(self.handshaking.wait(), 1)
        second = self.start('beta')
        results = await asyncio.wait_for(asyncio.gather(first, second), 1)
        self.assertIn('取消', results[0]['error'])
        self.assertIn('连接成功', results[1]['result'])
        self.release.set()
        self.assertEqual(game.STATE['game'], 'beta')
        self.assertEqual(game._job_state()['status'], 'running')
        await self.wait_until(lambda:self.scheduler.schedule.call_count == 1)

    async def test_stop_during_handshake_returns_failure_without_new_session(self):
        self.mode = 'handshake_delay'
        first = self.start()
        await asyncio.wait_for(self.handshaking.wait(), 1)
        stopped = await game.console(None, {}, {'op': 'stop'})
        self.release.set()
        self.assertIn('已关机', stopped['result'])
        self.assertIn('取消', (await asyncio.wait_for(first, 1))['error'])
        self.assertEqual(game._job_state()['status'], 'idle')
        self.scheduler.schedule.assert_not_called()

    async def test_immediate_stop_before_start_worker_runs_still_returns_failure(self):
        first = self.start()
        stop = asyncio.create_task(game.console(None, {}, {'op': 'stop'}))
        self.tasks.append(stop)
        result, stopped = await asyncio.wait_for(asyncio.gather(first, stop), 1)
        self.assertIn('取消', result['error'])
        self.assertIn('已关机', stopped['result'])
        self.assertIsNone(game.STATE['startup'])
        self.assertIsNone(game.STATE['start_task'])
        self.assertEqual(game._job_state()['status'], 'idle')
        self.scheduler.schedule.assert_not_called()

    async def test_end_after_success_still_notifies_game_session(self):
        self.assertIn('连接成功', (await self.start())['result'])
        await self.wait_until(lambda:self.scheduler.schedule.call_count == 1)
        game.STATE['inbox'].put_nowait({'type': 'end', 'reason': '本局正常结束'})
        async def closed():
            while game.STATE['ws'] is not None or self.scheduler.schedule.call_count < 2:
                await asyncio.sleep(.001)
        await asyncio.wait_for(closed(), 1)
        self.assertEqual(game._job_state()['status'], 'idle')
        self.assertIn('游戏结束：本局正常结束', self.scheduler.schedule.call_args.args[1]['text'])

    async def test_cancelling_tool_cleans_up_pending_startup(self):
        self.mode = 'handshake_delay'
        task = self.start()
        await asyncio.wait_for(self.handshaking.wait(), 1)
        task.cancel()
        self.release.set()
        with self.assertRaises(asyncio.CancelledError):
            await task
        self.assertIsNone(game.STATE['startup'])
        self.assertIsNone(game.STATE['start_task'])
        self.assertIsNone(game.STATE['ws'])
        self.assertEqual(game._job_state()['status'], 'idle')
        self.scheduler.schedule.assert_not_called()

    async def test_game_session_receives_start_failure_instead_of_being_cancelled(self):
        self.mode = 'reject'
        scheduler = SimpleNamespace(world=self.world)
        session = Session(job=Job('game'), scheduler=scheduler, scene='game')
        session.mod_state = {'game': game.GameState(connection_id=game.STATE['connection_id'])}
        session.phase = 'running'
        game.STATE['session_obj'] = session
        ctx = SimpleNamespace(toolbox=SimpleNamespace(control=session.control))
        task = self.start(ctx=ctx)
        session.task = task
        result = await asyncio.wait_for(task, 1)
        self.assertIn('403', result['error'])
        self.assertEqual(session.phase, 'running')
        self.assertFalse(task.cancelled())
        self.scheduler.schedule.assert_not_called()
        stale_input = await game.console(ctx, {}, {'op': 'input', 'input': {'action': 'old'}})
        self.assertIn('旧连接', stale_input['error'])

    async def test_game_child_session_keeps_its_root_until_failure_receipt(self):
        self.mode = 'reject'
        scheduler = SimpleNamespace(world=self.world)
        root = Session(job=Job('game'), scheduler=scheduler, scene='game')
        root.mod_state = {'game': game.GameState()}
        child = Session(job=Job('custom'), scheduler=scheduler, scene='custom')
        root.spawn_child(child)
        game.STATE['session_obj'] = root
        ctx = SimpleNamespace(toolbox=SimpleNamespace(control=child.control))
        task = self.start(ctx=ctx)
        root.task = task
        result = await asyncio.wait_for(task, 1)
        self.assertIn('403', result['error'])
        self.assertNotEqual(root.phase, 'finished')
        self.assertNotEqual(child.phase, 'finished')
        self.assertFalse(task.cancelled())
