"""明确终局胜负才入记忆；不用真实游戏、不调用模型。"""
import asyncio
from datetime import datetime
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch

from mod.game import mod as console
from mod.game.logs import GameLogBuffer
from world.memory import Memory


class GameOutcomeTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="dsh-game-result-")
        self.memory = Memory(Path(self.tmp.name))
        self.saved = dict(console.STATE)
        console.STATE.update(world=SimpleNamespace(memory=self.memory), game="demo", logs=GameLogBuffer(),
                             session_obj=None, connection_id=99)
        self.cfg = patch.object(console, "_game", return_value={"name": "示例游戏"})
        self.cfg.start()
        self.event = {"type": "end", "outcome": "loss", "run_id": "run-1", "timestamp": "2026-11-27T01:28:41+08:00"}
        self.day = datetime.fromisoformat(self.event["timestamp"]).astimezone()

    def tearDown(self):
        self.cfg.stop()
        console.STATE.clear()
        console.STATE.update(self.saved)
        self.memory.close()
        self.tmp.cleanup()

    def test_only_minimal_fact_is_saved_and_duplicate_event_is_idempotent(self):
        console._remember_outcome(self.event)
        console._remember_outcome(self.event)
        rows = self.memory.mid_day(self.day)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["text"], self.day.strftime("%Y-%m-%d %H:%M:%S") + "，示例游戏本局输了。")
        self.assertEqual(rows[0]["kind"], "game_result")
        self.assertEqual(rows[0]["source"], "game_protocol")
        self.assertEqual(self.memory.long_events(), [])
        self.assertIn("本局输了", str(self.memory.mid_hot(now=self.day)))

    def test_win_and_new_run_are_independent(self):
        console._remember_outcome(self.event)
        console._remember_outcome(dict(self.event, outcome="win", run_id="run-2"))
        self.assertEqual(len(self.memory.mid_day(self.day)), 2)
        self.assertIn("本局赢了", self.memory.mid_day(self.day)[1]["text"])

    def test_no_guess_from_reason_and_invalid_time_uses_receipt_time(self):
        for data in ({"reason": "失败"}, {"outcome": "unknown"}, {"reason": "本局赢了"}):
            console._remember_outcome(data)
        self.assertEqual(self.memory.mid_day(self.day), [])
        console._remember_outcome(dict(self.event, timestamp="bad", _received_at="2026-11-27T01:29:00+08:00"))
        expected = datetime.fromisoformat("2026-11-27T01:29:00+08:00").astimezone().isoformat()
        self.assertEqual(self.memory.mid_day(self.day)[0]["ts"], expected)

    async def test_processor_records_before_close_and_normal_round_end_is_not_outcome(self):
        queue = asyncio.Queue()
        queue.put_nowait({"type": "result", "status": "end", "outcome": "win"})
        queue.put_nowait(self.event)
        def close(**kwargs):
            self.assertEqual(len(self.memory.mid_day(self.day)), 1)
            console.STATE["connection_id"] += 1
        with patch.object(console, "_close", AsyncMock(side_effect=close)), patch.object(console, "_notify"), patch.object(console, "_mark_round_ended"):
            await console._processor_loop(queue, 99)
        self.assertEqual(len(self.memory.mid_day(self.day)), 1)
        self.assertEqual(self.memory.mid_day(self.day)[0]["outcome"], "loss")
