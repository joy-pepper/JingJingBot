# -*- coding: utf-8 -*-
"""本地自测：不需要 QQ / DeepSeek 真实凭据。

运行：
    .venv\Scripts\python.exe tests\test_local.py -v
"""
from __future__ import annotations

import asyncio
import json
import sys
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from mod.qq.config import QQConfig  # noqa: E402
from world.llm import LLM
from world.config import WorldConfig  # noqa: E402
from mod.qq.qq import QQ, compose, split_text, strip_mentions  # noqa: E402


class _MockHandler(BaseHTTPRequestHandler):
    def do_POST(self):  # noqa: N802
        length = int(self.headers.get("Content-Length", 0))
        body = json.loads(self.rfile.read(length) or b"{}")
        messages = body.get("messages") or []
        last = messages[-1]["content"] if messages else ""
        payload = {
            "model": body.get("model", "mock"),
            "choices": [{"message": {"role": "assistant", "content": "回声：" + last}}],
            "usage": {"prompt_tokens": 3, "completion_tokens": 4},
        }
        if body.get("stream"):
            event = {"choices": [{"delta": {"content": "回声：" + last}, "finish_reason": "stop"}],
                     "usage": {"total_tokens": 7}}
            data = ("data: " + json.dumps(event, ensure_ascii=False) + "\n\ndata: [DONE]\n\n").encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)
            return
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def log_message(self, *args):  # 静默
        pass


class TestSplit(unittest.TestCase):
    def test_short(self):
        self.assertEqual(split_text("你好", 100), ["你好"])

    def test_empty(self):
        self.assertEqual(split_text("   ", 100), [])

    def test_chunks_within_limit(self):
        text = "\n".join("第%d段：%s" % (i, "内容" * 300) for i in range(6))
        chunks = split_text(text, 500)
        self.assertGreater(len(chunks), 1)
        for chunk in chunks:
            self.assertLessEqual(len(chunk), 500)

    def test_no_content_lost(self):
        text = "字" * 2400
        chunks = split_text(text, 1000)
        self.assertEqual("".join(chunks), text)

    def test_compose_cap(self):
        text = "\n".join("行%d %s" % (i, "x" * 400) for i in range(20))
        chunks = compose(text, 500, 4)
        self.assertEqual(len(chunks), 4)
        self.assertTrue(chunks[-1].startswith("行"))
        self.assertIn("省略", chunks[-1])

    def test_mentions(self):
        self.assertEqual(strip_mentions("<@!123456> 你好"), "你好")


class TestLLMMock(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.server = ThreadingHTTPServer(("127.0.0.1", 0), _MockHandler)
        cls.port = cls.server.server_address[1]
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()

    def _settings(self):
        return WorldConfig(Path("."), Path("."), Path("."), Path("."), "test-key",
                           "http://127.0.0.1:%d" % self.port, "mock")

    def test_chat(self):
        async def invoke():
            client = LLM(self._settings())
            try:
                result = await client.turn([{"role": "user", "content": "在吗"}])
                return result["content"]
            finally:
                await client.close()
        self.assertEqual(asyncio.run(invoke()), "回声：在吗")

    def test_chat_url(self):
        self.assertEqual(
            self._settings().chat_url, "http://127.0.0.1:%d/chat/completions" % self.port
        )


class TestPayload(unittest.TestCase):
    def test_c2c_payload(self):
        qq = QQ(None, QQConfig(chunk_chars=100, max_chunks=2))
        payload = qq._payload("你好", "MSG1", 1)
        self.assertEqual(payload["msg_type"], 0)
        self.assertEqual(payload["content"], "你好")
        self.assertEqual(payload["msg_id"], "MSG1")
        self.assertEqual(payload["msg_seq"], 1)

    def test_markdown_payload(self):
        qq = QQ(None, QQConfig(markdown=True))
        payload = qq._payload("**hi**", None, 2)
        self.assertEqual(payload["msg_type"], 2)
        self.assertIn("markdown", payload)
        self.assertNotIn("msg_id", payload)


class TestConfig(unittest.TestCase):
    def test_problems(self):
        problems = QQConfig().problems()
        self.assertTrue(any("app.json 中的 qq.appid" in p for p in problems))

    def test_ok(self):
        s = QQConfig(appid="123456", appsecret="a" * 32)
        self.assertEqual(s.problems(), [])

    def test_allowed(self):
        self.assertTrue(QQConfig().allowed("anyone"))
        self.assertTrue(QQConfig(allowed_openids=["u1"]).allowed("u1"))
        self.assertFalse(QQConfig(allowed_openids=["u1"]).allowed("u2"))


if __name__ == "__main__":
    unittest.main(verbosity=2)