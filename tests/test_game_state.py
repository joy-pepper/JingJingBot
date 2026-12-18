# -*- coding: utf-8 -*-
"""game SessionFactory / GameStateProxy 测试。"""
from __future__ import annotations

import asyncio
import sys
import types
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from mod.game import mod as game  # noqa: E402
from world.stack import Session  # noqa: E402
from mod.game.state import GameState  # noqa: E402


class FakeWorld:
    pass


class FakeScheduler:
    def __init__(self):
        self.world = FakeWorld()


class TestGameState(unittest.TestCase):
    def tearDown(self):
        game.STATE.update({"session_obj": None, "status": "idle", "frame": None,
                           "job_id": "", "hang_token": None, "awaiting_hang": False})

    def test_state_proxy_routes_to_session(self):
        job = types.SimpleNamespace(kind="game", payload={}, coalesce="game")
        session = game.create_session(FakeWorld(), job, FakeScheduler(),
                                      job_id="j1", round_id="r1", conv="game")
        self.assertIsInstance(session, Session)
        self.assertIsInstance(session.mod_state["game"], GameState)
        self.assertEqual(session.mod_state["game"]["job_id"], "j1")
        game.STATE["session_obj"] = session
        game._job_state()["status"] = "running"
        self.assertEqual(session.mod_state["game"]["status"], "running")
        game.STATE["session_obj"] = None
        self.assertEqual(game._job_state()["status"], "idle")

    def test_two_sessions_have_isolated_state(self):
        job = types.SimpleNamespace(kind="game", payload={}, coalesce="game")
        a = game.create_session(FakeWorld(), job, FakeScheduler(),
                                job_id="a", round_id="r", conv="game")
        b = game.create_session(FakeWorld(), job, FakeScheduler(),
                                job_id="b", round_id="r", conv="game")
        a.mod_state["game"]["status"] = "running"
        self.assertEqual(a.mod_state["game"]["status"], "running")
        self.assertEqual(b.mod_state["game"]["status"], "idle")

    def test_game_session_guard(self):
        game_session = types.SimpleNamespace(scene="game", job=types.SimpleNamespace(kind="message"))
        live_session = types.SimpleNamespace(scene="live", job=types.SimpleNamespace(kind="live_tick"))
        ctx = types.SimpleNamespace(toolbox=types.SimpleNamespace(
            control=types.SimpleNamespace(session=game_session)))
        self.assertTrue(game._is_game_session(ctx))
        ctx.toolbox.control.session = live_session
        self.assertFalse(game._is_game_session(ctx))

    def test_round_ended_blocks_game_console(self):
        session = types.SimpleNamespace(
            scene="game", job=types.SimpleNamespace(kind="game"),
            mod_state={"game": GameState(round_ended=True)})
        ctx = types.SimpleNamespace(toolbox=types.SimpleNamespace(
            control=types.SimpleNamespace(session=session)))
        game.STATE["session_obj"] = session
        result = asyncio.run(game.console(ctx, None, {"op": "input", "input": {}}))
        self.assertEqual(result.get("result"), game.END_BLOCK_RESULT)

    def test_non_game_session_blocks_game_console(self):
        session = types.SimpleNamespace(
            scene="live", job=types.SimpleNamespace(kind="live_tick"),
            mod_state={"game": GameState(round_ended=False)})
        ctx = types.SimpleNamespace(toolbox=types.SimpleNamespace(
            control=types.SimpleNamespace(session=session)))
        game.STATE["session_obj"] = session
        result = asyncio.run(game.console(ctx, None, {"op": "input", "input": {}}))
        self.assertIn("输入 input", result.get("error", ""))

    def test_session_accepts_job_id(self):
        job = types.SimpleNamespace(kind="game", payload={}, coalesce="game")
        session = game.create_session(FakeWorld(), job, FakeScheduler(),
                                      job_id="j1", round_id="r1", conv="game")
        self.assertTrue(session.accepts("j1"))
        self.assertTrue(session.accepts(""))
        self.assertFalse(session.accepts("j2"))


class TestGameStartSelection(unittest.IsolatedAsyncioTestCase):
    async def test_unspecified_game_lists_choices_without_changing_connection(self):
        choices = [{"id": "alpha", "name": "游戏甲"}, {"id": "beta", "name": "游戏乙"}]
        for status in ("idle", "connecting", "running"):
            for value in (None, "", "   "):
                with self.subTest(status=status, game=value):
                    state = GameState(status=status)
                    session = types.SimpleNamespace(mod_state={"game": state})
                    connection = object()
                    with patch.dict(game.STATE, {"session_obj": session, "game": "beta", "ws": connection}), \
                            patch.object(game, "_games", return_value=choices), \
                            patch.object(game, "_start_bg", new_callable=AsyncMock) as start, \
                            patch.object(game, "_close", new_callable=AsyncMock) as close:
                        result = await game.console(None, {}, {"op": "start", "game": value})
                        self.assertIn("游戏甲（alpha）", result["result"])
                        self.assertIn("游戏乙（beta）", result["result"])
                        self.assertEqual(state["status"], status)
                        self.assertEqual(game.STATE["game"], "beta")
                        self.assertIs(game.STATE["ws"], connection)
                        self.assertFalse(result["consume"])
                        self.assertEqual(game._game(""), {})
                        start.assert_not_called()
                        close.assert_not_called()

    async def test_missing_game_and_command_show_empty_configuration(self):
        with patch.object(game, "_games", return_value=[]), \
                patch.object(game, "_start_bg", new_callable=AsyncMock) as start:
            result = await game.console(None, {}, {"op": "start"})
            self.assertIn("还没有配置游戏", result["result"])
            reply = await game._game_command(None, {"args": "on"})
            self.assertIn("还没有配置游戏", reply)
            start.assert_not_called()

    async def test_explicit_game_starts_selected_id(self):
        state = GameState(status="idle")
        session = types.SimpleNamespace(mod_state={"game": state})
        choices = [{"id": "alpha", "name": "游戏甲"}, {"id": "beta", "name": "游戏乙"}]
        async def connected(game_id, *, startup):
            startup.connection_id = game.STATE["connection_id"]
            game._set_status("running")
            startup.ready.set_result({"result": "游戏机开机成功：游戏乙。", "consume": False})

        with patch.dict(game.STATE, {"session_obj": session, "game": None, "start_task": None,
                                     "startup": None, "start_lock": None}), \
                patch.object(game, "_games", return_value=choices), \
                patch.object(game, "_connect", side_effect=connected) as connect:
            result = await game.console(None, {}, {"op": "start", "game": " beta "})
            self.assertEqual(connect.await_args.args, ("beta",))
            self.assertIn("游戏乙", result["result"])
            self.assertEqual(state["status"], "running")
            self.assertIsNone(game.STATE["start_task"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
