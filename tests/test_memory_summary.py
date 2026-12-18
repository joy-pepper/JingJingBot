"""模拟 LLM 验证分批整理、失败续跑、午夜和隐私，不调用真实模型。"""
from datetime import datetime, timedelta
import asyncio
import json
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch
import httpx

from world.consolidate import Consolidator
from world.clock import local_time
from world.hourly import Hourly
from world.long_memory import MemoryChangeError, stamp
from world.llm import LLMError
from world.memory import Memory
from world.memory_config import DEFAULTS
from world.memory_summary import SummaryRunner, materialize_mid, mid_sources, source_record


class FakeLLM:
    def __init__(self, planner=None):
        self.calls = []
        self.planner = planner or (lambda payload, index: {"operations": [], "mid": []})

    async def turn(self, messages, **kwargs):
        payload = json.loads(messages[-1]["content"])
        self.calls.append((payload, kwargs, messages))
        result = self.planner(payload, len(self.calls))
        if isinstance(result, BaseException):
            raise result
        if "content" in result:
            return result
        return {"content": json.dumps(result, ensure_ascii=False), "finish": "stop"}


class TestMemorySummary(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="dsh-summary-")
        self.brain = Path(self.tmp.name)
        self.mem = Memory(self.brain, dict(DEFAULTS, source_batch_limit=3, maintenance_batch_limit=2))
        self.cfg = SimpleNamespace(brain_dir=self.brain)
        self.start = datetime(2026, 11, 20, 13).astimezone()

    def tearDown(self):
        self.mem.close()
        self.tmp.cleanup()

    def rows(self, count=8, dt=None):
        for index in range(count):
            self.mem.log("msg", "爸爸说的重要内容 %d" % index,
                         {"scene": "c2c", "conversation": "u1", "user_id": "u1"},
                         dt=(dt or self.start) + timedelta(minutes=index % 60, seconds=index % 60))

    async def test_hourly_updates_long_and_replays_mid_once(self):
        self.rows()
        self.mem.add_long([dict(text="爸爸过去喜欢红茶", people=["爸爸"])], self.start - timedelta(days=1))
        original = self.mem.long_events()
        def plan(data, index):
            if index > 1:
                return {"operations": [], "mid": []}
            old = data["candidates"][0]
            return {"operations": [dict(op="update", id=old["id"], version=old["version"],
                                        text="爸爸现在更喜欢绿茶", sources=["S1"], reason="偏好更新")],
                    "mid": [dict(text="爸爸今天更新了喝茶偏好", sources=["S1"], people=["爸爸"])]}
        llm = FakeLLM(plan)
        hourly = Hourly(self.cfg, self.mem, llm)
        result = await hourly._run_hour(self.start)
        self.assertEqual((result["long"], result["updated"], result["archived"]), (0, 1, 0))
        self.assertEqual(self.mem.long_events()[0]["id"], original[0]["id"])
        self.assertEqual(self.mem.long_events()[0]["text"], "爸爸现在更喜欢绿茶")
        self.assertEqual(len(llm.calls), 3)
        self.assertTrue(all(call[1]["max_tokens"] == 6000 for call in llm.calls))
        self.assertIn("operations", llm.calls[0][2][0]["content"])
        self.assertIn("candidates", llm.calls[0][0])
        self.assertEqual(llm.calls[0][0]["generation_max_tokens"], 6000)
        self.assertTrue(all(row["long_term_processed"] for row in self.mem.long_store.scope_results("hourly", "2026-11-20T13")))
        self.assertEqual(len(self.mem.mid_day(self.start)), 1)
        self.assertEqual(self.mem.mid_day(self.start)[0]["sensitivity"], "private")
        await hourly._run_hour(self.start)
        self.assertEqual(len(llm.calls), 3)
        self.assertEqual(len(self.mem.mid_day(self.start)), 1)
        self.assertEqual(hourly._mid_entries(self.start, self.start + timedelta(hours=1)), [])

    async def test_truncated_output_retries_without_partial_write(self):
        evidence = source_record(dict(text="值得记住的事实", ts=self.start.isoformat()), "short", "1")
        llm = FakeLLM(lambda data, n: {"content": '{"operations":[]}', "finish": "length"} if n == 1 else
                      {"operations": [dict(op="create", text="爸爸喜欢喝红茶", sources=["S1"], reason="明确偏好")]})
        result, consumed = await SummaryRunner(self.cfg, self.mem, llm).run([evidence], stage="nightly", scope="2026-11-20")
        self.assertEqual((result["created"], consumed), (1, 1))
        self.assertIn("截断", llm.calls[1][0]["previous_error"])
        self.assertEqual(self.mem.long_store.stats()["active"], 1)
        self.assertTrue(all(call[1]["max_tokens"] == 6000 for call in llm.calls))

    async def test_large_hour_has_no_last_120_truncation(self):
        self.rows(127)
        self.mem.settings["source_batch_limit"] = 25
        llm = FakeLLM()
        result = await Hourly(self.cfg, self.mem, llm)._run_hour(self.start)
        self.assertNotIn("error", result)
        texts = [row["text"] for data, _, _ in llm.calls for row in data["sources"]]
        self.assertEqual(len(texts), 127)
        self.assertEqual(len(set(texts)), 127)
        self.assertEqual(len(llm.calls), 6)

    async def test_hourly_large_units_cover_178_sources_in_five_calls(self):
        self.rows(166)
        for index in range(12):
            self.mem.remember("需要概括的事实笔记 %d" % index, dt=self.start)
        self.mem.settings["source_batch_limit"] = 80
        llm = FakeLLM()
        result = await Hourly(self.cfg, self.mem, llm)._run_hour(self.start)
        self.assertNotIn("error", result)
        self.assertEqual([len(data["sources"]) for data, _, _ in llm.calls], [40, 40, 40, 40, 18])
        self.assertEqual(result["long"], 0)
        self.assertTrue(all(kwargs["max_tokens"] == 6000 for _, kwargs, _ in llm.calls))

    async def test_hourly_retries_invalid_plan_before_committing_long_and_mid(self):
        evidence = source_record(dict(text="真实发生的小时事件", ts=self.start.isoformat()), "short", "hourly-only")
        def plan(data, index):
            result = {"mid": [dict(text="需要记住的小时事件", sources=["S1"])]}
            if index > 1:
                result["operations"] = [dict(op="create", text="明确值得写入长期的内容", sources=["S1"], reason="明确事实")]
            return result
        llm = FakeLLM(plan)
        with patch.object(self.mem, "long_candidates", wraps=self.mem.long_candidates) as candidates:
            result, _ = await SummaryRunner(self.cfg, self.mem, llm).run(
                [evidence], stage="hourly", scope="2026-11-20T13")
        self.assertEqual(len(llm.calls), 2)
        self.assertIn("operations", llm.calls[1][0]["previous_error"])
        self.assertEqual(candidates.call_count, 2)
        self.assertEqual(self.mem.long_store.stats()["active"], 1)
        self.assertEqual(len(result["mid"]), 1)

    async def test_hourly_input_budget_still_splits_large_sources(self):
        self.mem.settings.update(source_batch_limit=80, input_budget_tokens=11000)
        sources = [source_record(dict(text="很长的一条来源" * 90, ts=self.start.isoformat()), "short", str(i)) for i in range(8)]
        llm = FakeLLM()
        runner = SummaryRunner(self.cfg, self.mem, llm)
        _, consumed = await runner.run(sources, stage="hourly", scope="2026-11-20T13")
        self.assertGreater(consumed, 0)
        self.assertLess(consumed, 8)
        self.assertLessEqual(runner.estimate(llm.calls[0][2]), 11000 - 1600)

    async def test_hourly_replays_unmarked_legacy_receipt_and_nightly_still_reads_it(self):
        self.rows()
        hourly = Hourly(self.cfg, self.mem, FakeLLM())
        scope = "2026-11-20T13"
        sources = hourly._short_entries(self.start, self.start + timedelta(hours=1))
        legacy_mid = dict(id="legacy-stable-mid", text="旧版已提交但未落入文件的摘要", weight=60,
                          people=[], sensitivity="private", observed_at=sources[0]["observed_at"],
                          recorded_at=stamp(), hour=scope, sources=[sources[0]["ref"]])
        self.mem.apply_long_changes(
            [dict(op="create", text="旧版小时整理已写入的档案", sources=["S1"], reason="旧成果")],
            "legacy-hourly-unit", {"S1": sources[0]}, [], extras={"mid": [legacy_mid]},
            stage="hourly", scope=scope, source_refs=[row["ref"] for row in sources[:3]])
        old_long = self.mem.long_events()
        await hourly._run_hour(self.start)
        self.assertEqual(sum(len(data["sources"]) for data, _, _ in hourly.llm.calls), 5)
        self.assertEqual([row["id"] for row in self.mem.mid_day(self.start)], [legacy_mid["id"]])
        self.assertEqual(self.mem.long_events(), old_long)
        await hourly._run_hour(self.start)
        self.assertEqual(len(self.mem.mid_day(self.start)), 1)
        night_llm = FakeLLM()
        await Consolidator(self.cfg, self.mem, night_llm).run(self.start)
        self.assertEqual(sum(row["kind"] == "short" for data, _, _ in night_llm.calls for row in data["sources"]), 3)
        self.assertTrue(all(kwargs["max_tokens"] == 6000 for _, kwargs, _ in night_llm.calls))

    async def test_nightly_skips_completed_hourly_sources_and_summaries_but_reads_late_inputs(self):
        self.rows()
        hourly_llm = FakeLLM(lambda data, n: {"operations": [], "mid": [dict(text="已判断过的小时事项", sources=["S1"])]})
        await Hourly(self.cfg, self.mem, hourly_llm)._run_hour(self.start)
        nightly_llm = FakeLLM()
        night = Consolidator(self.cfg, self.mem, nightly_llm)
        await night.run(self.start)
        self.assertEqual(nightly_llm.calls, [])
        self.mem.log("msg", "晚到的独立输入", dt=self.start + timedelta(minutes=59))
        self.mem.remember("晚到的独立笔记", dt=self.start + timedelta(minutes=59))
        await night.run(self.start)
        self.assertEqual({r["text"] for data, _, _ in nightly_llm.calls for r in data["sources"]},
                         {"晚到的独立输入", "晚到的独立笔记"})

    async def test_nightly_reads_failed_hourly_unit_without_repeating_successes(self):
        self.rows()
        def plan(data, index):
            if data["sources"][0]["text"].endswith(" 3"):
                return {"content": "", "finish": "length"}
            return {"operations": [], "mid": [dict(text="成功单元的摘要", sources=["S1"])]}
        result = await Hourly(self.cfg, self.mem, FakeLLM(plan))._run_hour(self.start)
        self.assertEqual(result["failed_units"], 1)
        nightly_llm = FakeLLM()
        await Consolidator(self.cfg, self.mem, nightly_llm).run(self.start)
        self.assertEqual({r["text"] for data, _, _ in nightly_llm.calls for r in data["sources"]},
                         {"爸爸说的重要内容 %d" % i for i in (3, 4, 5)})

    async def test_lightweight_hourly_receipt_does_not_hide_unjudged_sources(self):
        self.rows()
        hourly = Hourly(self.cfg, self.mem, FakeLLM())
        sources = hourly._short_entries(self.start, self.start + timedelta(hours=1))
        self.mem.apply_long_changes([], "old-mid-only", {}, [], extras={"mid": [], "long_term_processed": False},
                                    stage="hourly", scope="2026-11-20T13", source_refs=[r["ref"] for r in sources])
        llm = FakeLLM()
        await Consolidator(self.cfg, self.mem, llm).run(self.start)
        self.assertEqual(sum(len(data["sources"]) for data, _, _ in llm.calls), 8)

    async def test_cancelled_hourly_call_has_no_coverage_and_can_be_read_at_night(self):
        self.rows()
        started = asyncio.Event()
        async def waiting(*args, **kwargs):
            started.set()
            await asyncio.Event().wait()
        task = asyncio.create_task(Hourly(self.cfg, self.mem, SimpleNamespace(turn=waiting))._run_hour(self.start))
        await asyncio.wait_for(started.wait(), 2)
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        self.assertEqual(self.mem.long_store.scope_results("hourly", "2026-11-20T13"), [])
        llm = FakeLLM()
        await Consolidator(self.cfg, self.mem, llm).run(self.start)
        self.assertEqual(sum(len(data["sources"]) for data, _, _ in llm.calls), 8)

    async def test_budget_splits_sources_instead_of_growing_context(self):
        self.mem.settings.update(source_batch_limit=80, input_budget_tokens=11000)
        sources = [source_record(dict(text="很长的一条来源" * 90, ts=self.start.isoformat()), "short", str(i)) for i in range(8)]
        llm = FakeLLM()
        runner = SummaryRunner(self.cfg, self.mem, llm)
        _, consumed = await runner.run(sources, stage="nightly", scope="2026-11-20")
        self.assertGreater(consumed, 0)
        self.assertLess(consumed, 8)
        self.assertLessEqual(runner.estimate(llm.calls[0][2]), 11000 - 1600)
        self.assertEqual(len(self.mem.long_store.pending("nightly", "2026-11-20", sources)), 8 - consumed)

    async def test_failed_later_batch_resumes_only_uncommitted_sources(self):
        self.rows()
        llm = FakeLLM(lambda data, n: {"operations": [], "mid": []} if n == 1 else {"content": "broken", "finish": "stop"})
        hourly = Hourly(self.cfg, self.mem, llm)
        self.assertIn("error", await hourly._run_hour(self.start))
        self.assertEqual(len(llm.calls), 5)
        hourly.llm = llm2 = FakeLLM()
        await hourly._run_hour(self.start)
        seen = [row["text"] for payload, _, _ in llm2.calls for row in payload["sources"]]
        self.assertEqual(len(seen), 5)
        self.assertNotIn("爸爸说的重要内容 0", seen)

    async def test_llm_failure_is_bounded_and_sources_remain_pending(self):
        self.rows()
        hourly = Hourly(self.cfg, self.mem, FakeLLM(lambda data, n: LLMError("测试网络失败")))
        for _ in range(3):
            self.assertIn("error", await hourly._run_hour(self.start))
        self.assertEqual(hourly._load()["status"]["2026-11-20T13"], "error")
        self.assertEqual(self.mem.long_store.scope_results("hourly", "2026-11-20T13"), [])

    async def test_hourly_commits_units_after_truncation_and_restarts_without_duplicates(self):
        self.rows()
        def plan(data, index):
            first = data["sources"][0]["text"]
            if first.endswith(" 3"):
                return {"content": '{"operations":[', "finish": "length"}
            return {"operations": [], "mid": [dict(text="保留的小时成果：" + first, sources=["S1"])]}
        llm = FakeLLM(plan)
        hourly = Hourly(self.cfg, self.mem, llm)
        first = await hourly._run_hour(self.start)
        self.assertEqual((first["failed_units"], first["long"], first["mid"]), (1, 0, 2))
        self.assertTrue(llm.calls[-1][0]["sources"][0]["text"].endswith(" 6"))
        self.assertEqual(len(self.mem.long_store.scope_results("hourly", "2026-11-20T13")), 2)
        # 重启后只重试失败小组；之前和之后提交的成果都不能重复生成。
        settings = dict(self.mem.settings)
        self.mem.close()
        self.mem = Memory(self.brain, settings)
        retry = FakeLLM()
        result = await Hourly(self.cfg, self.mem, retry)._run_hour(self.start)
        self.assertNotIn("error", result)
        seen = [row["text"] for data, _, _ in retry.calls for row in data["sources"]]
        self.assertEqual(seen, ["爸爸说的重要内容 %d" % i for i in (3, 4, 5)])
        self.assertEqual(self.mem.long_store.stats()["active"], 0)
        self.assertEqual(len(self.mem.mid_day(self.start)), 2)

    async def test_nightly_network_failure_does_not_block_later_units_or_old_review(self):
        self.rows()
        self.mem.add_long([dict(text="需要独立复核的既有档案")], self.start - timedelta(days=1))
        def plan(data, index):
            if not data["sources"]:
                return {"operations": []}
            first = data["sources"][0]["text"]
            if first.endswith(" 3"):
                return httpx.ReadTimeout("测试最终网络请求失败")
            return {"operations": [dict(op="create", text="夜间独立成果：" + first,
                                         sources=["S1"], reason="独立新事实")]}
        llm = FakeLLM(plan)
        night = Consolidator(self.cfg, self.mem, llm)
        first = await night.run(self.start)
        self.assertEqual((first["incomplete"], first["failed_units"], first["added"]), (True, 1, 2))
        self.assertEqual(first["review_calls"], 3)
        self.assertTrue(night.needs(self.start))
        self.assertEqual(len(self.mem.long_store.scope_results("nightly", "2026-11-20")), 2)
        retry = FakeLLM()
        night.llm = retry
        result = await night.run(self.start)
        self.assertFalse(result["incomplete"])
        self.assertEqual([row["text"] for data, _, _ in retry.calls for row in data["sources"]],
                         ["爸爸说的重要内容 %d" % i for i in (3, 4, 5)])
        self.assertEqual(self.mem.long_store.stats()["active"], 3)

    async def test_failed_review_target_keeps_pending_and_next_target_can_commit(self):
        self.mem.add_long([dict(text="独立的待复核事实%d" % i) for i in range(3)], self.start)
        day = datetime.now().astimezone().strftime("%Y-%m-%d")
        failed = self.mem.long_store.maintenance(day, 1)[0]["id"]
        llm = FakeLLM(lambda data, n: {"content": "", "finish": "length"}
                      if data["review_targets"] == [failed] else {"operations": []})
        result = await Consolidator(self.cfg, self.mem, llm)._review_old()
        self.assertEqual((result["review_calls"], result["review_remaining"]), (3, 2))
        self.assertTrue(all(len(data["review_targets"]) == 1 for data, _, _ in llm.calls))
        self.assertNotEqual(llm.calls[-1][0]["review_targets"], [failed])
        self.assertIn(failed, {row["id"] for row in self.mem.long_store.maintenance(day, 10)})

    async def test_review_only_marks_one_target_even_if_multiple_are_supplied(self):
        self.mem.add_long([dict(text="待轮换的旧档案%d" % i) for i in range(3)], self.start)
        day = datetime.now().astimezone().strftime("%Y-%m-%d")
        llm = FakeLLM()
        await SummaryRunner(self.cfg, self.mem, llm).run([], stage="review", scope=day,
                                                      maintenance=self.mem.long_events())
        self.assertEqual(len(llm.calls[0][0]["review_targets"]), 1)
        self.assertEqual(self.mem.long_store.review_remaining(day), 2)

    def test_payload_times_are_local_but_transaction_evidence_stays_utc(self):
        raw = "2026-11-26T17:29:27Z"
        evidence = source_record(dict(text="凌晨发生的事实", ts=raw[:-1] + "+00:00"), "short", "local-time")
        self.mem.add_long([dict(text="需要保留事件时间的旧档案")], datetime.fromisoformat(raw[:-1] + "+00:00"))
        candidate = self.mem.long_events()[0]
        expected = datetime.fromisoformat(raw[:-1] + "+00:00").astimezone().strftime("%Y-%m-%d %H:%M:%S")
        data, refs = SummaryRunner(self.cfg, self.mem, FakeLLM())._payload(
            [evidence], [candidate], "2026-11-27", "", review_targets={candidate["id"]})
        self.assertEqual(data["sources"][0]["observed_at"], expected)
        self.assertEqual(data["candidates"][0]["observed_at"], expected)
        self.assertEqual(data["candidates"][0]["source_excerpts"][0]["observed_at"], expected)
        self.assertEqual(refs["S1"]["observed_at"], stamp(raw[:-1] + "+00:00"))
        self.assertEqual(refs["L1"]["observed_at"], candidate["observed_at"])
        self.assertIn("无需再换算时区", data["time_basis"])
        self.assertEqual(local_time(raw), expected)
        self.assertEqual(local_time(None), "时间未知")
        self.assertEqual(local_time("invalid"), "时间未知")
        self.assertEqual(local_time("2026-11-27"), "2026-11-27（时刻未知）")

    async def test_nightly_empty_operations_reviews_all_then_accepts_late_mid(self):
        self.rows(4)
        self.mem.add_long([dict(text="独立的长期事实%02d" % i) for i in range(5)], self.start)
        llm = FakeLLM()
        night = Consolidator(self.cfg, self.mem, llm)
        result = await night.run(self.start)
        self.assertFalse(result["incomplete"])
        self.assertEqual(len(llm.calls), 5)
        self.assertEqual(self.mem.long_store.stats()["active"], 5)
        self.assertFalse(night.needs(self.start))
        self.assertTrue((await night.run(self.start))["skipped"])
        self.mem.remember("晚到的当天人工笔记", dt=self.start)
        self.assertTrue(night.needs(self.start))
        await night.run(self.start)
        self.assertEqual(len(llm.calls), 6)
        self.assertEqual(llm.calls[-1][0]["sources"][0]["text"], "晚到的当天人工笔记")

    async def test_review_budget_persists_and_old_targets_rotate_across_days(self):
        self.rows(4)
        self.mem.settings["maintenance_calls_per_day"] = 1
        self.mem.add_long([dict(text="不能按容量硬删的事实%02d" % i) for i in range(5)], self.start)
        llm = FakeLLM()
        night = Consolidator(self.cfg, self.mem, llm)
        first = await night.run(self.start)
        self.assertFalse(first["incomplete"])
        self.assertEqual(first["review_remaining"], 4)
        self.assertFalse(night.needs(self.start))
        self.assertTrue((await night.run(self.start))["skipped"])
        settings = dict(self.mem.settings)
        self.mem.close()
        self.mem = Memory(self.brain, settings)
        night = Consolidator(self.cfg, self.mem, llm)
        before = len(llm.calls)
        await night._review_old()
        self.assertEqual(len(llm.calls), before)
        today = datetime.now().astimezone()
        for offset in (1, 2, 3, 4):
            class Later(datetime):
                @classmethod
                def now(cls, tz=None):
                    return today + timedelta(days=offset)
            with patch("world.consolidate.datetime", Later):
                await night._review_old()
        targets = {row["id"] for payload, _, _ in llm.calls for row in payload["candidates"] if row.get("role") == "target"}
        self.assertEqual(len(targets), 5)
        self.assertEqual(self.mem.long_store.stats()["active"], 5)

    async def test_review_create_is_rejected_but_new_source_can_create(self):
        self.mem.add_long([dict(text="爸爸喜欢养花盆")], self.start)
        llm = FakeLLM(lambda data, n: {"operations": [dict(op="create", text="凭旧记忆新增的内容", sources=["L1"], reason="不允许")]})
        runner = SummaryRunner(self.cfg, self.mem, llm)
        day = datetime.now().astimezone().strftime("%Y-%m-%d")
        with self.assertRaisesRegex(MemoryChangeError, "禁止 create"):
            await runner.run([], stage="review", scope=day, maintenance=self.mem.long_events())
        self.assertEqual(self.mem.long_store.stats()["active"], 1)
        self.assertEqual(self.mem.long_store.review_remaining(day), 1)
        self.assertEqual(self.mem.long_store.review_calls(day), 2)
        self.assertNotIn("create", llm.calls[0][0]["allowed_operations"])
        evidence = source_record(dict(text="新来源明确偏好绿茶", ts=self.start.isoformat()), "short", "new-fact")
        new_llm = FakeLLM(lambda data, n: {"operations": [dict(op="create", text="爸爸明确喜欢喝绿茶", sources=["S1"], reason="新来源")]})
        await SummaryRunner(self.cfg, self.mem, new_llm).run([evidence], stage="nightly", scope="2026-11-20")
        self.assertEqual(self.mem.long_store.stats()["active"], 2)

    async def test_reference_is_retrieved_but_not_marked_reviewed(self):
        self.mem.add_long([dict(text="小哑巴在11月2日浇到第4次", topic="花盆")], self.start)
        target = self.mem.long_events()[0]
        self.mem.add_long([dict(text="小哑巴在11月25日已经开花", topic="花盆")], self.start + timedelta(days=5))
        llm = FakeLLM()
        day = datetime.now().astimezone().strftime("%Y-%m-%d")
        await SummaryRunner(self.cfg, self.mem, llm).run([], stage="review", scope=day, maintenance=[target])
        payload = llm.calls[0][0]
        refs = [row for row in payload["candidates"] if row["role"] == "reference"]
        self.assertEqual(len(refs), 1)
        self.assertIn("开花", refs[0]["text"])
        self.assertEqual(payload["reference_coverage"], "partial_keyword_retrieval")
        self.assertEqual(self.mem.long_store.review_remaining(day), 1)

    async def test_retry_consumes_daily_review_budget(self):
        self.mem.settings["maintenance_calls_per_day"] = 1
        self.mem.add_long([dict(text="不能因为失败而丢失的档案")], self.start)
        llm = FakeLLM(lambda data, n: {"content": "", "finish": "length"})
        result = await Consolidator(self.cfg, self.mem, llm)._review_old()
        self.assertEqual(len(llm.calls), 1)
        self.assertEqual(result["review_calls"], 1)
        self.assertEqual(result["review_remaining"], 1)
        self.assertEqual(result["review_error"], "")

    async def test_budget_trimmed_context_only_commits_keep(self):
        self.mem.settings.update(input_budget_tokens=10000, maintenance_reference_limit=20)
        self.mem.add_long([dict(text="小哑巴当前浇水进度" + "说明" * 85 + str(n)) for n in range(14)], self.start)
        target = self.mem.long_events()[0]
        llm = FakeLLM()
        day = datetime.now().astimezone().strftime("%Y-%m-%d")
        await SummaryRunner(self.cfg, self.mem, llm).run([], stage="review", scope=day, maintenance=[target])
        self.assertTrue(llm.calls[0][0]["context_limited"])
        self.assertEqual(self.mem.long_store.get(target["id"])["version"], 1)

    async def test_quiet_yesterday_still_reviews_active_memory(self):
        yesterday = datetime.now().astimezone() - timedelta(days=1)
        self.mem.add_long([dict(text="爸爸的重要身份信息")], yesterday)
        llm = FakeLLM()
        night = Consolidator(self.cfg, self.mem, llm)
        self.assertTrue(night.needs(yesterday))
        self.assertFalse((await night.run(yesterday))["skipped"])
        self.assertEqual(len(llm.calls), 1)
        self.assertFalse(night.needs(yesterday))

    async def test_nightly_reads_small_hours_despite_hourly_skipped(self):
        self.rows(4)
        hourly = Hourly(self.cfg, self.mem, FakeLLM())
        for hour in range(24):
            hourly._mark("2026-11-20T%02d" % hour, "skipped")
        llm = FakeLLM()
        await Consolidator(self.cfg, self.mem, llm).run(self.start)
        self.assertEqual(sum(len(data["sources"]) for data, _, _ in llm.calls), 4)

    def test_midnight_materialization_uses_local_day_and_stable_id(self):
        midnight = self.start.replace(hour=0, minute=5)
        result = {"mid": [dict(id="stable-mid", text="凌晨发生的一个事件", weight=50, people=[], sensitivity="private",
                               observed_at=stamp(midnight), recorded_at=stamp(), hour="2026-11-20T00", sources=["s"])]}
        materialize_mid(self.mem, result)
        materialize_mid(self.mem, result)
        self.assertEqual(len(self.mem.mid_day(midnight)), 1)
        self.assertEqual(mid_sources(self.mem, midnight)[0]["raw"]["id"], "stable-mid")

    def test_legacy_23h_mid_and_24h_coverage(self):
        nextday = (self.start + timedelta(days=1)).replace(hour=0)
        self.mem.remember("旧版最后一个小时的摘要", dt=nextday, kind="hourly", extra={"hour": "2026-11-20T23"})
        self.assertEqual(len(mid_sources(self.mem, self.start)), 1)
        self.assertEqual(mid_sources(self.mem, nextday), [])
        hourly = Hourly(self.cfg, self.mem, FakeLLM())
        for hour in range(23):
            hourly._mark("2026-11-20T%02d" % hour)
        self.assertFalse(hourly.covered(self.start))
        self.assertFalse(self.mem.hourly_covered(self.start))
        hourly._mark("2026-11-20T23")
        self.assertTrue(hourly.covered(self.start))

    def test_missing_time_and_long_candidate_mid_rejected(self):
        with self.assertRaisesRegex(MemoryChangeError, "缺少"):
            source_record({"text": "没有时间的来源"}, "short", "bad")
        with self.assertRaisesRegex(MemoryChangeError, "长期候选"):
            SummaryRunner(self.cfg, self.mem, FakeLLM())._mid(
                [dict(text="反复转抄长期档案", sources=["L1"])], {"L1": {"kind": "long"}}, "batch", "hour")

    async def test_oversized_single_legacy_candidate_fails_instead_of_no_progress(self):
        self.mem.add_long([dict(text="暂时有效的旧档案")], self.start)
        row = self.mem.long_events()[0]
        self.mem.long_store.db.execute("UPDATE memories SET text=? WHERE id=?", ("巨大旧档案" * 10000, row["id"]))
        llm = FakeLLM()
        with self.assertRaisesRegex(MemoryChangeError, "超过整理输入预算"):
            await SummaryRunner(self.cfg, self.mem, llm).run([], stage="nightly", scope="2026-11-20",
                                                          maintenance=self.mem.long_events())
        self.assertEqual(llm.calls, [])

    async def test_retry_refreshes_candidate_version_after_conflict(self):
        self.mem.add_long([dict(text="爸爸的最初偏好")], self.start)
        evidence = source_record(dict(text="明确更新偏好", ts=self.start.isoformat()), "short", "new")
        def plan(data, index):
            old = data["candidates"][0]
            op = dict(op="update", id=old["id"], version=old["version"], text="爸爸的新偏好是绿茶", sources=["S1"], reason="更新偏好")
            if index == 1:
                self.mem.apply_long_changes([op], "concurrent", {"S1": evidence}, self.mem.long_events())
            return {"operations": [op]}
        llm = FakeLLM(plan)
        await SummaryRunner(self.cfg, self.mem, llm).run([evidence], stage="nightly", scope="2026-11-20")
        self.assertEqual(llm.calls[1][0]["candidates"][0]["version"], 2)
        self.assertEqual(self.mem.long_events()[0]["version"], 3)
