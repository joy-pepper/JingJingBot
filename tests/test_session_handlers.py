# -*- coding: utf-8 -*-
"""Session handler 注册表测试。"""
from __future__ import annotations

import sys
import types
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, call, patch

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from world.session_handlers import SessionHandlers, get_registry  # noqa: E402
from world.stack import Session  # noqa: E402
from world.engine import World  # noqa: E402


class TestSessionHandlers(unittest.IsolatedAsyncioTestCase):
    async def test_registered_handler_runs(self):
        world = types.SimpleNamespace()
        registry = SessionHandlers(world)
        seen = []

        async def handler(w, session):
            seen.append(session.job.kind)
            return "ok"

        registry.register("test", handler)
        job = types.SimpleNamespace(kind="test")
        session = Session(job=job)
        result = await registry.run(session)
        self.assertEqual(result, "ok")
        self.assertEqual(seen, ["test"])

    async def test_unknown_handler_raises(self):
        registry = SessionHandlers(types.SimpleNamespace())
        session = Session(job=types.SimpleNamespace(kind="nope"))
        with self.assertRaises(RuntimeError):
            await registry.run(session)

    def test_world_uses_mod_session_factory(self):
        job = types.SimpleNamespace(kind="live_tick")
        expected = object()

        class Mods:
            def session_factory(self, kind):
                return lambda *a, **kw: expected

        world = types.SimpleNamespace(mods=Mods())
        got = World.create_session(world, job, None)
        self.assertIs(got, expected)

    def test_world_falls_back_to_session(self):
        job = types.SimpleNamespace(kind="unknown")
        world = types.SimpleNamespace(mods=types.SimpleNamespace(
            session_factory=lambda kind: None,
            mods={}))
        got = World.create_session(world, job, None, job_id="j", round_id="r")
        self.assertIsInstance(got, Session)
        self.assertEqual(got.job_id, "j")

    async def test_default_registry_is_cached(self):
        world = types.SimpleNamespace()
        first = get_registry(world)
        second = get_registry(world)
        self.assertIs(first, second)
        self.assertIsNotNone(first.get("tick"))


    async def test_game_registers_its_command_handler_and_session_factory(self):
        from mod.game import mod as game
        from world.commands import CommandRouter, install_defaults
        from world.jobs import Job
        from world.mods import ModRegistry

        world = types.SimpleNamespace(
            relations=types.SimpleNamespace(get=lambda _: {"permissions": ["all"]}),
            run_scene_job=AsyncMock(return_value={"spoke": 0}),
        )
        world.mods = ModRegistry(ROOT / "mod", world)
        self.assertIsNone(get_registry(types.SimpleNamespace()).get("game"))
        world.mods.mods["game"] = game

        payload = {"text": "game frame"}
        scheduler = types.SimpleNamespace(world=world)
        with patch.dict(game.STATE):
            session = World.create_session(world, Job("game", payload), scheduler, job_id="j1")
            self.assertEqual(session.mod_state["game"]["job_id"], "j1")
            self.assertEqual(await session.run(), {"spoke": 0})
        world.run_scene_job.assert_awaited_once_with("game", payload, session=session)

        reply = AsyncMock()
        with tempfile.TemporaryDirectory() as tmp:
            router = CommandRouter(types.SimpleNamespace(brain_dir=Path(tmp)), world)
            install_defaults(router)
            self.assertNotIn("game", router.commands)
            world.mods.register_commands(router)
            with patch.object(game, "console", new_callable=AsyncMock,
                              side_effect=[{"result": "status"}, {"result": "started"},
                                           {"error": "no connection"}]) as console:
                for message in ("%game", "%game on chess", "%game off"):
                    self.assertTrue(await router.handle("reader", "", message, reply=reply))
                self.assertEqual([call.args[2] for call in console.await_args_list],
                                 [{"op": "status"}, {"op": "start", "game": "chess"}, {"op": "stop"}])
            self.assertEqual(reply.await_args_list, [call("status"), call("started"), call("no connection")])


if __name__ == "__main__":
    unittest.main(verbosity=2)