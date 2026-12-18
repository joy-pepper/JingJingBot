# -*- coding: utf-8 -*-
"""同一轮里的 say / system_wait / say 应该按顺序、带间隔执行。"""
from __future__ import annotations

import asyncio
import sys
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from world.config import WorldConfig  # noqa: E402
from world.engine import World  # noqa: E402
from world.persona import seed  # noqa: E402
from world.smoke import FakeLLM, tc  # noqa: E402
from world.trace import Trace  # noqa: E402
import shutil, tempfile  # noqa: E402


class TestInlineWait(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="dsh-iw-"))
        # 测试只验证内联等待，不能继承本机模型路由和真实 API 凭据。
        base = WorldConfig(self.tmp / "brain", self.tmp / "room",
                           self.tmp / "image", self.tmp / "audio", "", "", "")
        base.ensure_dirs()
        seed(base)
        self.world = World(base, trace=Trace(level="off"), mod_root=self.tmp / "mods")
        self.sent = []

        async def emit(target, text):
            self.sent.append((time.time(), text))

        self.world.emitter = emit

        async def waiter(signal, seconds, reason, conv):
            await asyncio.sleep(seconds)

        from types import SimpleNamespace
        from world.stack import Session
        self.session = Session(job=SimpleNamespace(kind="message"))
        self.session.control.waiter = waiter

    async def asyncTearDown(self):
        await self.world.close()
        shutil.rmtree(self.tmp, ignore_errors=True)

    async def test_wait_splits_messages(self):
        self.world.llm = FakeLLM([
            {"tool_calls": [
                tc("send_message", text="五"),
                tc("system_wait", seconds=0.2),
                tc("send_message", text="四"),
            ]},
            {"tool_calls": []},
        ])
        await self.world.on_message("u1", "开始倒计时", nickname="测试人员1",
                                     session=self.session)
        self.assertEqual([t for _, t in self.sent], ["五", "四"], self.sent)
        gap = self.sent[1][0] - self.sent[0][0]
        self.assertGreaterEqual(gap, 0.18, "两条消息之间应该有等待间隔")


if __name__ == "__main__":
    unittest.main(verbosity=2)
