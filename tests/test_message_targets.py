"""文字收件人提示与真实工具发送条件一致，不从称呼或管理员身份补造渠道。"""
from copy import deepcopy
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import AsyncMock

from world.config import WorldConfig
from world.engine import World
from world.jobs import Job
from world.prompts_view import sections
from world.scheduler import IncomingMessage
from world.stack import Session
from world.transport import TransportRouter


def call(name, **arguments):
    return {"id": name, "type": "function", "function": {
        "name": name, "arguments": json.dumps(arguments, ensure_ascii=False)}}


class MessageTargetTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        root = Path(temporary.name)
        cfg = WorldConfig(root / "brain", root / "room", root / "image", root / "audio", "", "", "")
        self.router = TransportRouter()
        self.router.register("web", None)
        self.emitter = AsyncMock()
        self.world = World(cfg, emitter=self.emitter, mod_root=root / "mod",
                           validate_target=self.router.validate_target)
        self.addAsyncCleanup(self.world.close)
        self.world.relations.touch("dad", "爸爸")
        self.world.relations.owner = "dad"
        self.requests = []

    async def run_calls(self, ctx, calls, *, session=None, allow_tools_last=True):
        turns = [{"tool_calls": calls}, {"tool_calls": []}]
        async def turn(messages, **kwargs):
            self.requests.append(deepcopy(messages))
            return turns.pop(0)
        self.world.llm.turn = turn
        return await self.world._run(
            [{"role": "system", "content": "测试场景"}, {"role": "user", "content": "测试输入"}],
            ctx=ctx, session=session, rounds=2, allow_tools_last=allow_tools_last)

    def system(self, index=0):
        return "\n".join(row["content"] for row in self.requests[index] if row["role"] == "system")

    async def test_game_without_default_target_gives_actionable_error_and_does_not_send(self):
        _, toolbox, spoke = await self.run_calls(
            {"scene": "game", "conversation": "game"},
            [call("send_message", text="爸爸，游戏连接失败了")])
        self.assertIn("默认文字接收对象状态：未设置", self.system())
        self.assertIn("当前 Session 没有默认文字接收对象", toolbox.log[0])
        self.assertIn("请填写 who", toolbox.log[0])
        self.assertIn("不表示对方不在线", toolbox.log[0])
        self.assertNotIn("现在没人听", toolbox.log[0])
        self.assertEqual(toolbox.outbox, [])
        self.assertEqual(spoke, 0)
        self.emitter.assert_not_awaited()

    async def test_reply_address_overrides_identity_and_prompt_matches_actual_send(self):
        await self.run_calls(
            {"scene": "custom_chat", "user_id": "dad", "reply_to": "web:current-lane"},
            [call("send_message", text="收到")])
        self.assertIn("默认文字接收对象状态：已设置", self.system())
        self.assertIn("默认文字接收对象：web:current-lane", self.system())
        self.emitter.assert_awaited_once_with("web:current-lane", "收到")

    async def run_reply_batch(self, receipt, *, text_reply=False):
        calls = [call("speak_out", text="已播出的回答，尚未播出的后半句")]
        if text_reply:
            calls.append(call("send_message", text="同步发送的文字回复"))
        self.world.speech.speak = AsyncMock(return_value=receipt)
        self.world.llm.turn = AsyncMock(side_effect=[{"tool_calls": calls}, {"tool_calls": []}])
        return await self.world.on_batch([IncomingMessage(
            "dad", "测试弹幕123", "爸爸", "c2c", reply_to="web:dad", conversation="dad")])

    async def test_resume_note_includes_spoken_reply_and_text_delivery(self):
        receipt = dict(status="completed", played_text="已经回答过的弹幕",
                       playback_seconds=1, settled_at="2026-11-28T21:39:30.000+08:00")
        result = await self.run_reply_batch(receipt, text_reply=True)
        note = result["resume_note"]
        self.assertIn("已经回答过的弹幕", note)
        self.assertIn("同步发送的文字回复", note)
        self.assertIn(receipt["settled_at"], note)
        self.assertNotIn("没有发送回复", note)
        self.assertNotIn("尚未播出的后半句", note)
        self.emitter.assert_awaited_once_with("web:dad", "同步发送的文字回复")

    async def test_resume_note_reports_only_played_part_of_interrupted_speech(self):
        receipt = dict(status="interrupted", played_text="已播出的回答", unplayed_text="尚未播出的后半句",
                       playback_seconds=.5, settled_at="2026-11-28T21:39:30.000+08:00")
        result = await self.run_reply_batch(receipt)
        self.assertIn("interrupted", result["resume_note"])
        self.assertIn("实际播出：已播出的回答", result["resume_note"])
        self.assertNotIn("尚未播出的后半句", result["resume_note"])
        self.assertNotIn("没有发送回复", result["resume_note"])
        self.emitter.assert_not_awaited()

    async def test_resume_note_does_not_claim_unplayed_speech_was_delivered(self):
        receipt = dict(status="failed", played_text="", unplayed_text="尚未播出的后半句",
                       playback_seconds=0, settled_at="2026-11-28T21:39:30.000+08:00")
        result = await self.run_reply_batch(receipt)
        self.assertIn("没有发送回复", result["resume_note"])
        self.assertNotIn("尚未播出的后半句", result["resume_note"])
        receipt.update(status="interrupted", playback_seconds=.5)
        result = await self.run_reply_batch(receipt)
        self.assertIn("已播放 0.500 秒，无法确认完整文字", result["resume_note"])
        self.assertNotIn("没有发送回复", result["resume_note"])

    async def test_explicit_name_works_without_a_default_receiver(self):
        self.world.state.data["reply_routes"] = {"dad": "web:dad"}
        await self.run_calls({"scene": "custom_activity"},
                             [call("send_message", who="爸爸", text="给你的文字通知")])
        self.assertIn("默认文字接收对象状态：未设置", self.system())
        self.emitter.assert_awaited_once_with("web:dad", "给你的文字通知")

    async def test_invalid_default_address_is_reported_without_claiming_it_is_available(self):
        _, toolbox, _ = await self.run_calls(
            {"scene": "custom_activity", "user_id": "dad"}, [call("send_message", text="你好")])
        self.assertIn("默认文字接收对象状态：不可用", self.system())
        self.assertIn("缺少渠道", self.system())
        self.assertIn("缺少渠道", toolbox.log[0])
        self.emitter.assert_not_awaited()

    async def test_resume_refreshes_receiver_status_and_keeps_it_out_of_history(self):
        ctx = {"scene": "custom_chat", "reply_to": "web:old"}
        session = Session(Job("custom"), job_id="test", scene="custom_chat")
        async def wait(*args):
            session.begin_pause("测试挂起")
            ctx["reply_to"] = "web:new"
            session.end_pause()
        session.control.waiter = wait
        await self.run_calls(ctx, [call("system_wait", seconds=0)], session=session,
                             allow_tools_last=False)
        self.assertIn("默认文字接收对象：web:old", self.system(0))
        self.assertIn("默认文字接收对象：web:new", self.system(1))
        self.assertNotIn("默认文字接收对象：web:old", self.system(1))
        self.assertEqual(self.system(1).count("【文字消息发送】"), 1)
        self.assertLess(self.system(1).index("【文字消息发送】"), self.system(1).index("【Session 提示词结束】"))
        self.assertNotIn("【文字消息发送】", str(session.messages))

    async def test_prompt_preview_uses_known_route_and_shows_tick_without_a_default(self):
        self.world.state.data["reply_routes"] = {"dad": "web:dad"}
        preview = {item["key"]: item["text"] for item in sections(self.world)}
        self.assertIn("默认文字接收对象：web:dad", preview["c2c"])
        self.assertIn("默认文字接收对象状态：未设置", preview["tick"])
        self.assertIn("source:messaging.md", preview)
