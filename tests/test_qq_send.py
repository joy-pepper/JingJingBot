# -*- coding: utf-8 -*-
"""用假的 botpy http 会话验证发送层：路劲、payload、错误码处理。

运行：
    .venv\Scripts\python.exe tests\test_qq_send.py -v
"""
from __future__ import annotations

import asyncio
import json
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from mod.qq.config import QQConfig  # noqa: E402
from mod.qq.qq import QQ, QQApiError  # noqa: E402


class FakeResponse:
    def __init__(self, status, body):
        self.status = status
        self._body = body

    async def text(self):
        return self._body

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return False


class FakeSession:
    def __init__(self, responses):
        self.responses = list(responses)
        self.calls = []

    def post(self, url, json=None, headers=None, timeout=None):
        self.calls.append({"url": url, "json": json})
        status, body = self.responses.pop(0) if len(self.responses) > 1 else self.responses[0]
        return FakeResponse(status, body)


class FakeHttp:
    def __init__(self, session, sandbox=False):
        self.is_sandbox = sandbox
        self._session = session
        self._headers = {"Authorization": "QQBot fake"}
        self.checked = 0

    async def check_session(self):
        self.checked += 1


class FakeBot:
    def __init__(self, http):
        self.http = http


def ok_body(msg_id="M1"):
    return json.dumps({"id": msg_id, "timestamp": "2026-01-01T00:00:00+08:00"}, ensure_ascii=False)


class TestQQPost(unittest.TestCase):
    def test_success_path_and_payload(self):
        session = FakeSession([(200, ok_body())])
        qq = QQ(FakeBot(FakeHttp(session)), QQConfig(chunk_chars=1000, max_chunks=4))

        sent = asyncio.run(qq.send_text("OPENID1", "你好", msg_id="MSG1"))

        self.assertEqual(sent, 1)
        call = session.calls[0]
        self.assertTrue(call["url"].endswith("/v2/users/OPENID1/messages"))
        self.assertEqual(call["json"]["msg_type"], 0)
        self.assertEqual(call["json"]["content"], "你好")
        self.assertEqual(call["json"]["msg_id"], "MSG1")
        self.assertEqual(call["json"]["msg_seq"], 1)

    def test_sandbox_host(self):
        session = FakeSession([(200, ok_body())])
        qq = QQ(FakeBot(FakeHttp(session, sandbox=True)), QQConfig())
        asyncio.run(qq.send_text("U", "hi"))
        self.assertIn("sandbox.api.sgroup.qq.com", session.calls[0]["url"])

    def test_dedup_does_not_resend(self):
        """平台说"已去重"= 这条已经送达过，绝不能换 msg_seq 再发一遍。"""
        dedup = json.dumps({"code": 40054005, "message": "消息被去重"}, ensure_ascii=False)
        session = FakeSession([(400, dedup), (200, ok_body())])
        qq = QQ(FakeBot(FakeHttp(session)), QQConfig())

        sent = asyncio.run(qq.send_text("U", "hi", msg_id="M1"))

        self.assertEqual(len(session.calls), 1)
        self.assertEqual(sent, 0, "被去重说明没送达，不能算成功")

    def test_too_long_splits(self):
        too_long = json.dumps({"code": 40054007, "message": "消息长度超限"}, ensure_ascii=False)
        session = FakeSession([(400, too_long), (200, ok_body()), (200, ok_body())])
        qq = QQ(FakeBot(FakeHttp(session)), QQConfig())

        text = "A" * 600
        asyncio.run(qq.send_text("U", text, msg_id="M1"))

        self.assertEqual(len(session.calls), 3)
        self.assertEqual(len(session.calls[1]["json"]["content"]), 300)
        self.assertEqual(len(session.calls[2]["json"]["content"]), 300)

    def test_expired_raises(self):
        expired = json.dumps({"code": 304103, "message": "消息ID已过期"}, ensure_ascii=False)
        session = FakeSession([(400, expired)])
        qq = QQ(FakeBot(FakeHttp(session)), QQConfig())

        with self.assertRaises(QQApiError) as ctx:
            asyncio.run(qq.send_text("U", "hi", msg_id="M1"))
        self.assertEqual(ctx.exception.code, 304103)

    def test_multi_chunk_seq(self):
        session = FakeSession([(200, ok_body())])
        qq = QQ(FakeBot(FakeHttp(session)), QQConfig(chunk_chars=200, max_chunks=4))

        sent = asyncio.run(qq.send_text("U", "字" * 500, msg_id="M1"))

        self.assertEqual(sent, 3)
        self.assertEqual([c["json"]["msg_seq"] for c in session.calls], [1, 2, 3])
        for call in session.calls:
            self.assertLessEqual(len(call["json"]["content"]), 200)

    def test_typing_payload(self):
        session = FakeSession([(200, ok_body())])
        qq = QQ(FakeBot(FakeHttp(session)), QQConfig())
        asyncio.run(qq.send_typing("U", "M1", seq=1))
        payload = session.calls[0]["json"]
        self.assertEqual(payload["msg_type"], 6)
        self.assertEqual(payload["input_notify"]["input_type"], 1)


    def test_seq_increments_within_same_msg(self):
        """同一 msg_id 连发两条：第二条必须用 msg_seq=2，否则会被平台去重吃掉。"""
        session = FakeSession([(200, ok_body())])
        qq = QQ(FakeBot(FakeHttp(session)), QQConfig())

        asyncio.run(qq.send_text("U", "第一句", msg_id="M1", start_seq=1))
        first = qq.last_seq
        asyncio.run(qq.send_text("U", "第二句", msg_id="M1", start_seq=first + 1))

        self.assertEqual([c["json"]["msg_seq"] for c in session.calls], [1, 2])
        self.assertEqual(qq.last_seq, 2)


if __name__ == "__main__":
    unittest.main(verbosity=2)