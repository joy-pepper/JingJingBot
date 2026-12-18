# -*- coding: utf-8 -*-
"""game recovery：异常结束重新入队，正常 end 不恢复。"""
from __future__ import annotations

import asyncio
import sys
import types
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from mod.game import mod as game  # noqa: E402
from mod.game.state import GameState  # noqa: E402
from world.stack import Session  # noqa: E402


class FakeScheduler:
    def __init__(self):
        self.calls = []

    def schedule(self, kind, payload, **kwargs):
        self.calls.append((kind, payload, kwargs))
        return True


class TestGameRecovery(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.world = types.SimpleNamespace(scheduler=FakeScheduler())
        self.session = Session(job=types.SimpleNamespace(kind="game"))
        self.session.mod_state = {
            "game": GameState(status="running", frame={"decision_round": "r1"},
                              recovery_attempts=0),
        }
        game.STATE.update({"world": self.world, "session_obj": self.session,
                           "ws": object(), "game": "sts2",
                           "pending_notify": None, "recovery_task": None})
        game.RECOVERY_DELAY = 0.01

    def tearDown(self):
        task = game.STATE.get("recovery_task")
        if task is not None and not task.done():
            task.cancel()
        game.STATE.update({"world": None, "session_obj": None, "ws": None,
                           "pending_notify": None, "recovery_task": None})

    async def test_round_end_discards_stale_pending(self):
        game.STATE["pending_notify"] = {"text": "old frame", "round_id": "old"}
        game._mark_round_ended()
        self.assertTrue(self.session.mod_state["game"]["round_ended"])
        self.assertIsNone(game.STATE["pending_notify"])

    async def test_active_round_frame_overwrites_without_pending(self):
        game.STATE["inbox"] = asyncio.Queue()
        game.STATE["session_obj"] = types.SimpleNamespace(
            accepts=lambda job: True,
            done=False,
            mod_state={"game": GameState(status="running", round_ended=False)},
        )
        task = asyncio.create_task(game._processor_loop())
        await asyncio.sleep(0)
        game.STATE["inbox"].put_nowait({
            "type": "frame", "awaiting_input": True,
            "text": "card selection", "screen": "card_selection",
        })
        await asyncio.sleep(0.05)
        self.assertEqual(game.STATE["session_obj"].mod_state["game"]["frame"]["text"],
                         "card selection")
        self.assertIsNone(game.STATE["pending_notify"])
        self.assertEqual(self.world.scheduler.calls, [])
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)

    async def test_unexpected_finish_recovers(self):
        game.on_session_finished({"session": self.session})
        await asyncio.sleep(0.05)
        self.assertEqual(len(self.world.scheduler.calls), 1)
        self.assertEqual(self.world.scheduler.calls[0][0], "game")

    async def test_round_ended_does_not_recover(self):
        self.session.mod_state["game"]["round_ended"] = True
        game.on_session_finished({"session": self.session})
        await asyncio.sleep(0.05)
        self.assertEqual(self.world.scheduler.calls, [])

    async def test_idle_status_does_not_recover(self):
        self.session.mod_state["game"]["status"] = "idle"
        game.on_session_finished({"session": self.session})
        await asyncio.sleep(0.05)
        self.assertEqual(self.world.scheduler.calls, [])


if __name__ == "__main__":
    unittest.main(verbosity=2)