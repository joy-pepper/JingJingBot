"""跨天历史在提示词、工具和恢复入口中都保留消息日期。"""
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch

from world.clock import format_time, human
from world.config import WorldConfig
from world.engine import World
from world.prompt import TIME_GUIDANCE, _fmt_short, build_messages
from world.tools import Toolbox


class ChatDateTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        root = Path(temporary.name)
        mods = root / "mod"
        mods.mkdir()
        self.world = World(WorldConfig(
            root / "brain", root / "room", root / "image", root / "audio", "", "", ""),
            mod_root=mods)
        self.addAsyncCleanup(self.world.close)
        self.conv = "reader"
        zone = timezone(timedelta(hours=8))
        for day, text in (
            (datetime(2025, 12, 31, 18, 0, tzinfo=zone), "明天再玩。"),
            (datetime(2026, 1, 1, 18, 0, tzinfo=zone), "今天想做什么？"),
        ):
            self.world.memory.log("msg", text, {"conversation": self.conv, "who": "爸爸"}, dt=day)
        self.now = datetime(2026, 1, 2, 18, 30, tzinfo=zone)

    def assert_dates(self, text):
        self.assertIn("2025-12-31 18:00（UTC+08:00）", text)
        self.assertIn("2026-01-01 18:00（UTC+08:00）", text)

    async def test_automatic_context_and_recent_events_preserve_dates(self):
        world = self.world
        messages = build_messages(
            world.cfg, world.persona, world.state, world.relations,
            world.memory, world.room, self.now,
            conversation=self.conv, contact_id=self.conv, preview=True)
        rendered = "\n".join(message["content"] for message in messages)
        self.assertIn('[2025-12-31 18:00]', rendered)
        self.assertIn('[2026-01-01 18:00]', rendered)
        self.assertIn("【现在】2026-01-02 18:30（UTC+08:00）", rendered)
        self.assertIn(TIME_GUIDANCE, rendered)
        self.assert_dates(_fmt_short(world.memory.chat_log(self.conv)))

    async def test_read_messages_returns_dates_without_changing_stored_timestamps(self):
        world = self.world
        original = world.memory.chat_log(self.conv)
        toolbox = Toolbox(world.state, world.room, world.memory, world.relations,
                          ctx={"conversation": self.conv})
        self.assert_dates(await toolbox.execute("read_messages", {}))
        self.assertEqual(world.memory.chat_log(self.conv), original)

    async def test_new_and_refreshed_prompts_share_spoken_events_without_other_private_chat(self):
        world = self.world
        now = datetime.now().astimezone()
        scenes = (("game", "game"), ("live", "live"), ("c2c", self.conv), ("dialogue", "voice:test"))
        def build(scene, conversation):
            return build_messages(world.cfg, world.persona, world.state, world.relations,
                                  world.memory, world.room, now, scene=scene,
                                  conversation=conversation, preview=True)
        before = {(scene, conv): build(scene, conv) for scene, conv in scenes}
        world.memory.log("msg", "其他私聊的入站秘密", {"conversation": "another-person"}, dt=now)
        world.memory.log("say", "其他私聊的文字回复秘密",
                         {"conversation": "another-person", "via": "send_message"}, dt=now)
        world.memory.log("tool", 'speak_out({"text":"未播出的后半句"})', dt=now)
        world.memory.record_speech(dict(speech_id="public-spoken-event", status="interrupted",
                                       played_text="测试弹幕已经回答过了", unplayed_text="未播出的后半句",
                                       playback_seconds=1, created_at=now.isoformat(), settled_at=now.isoformat()),
                                   session_id="another-session", scene="live")
        for scene, conv in scenes:
            with self.subTest(scene=scene):
                for messages in (build(scene, conv), before[scene, conv].refresh(world)):
                    text = "\n".join(m["content"] for m in messages)
                    self.assertIn("角色说过：测试弹幕已经回答过了", text)
                    self.assertNotIn("其他私聊的入站秘密", text)
                    self.assertNotIn("其他私聊的文字回复秘密", text)
                    self.assertNotIn("未播出的后半句", text)

    async def test_resume_has_current_time_and_dated_history(self):
        world = self.world
        runner = AsyncMock(return_value=({}, SimpleNamespace(log=[]), 0))
        with patch.object(world, "_run", runner), patch.object(world, "_record"), \
                patch("world.engine.datetime") as clock:
            clock.now.return_value = self.now
            await world.on_resume(self.conv)
        system = runner.await_args.args[0][0]["content"]
        self.assertIn('[2025-12-31 18:00]', system)
        self.assertIn('[2026-01-01 18:00]', system)
        self.assertIn("【现在】" + human(self.now.astimezone()), system)
        self.assertIn(TIME_GUIDANCE, system)

    async def test_group_summary_preserves_dates_and_name_resolution(self):
        rows = self.world.memory.chat_log(self.conv)
        path = self.world.groups._log_path("test")
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("\n".join(json.dumps({
            "ts": row["ts"], "name": "群昵称", "member": "reader", "text": row["text"],
        }, ensure_ascii=False) for row in rows), encoding="utf-8")
        output = self.world.groups.format("test", name_of=lambda row: "爸爸")
        self.assert_dates(output)
        self.assertIn("爸爸：明天再玩。", output)

    async def test_legacy_missing_times_and_offsets_remain_explicit(self):
        for raw in (None, "", "invalid"):
            self.assertEqual(format_time(raw), "（时间未知）")
        self.assertEqual(format_time("2025-12-31"), "2025-12-31（时刻未知）")
        self.assertEqual(format_time("2025-12-31T18:00:00"),
                         "2025-12-31 18:00（时区未记录）")
        self.assertEqual(format_time("2026-01-01T00:30:00Z"),
                         "2026-01-01 00:30（UTC+00:00）")
        self.assertEqual(format_time("2025-12-31T18:00:00-05:00"),
                         "2025-12-31 18:00（UTC-05:00）")
