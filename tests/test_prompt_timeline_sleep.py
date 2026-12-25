"""睡眠三态在核心提示词、恢复快照和运行时判断中保持一致。"""
from datetime import datetime, timezone, timedelta
from pathlib import Path
import tempfile
import unittest
from unittest.mock import AsyncMock, patch

from world.clock import phase
from world.config import WorldConfig
from world.engine import World
from world.jobs import Job
from world.prompt import build_messages
from world.prompt_store import get_store
from world.stack import Session


class TimelineSleepTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        self.cfg = WorldConfig(root / "brain", root / "room", root / "image", root / "audio", "", "", "")
        self.world = World(self.cfg, mod_root=root / "mod")
        self.addAsyncCleanup(self.world.close)

    def at(self, hour):
        return datetime(2026, 11, 25, hour, tzinfo=timezone(timedelta(hours=8)))

    def messages(self, hour, **kwargs):
        return build_messages(
            self.cfg, self.world.persona, self.world.state, self.world.relations,
            self.world.memory, self.world.room, self.at(hour), scene="game",
            incoming="测试输入", groups=self.world.groups, ids=self.world.ids, **kwargs)

    async def test_sleep_modes_match_core_prompt_and_runtime_at_boundaries(self):
        rows = [
            ("off", 23, "关闭：角色不需要睡眠", "awake"),
            ("on", 14, "开启：角色当前正在睡眠", "sleep"),
            ("auto", 14, "自动：角色会在23:00-08:00时间段内睡觉，当前没有睡觉", "awake"),
            ("auto", 22, "当前没有睡觉", "presleep"),
            ("auto", 23, "当前正在睡觉", "sleep"),
            ("auto", 7, "当前正在睡觉", "sleep"),
            ("auto", 8, "当前没有睡觉", "awake"),
        ]
        for mode, hour, label, expected_phase in rows:
            with self.subTest(mode=mode, hour=hour):
                self.world.state.data.setdefault("settings", {})["sleep"] = mode
                text = self.messages(hour, phase="sleep")[0]["content"]
                self.assertIn(label, text)
                self.assertEqual(text.count("【睡眠】"), 1)
                self.assertEqual(self.world.sleep_phase(self.at(hour)), expected_phase)
                self.assertEqual("脑子是糊的" in text, expected_phase == "sleep")
                self.assertEqual("【快到睡觉时间了】" in text, expected_phase == "presleep")
                if expected_phase == "sleep":
                    self.assertLess(text.index("【睡眠】"), text.index("脑子是糊的"))

    async def test_refresh_recomputes_sleep_and_keeps_original_input_out_of_prompt(self):
        self.world.state.data.setdefault("settings", {})["sleep"] = "on"
        messages = self.messages(14)
        self.world.state.data["settings"]["sleep"] = "off"
        refreshed = messages.refresh(self.world)
        text = refreshed[0]["content"]
        self.assertIn("【睡眠】关闭：角色不需要睡眠", text)
        self.assertNotIn("脑子是糊的", text)
        self.assertNotIn("测试输入", text)
        self.assertNotEqual(messages.updated_at, refreshed.updated_at)

    async def test_explicit_auto_overrides_disabled_config_and_command_persists_it(self):
        self.cfg.sleep_enabled = False
        self.assertEqual(self.world.sleep_mode(), "off")
        with patch.object(self.world.commands, "can", return_value=True):
            for mode in ("on", "off", "auto"):
                await self.world.commands.handle("owner", "爸爸", "%sleep " + mode, reply=AsyncMock())
                self.assertEqual(self.world.state.data["settings"]["sleep"], mode)
                self.assertEqual(self.world.sleep_mode(), mode)
        self.assertTrue(self.world.state.data["settings"]["sleep_changed_at"])
        self.assertEqual(self.world.sleep_phase(self.at(23)), "sleep")
        self.assertEqual(self.world.sleep_phase(self.at(14)), "awake")

    async def test_final_round_rule_remains_inside_dated_prompt_before_context(self):
        self.world.llm.turn = AsyncMock(return_value={"content": "完成", "tool_calls": []})
        session = Session(Job("test"))
        messages = self.messages(14)
        await self.world._run(messages, session=session, ctx={"scene": "game"}, rounds=1)
        request = self.world.llm.turn.await_args.args[0]
        self.assertEqual(request[0]["role"], "system")
        self.assertTrue(all(m["role"] != "system" for m in request[1:]))
        prompt = request[0]["content"]
        rule = get_store(self.cfg).render("scenes/last_round.md")
        self.assertLess(prompt.index(rule), prompt.index("【Session 提示词结束】"))
        self.assertEqual(prompt.splitlines()[-2], "【提示词更新时间：" + session.prompt_updated_at + "】")
        self.assertLess(prompt.index(rule), prompt.index("【提示词更新时间："))
        self.assertIn("【上下文起点时间：" + session.context_started_at, request[1]["content"])
        self.assertNotIn("上下文起点时间", prompt)

    async def test_auto_presleep_works_for_non_default_hours(self):
        self.assertEqual(phase(self.at(1), 2, 8), "presleep")
        self.assertEqual(phase(self.at(8), 9, 17), "presleep")
        self.assertEqual(phase(self.at(14), 23, 8, mode="on"), "sleep")
        self.assertEqual(phase(self.at(23), 23, 8, mode="off"), "awake")
