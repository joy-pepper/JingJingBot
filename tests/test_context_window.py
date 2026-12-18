"""上下文按完整工具组滑动，保留最近输入并为输出留足预算。"""
from copy import deepcopy
import tempfile
from pathlib import Path
import unittest

from config import ConfigError
from world.context_config import DEFAULTS, load
from world.session_context import slide_context, estimate_tokens, context_start, dated, ContextBudgetError
from world.stack import Session
from world.jobs import Job


class ContextWindowTests(unittest.TestCase):
    def setUp(self):
        self.cfg = dict(DEFAULTS, window_tokens=8000, reserve_tokens=500, max_history_messages=16)
        self.prompt = [{"role": "system", "content": "当前规则" * 30}]
        self.tools = [{"type": "function", "function": {"name": "observe", "description": "查看状态" * 20}}]

    def test_keeps_latest_user_input_and_complete_multi_tool_groups(self):
        rows = [context_start("2026-11-27T01:00:00+08:00"),
                {"role": "user", "content": dated("最近用户要求不能丢掉", "输入")}]
        for n in range(20):
            rows.extend([{"role": "assistant", "content": "准备操作", "tool_calls": [{"id": "a%d" % n}, {"id": "b%d" % n}]},
                         {"role": "tool", "tool_call_id": "a%d" % n, "content": "观察结果" * 70},
                         {"role": "tool", "tool_call_id": "b%d" % n, "content": "另一结果" * 70}])
        original = deepcopy(rows)
        kept, dropped = slide_context(rows, self.prompt, self.tools, 1000, self.cfg)
        self.assertGreater(dropped, 0)
        self.assertEqual(rows, original)
        self.assertEqual(kept[0], original[0])
        self.assertIn("最近用户要求不能丢掉", str(kept))
        self.assertLessEqual(len(kept), 16)
        self.assertLessEqual(estimate_tokens(self.prompt + kept, self.tools) + 1000 + 500, 8000)
        pending = set()
        for row in kept:
            if row.get("tool_calls"):
                pending.update(call["id"] for call in row["tool_calls"])
            if row["role"] == "tool":
                self.assertIn(row["tool_call_id"], pending)
                pending.remove(row["tool_call_id"])
        self.assertFalse(pending)
        self.assertEqual(kept[-1]["tool_call_id"], "b19")

    def test_normal_context_is_unchanged(self):
        rows = [context_start("2026-11-27"), {"role": "user", "content": dated("你好", "输入")}]
        kept, count = slide_context(rows, self.prompt, self.tools, 1000, self.cfg)
        self.assertIs(kept, rows)
        self.assertEqual(count, 0)

    def test_session_owns_trim_progress_and_has_only_one_notice(self):
        session = Session(Job("test"), messages=[context_start("2026-11-27")])
        for n in range(70):
            session.messages.append({"role": "user", "content": dated("旧问题" * 30 + str(n), "输入")})
        self.assertGreater(session.slide_context(self.prompt, self.tools, 1000, self.cfg), 0)
        first = session.context_dropped_messages
        for n in range(50):
            session.messages.append({"role": "user", "content": dated("新的问题" * 30 + str(n), "输入")})
        session.slide_context(self.prompt, self.tools, 1000, self.cfg)
        self.assertGreater(session.context_dropped_messages, first)
        self.assertEqual(sum(row.get("content", "").startswith("【上下文滑动】") for row in session.messages), 1)
        self.assertIn("新的问题", str(session.messages))

    def test_oversized_latest_input_or_fixed_prompt_fails_before_request(self):
        for prompt, rows in ((self.prompt, [{"role": "user", "content": dated("巨大输入" * 3000, "输入")}]),
                             ([{"role": "system", "content": "巨大提示词" * 3000}], [{"role": "user", "content": "你好"}])):
            with self.assertRaises(ContextBudgetError):
                slide_context(rows, prompt, self.tools, 1000, self.cfg)

    def test_invalid_config_is_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "context.json"
            for text in ('{"window_tokens":100}', '{"max_history_messages":1}', '{"trim_target_ratio":2}'):
                path.write_text(text, encoding="utf-8")
                with self.assertRaises(ConfigError):
                    load(path)
