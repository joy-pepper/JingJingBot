"""长期档案的迁移、事务、版本冲突和历史检索；只操作临时目录。"""
import json
from pathlib import Path
import tempfile
import unittest
from datetime import datetime, timedelta

from world.long_memory import LongMemoryStore, MemoryChangeError, ReviewBudgetReached, stamp
from world.memory import Memory
from world.memory_config import DEFAULTS, load
from config import ConfigError


def source(ref="s1", when="2026-11-20T12:00:00+08:00", private=False):
    return dict(ref=ref, kind="short", text="爸爸明确说了一个偏好", people=["爸爸"], label="",
                observed_at=stamp(when), sensitivity="private" if private else "public")


def create(text="爸爸喜欢喝红茶", refs=None, **extra):
    return dict(op="create", text=text, people=["爸爸"], topic="偏好", weight=3,
                sources=refs or ["S1"], reason="明确的长期偏好", **extra)


class TestLongMemory(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="dsh-long-")
        self.brain = Path(self.tmp.name)
        self.store = LongMemoryStore(self.brain / "long.db", self.brain / "old.jsonl", DEFAULTS)

    def tearDown(self):
        self.store.close()
        self.tmp.cleanup()

    def seed(self, text="爸爸喜欢喝红茶", ref="s1", **source_args):
        result = self.store.apply([create(text)], "seed:" + ref, {"S1": source(ref, **source_args)}, [])
        return self.store.get(result["ids"][0])

    def test_update_preserves_id_history_sources_and_private(self):
        old = self.seed(private=True)
        op = dict(create("爸爸现在喜欢绿茶"), op="update", id=old["id"], version=old["version"], sensitivity="public")
        self.store.apply([op], "update", {"S1": source("s2", "2026-11-21T12:00:00+08:00")}, [old])
        current = self.store.get(old["id"])
        self.assertEqual(current["version"], 2)
        self.assertEqual(current["sensitivity"], "private")
        self.assertEqual(current["created_at"], old["created_at"])
        self.assertEqual(current["observed_at"], stamp("2026-11-21T12:00:00+08:00"))
        self.assertNotEqual(current["observed_at"], current["updated_at"])
        self.assertEqual(self.store.get(old["id"], 1)["text"], old["text"])
        self.assertEqual(len(self.store.history(old["id"])), 2)
        self.assertEqual(len(self.store.sources(old["id"])), 2)
        self.assertEqual(len(self.store.sources(old["id"], 1)), 1)

    def test_merge_archives_duplicate_and_unions_provenance(self):
        first = self.seed()
        second = self.seed("爸爸有喝茶的爱好", "s2", private=True)
        op = dict(create("爸爸喜欢喝红茶，也有长期喝茶习惯"), op="merge", id=first["id"], version=1,
                  **{"from": [{"id": second["id"], "version": 1}]})
        result = self.store.apply([op], "merge", {"S1": source("s3")}, [first, second])
        self.assertEqual(result["merged"], 1)
        self.assertEqual(len(self.store.active(100)), 1)
        self.assertEqual(self.store.get(first["id"])["sensitivity"], "private")
        archived = self.store.get(second["id"])
        self.assertEqual(archived["status"], "archived")
        self.assertEqual(archived["superseded_by"], first["id"])
        self.assertEqual(len(self.store.sources(first["id"])), 3)
        self.assertEqual(self.store.search("喝茶的爱好")[0]["status"], "archived")
        self.assertEqual(self.store.search("喝茶的爱好", archived=False), [])

    def test_whole_batch_rolls_back_when_later_operation_invalid(self):
        op = dict(op="update", id=["bad"], version=1, text="无效目标修改", sources=["S1"], reason="测试")
        with self.assertRaises(MemoryChangeError):
            self.store.apply([create(), op], "rollback", {"S1": source()}, [],
                             stage="hourly", scope="hour", source_refs=["s1"])
        self.assertEqual(self.store.stats()["active"], 0)
        self.assertIsNone(self.store.batch("rollback"))
        self.assertEqual(len(self.store.pending("hourly", "hour", [source()])), 1)

    def test_older_backfill_cannot_overwrite_or_archive_new_fact(self):
        old = self.seed(when="2026-11-22T12:00:00+08:00")
        for action in ("update", "archive"):
            op = dict(create("爸爸现在喜欢绿茶"), op=action, id=old["id"], version=1)
            with self.assertRaisesRegex(MemoryChangeError, "旧事件"):
                self.store.apply([op], action, {"S1": source()}, [old])
        self.assertEqual(self.store.get(old["id"])["version"], 1)

    def test_stale_version_from_other_connection_is_rejected(self):
        old = self.seed()
        other = LongMemoryStore(self.brain / "long.db", self.brain / "old.jsonl", DEFAULTS)
        try:
            op = dict(create("爸爸喜欢喝绿茶"), op="update", id=old["id"], version=1)
            other.apply([op], "other", {"S1": source("s2", "2026-11-23T00:00:00+08:00")}, [old])
            with self.assertRaisesRegex(MemoryChangeError, "候选版本"):
                self.store.apply([op], "stale", {"S1": source()}, [old])
            self.assertIsNone(self.store.batch("stale"))
            self.assertEqual(self.store.get(old["id"])["text"], "爸爸喜欢喝绿茶")
        finally:
            other.close()

    def test_receipt_and_source_ledger_are_idempotent(self):
        args = ([create()], "once", {"S1": source()}, [])
        first = self.store.apply(*args, stage="hourly", scope="hour", source_refs=["s1"])
        self.assertEqual(first, self.store.apply(*args))
        self.assertEqual(len(self.store.history(first["ids"][0])), 1)
        self.assertEqual(self.store.pending("hourly", "hour", [source()]), [])
        with self.assertRaises(MemoryChangeError):
            self.store.apply([create("爸爸喜欢打游戏")], "duplicate-source", {"S1": source()}, [],
                             stage="hourly", scope="hour", source_refs=["s1"])
        self.assertEqual(self.store.stats()["active"], 1)

    def test_unknown_source_and_repeated_targets_fail(self):
        with self.assertRaisesRegex(MemoryChangeError, "未知来源"):
            self.store.apply([create(refs=["unknown"])], "badref", {}, [])
        row = self.seed()
        keep = dict(op="keep", id=row["id"], version=1)
        with self.assertRaisesRegex(MemoryChangeError, "一次"):
            self.store.apply([keep, keep], "twice", {}, [row])

    def test_maintenance_reviews_post_update_version(self):
        old = self.seed()
        op = dict(create("爸爸喜欢喝绿茶"), op="update", id=old["id"], version=1)
        self.store.apply([op], "review", {"S1": source("s2", "2026-11-23T00:00:00+08:00")}, [old], review_day="2026-11-24")
        self.assertEqual(self.store.maintenance("2026-11-24", 20), [])
        self.assertEqual(len(self.store.maintenance("2026-11-25", 20)), 1)

    def test_review_forbids_create_and_rolls_back_earlier_update(self):
        old = self.seed()
        refs = {"L1": dict(old, ref="long:" + old["id"], kind="long")}
        update = dict(create("爸爸喜欢喝绿茶", refs=["L1"]), op="update", id=old["id"], version=1)
        with self.assertRaisesRegex(MemoryChangeError, "禁止 create"):
            self.store.apply([update, create(refs=["L1"])], "review-create", refs, [old],
                             stage="review", review_day="2026-11-27", review_targets=[old["id"]])
        self.assertEqual(self.store.get(old["id"])["version"], 1)
        self.assertEqual(self.store.review_remaining("2026-11-27"), 1)
        with self.assertRaisesRegex(MemoryChangeError, "禁止 create"):
            self.store.apply([create()], "review-direct", {"S1": source()}, [], stage="review")
        with self.assertRaisesRegex(MemoryChangeError, "不能仅凭旧档案新增"):
            self.store.apply([create(refs=["L1"])], "source-old-only", refs, [old], stage="nightly")

    def test_readonly_references_and_limited_context_are_enforced(self):
        old = self.seed()
        ref = self.seed("爸爸还有另一个明确偏好", "s2")
        sources = {"L1": dict(old, kind="long", ref="long:" + old["id"]),
                   "L2": dict(ref, kind="long", ref="long:" + ref["id"])}
        edit_ref = dict(create("不能顺带改写参考", refs=["L2"]), op="update", id=ref["id"], version=1)
        with self.assertRaisesRegex(MemoryChangeError, "参考档案默认只读"):
            self.store.apply([edit_ref], "readonly", sources, [old, ref], review_targets=[old["id"]])
        edit = dict(create("需要充分资料才能修改", refs=["L1"]), op="update", id=old["id"], version=1)
        with self.assertRaisesRegex(MemoryChangeError, "裁剪"):
            self.store.apply([edit], "limited", sources, [old, ref], review_targets=[old["id"]], context_limited=True)
        self.store.apply([], "keep-target", sources, [old, ref], review_targets=[old["id"]], review_day="2026-11-27")
        self.assertEqual([row["id"] for row in self.store.maintenance("2026-11-27", 10)], [ref["id"]])

    def test_merge_may_explicitly_include_reference_but_not_references_only(self):
        old = self.seed()
        ref = self.seed("爸爸长期爱喝红茶", "s2")
        third = self.seed("爸爸平时有喝茶习惯", "s3")
        sources = {"L1": dict(old, kind="long", ref="long:" + old["id"])}
        op = dict(create("爸爸长期喜欢喝红茶", refs=["L1"]), op="merge", id=ref["id"], version=1,
                  **{"from": [{"id": third["id"], "version": 1}]})
        with self.assertRaisesRegex(MemoryChangeError, "本批复核目标"):
            self.store.apply([op], "refs-only", sources, [old, ref, third], review_targets=[old["id"]])
        op["from"] = [{"id": old["id"], "version": 1}]
        self.store.apply([op], "merge-target", sources, [old, ref, third], review_targets=[old["id"]], review_day="2026-11-27")
        self.assertEqual(self.store.get(old["id"])["status"], "archived")
        self.assertEqual(self.store.get(ref["id"])["version"], 2)
        self.assertEqual(self.store.review_remaining("2026-11-27"), 1)

    def test_review_budget_survives_reopen_and_separates_days(self):
        for _ in range(DEFAULTS["maintenance_calls_per_day"]):
            self.store.reserve_review_call("2026-11-27")
        self.store.close()
        self.store = LongMemoryStore(self.brain / "long.db", self.brain / "old.jsonl", DEFAULTS)
        with self.assertRaises(ReviewBudgetReached):
            self.store.reserve_review_call("2026-11-27")
        self.assertEqual(self.store.reserve_review_call("2026-11-28"), 1)

    def test_v1_schema_migrates_without_losing_reviews_or_records(self):
        old = self.seed()
        self.store.apply([], "old-review", {}, [old], review_day="2026-11-26")
        self.store.db.executescript("""
            ALTER TABLE reviews RENAME TO saved_reviews;
            CREATE TABLE reviews(stage TEXT NOT NULL,memory_id TEXT NOT NULL,version INTEGER NOT NULL,
                                 reviewed_on TEXT NOT NULL,PRIMARY KEY(stage,memory_id));
            INSERT INTO reviews SELECT stage,memory_id,version,reviewed_on FROM saved_reviews;
            DROP TABLE saved_reviews;
            UPDATE metadata SET value='1' WHERE key='schema_version';
        """)
        self.store.close()
        self.store = LongMemoryStore(self.brain / "long.db", self.brain / "old.jsonl", DEFAULTS)
        self.assertEqual(self.store.get(old["id"])["text"], old["text"])
        row = self.store.db.execute("SELECT * FROM reviews").fetchone()
        self.assertEqual(row["version"], 1)
        self.assertTrue(row["reviewed_at"])
        self.assertEqual(self.store.db.execute("SELECT value FROM metadata WHERE key='schema_version'").fetchone()[0], "2")

    def test_import_keeps_raw_snapshot_and_duplicate_legacy_ids(self):
        legacy = self.brain / "snapshot.jsonl"
        items = [dict(id="same", text="原始长文本" * 80, date="2026-11-20", weight=5, sensitivity="private"),
                 dict(id="same", text="人工保护的身份", ts="2026-11-21T00:00:00+08:00", protected=True),
                 dict(text="错误的权重记录", date="2026-11-20", weight="bad")]
        raw = "\n".join(json.dumps(row, ensure_ascii=False) for row in items) + "\ninvalid json\n"
        legacy.write_text(raw, encoding="utf-8")
        imported = LongMemoryStore(self.brain / "import.db", legacy, DEFAULTS)
        rows = imported.active(10)
        ids = sorted(row["id"] for row in rows)
        self.assertEqual(len(set(ids)), 2)
        self.assertEqual(max(len(row["text"]) for row in rows), len(items[0]["text"]))
        protected = next(row for row in rows if row["protected"])
        op = dict(op="archive", id=protected["id"], version=1, reason="不允许归档")
        with self.assertRaisesRegex(MemoryChangeError, "人工保护"):
            imported.apply([op], "protected", {}, [protected])
        imported.close()
        imported = LongMemoryStore(self.brain / "import.db", legacy, DEFAULTS)
        try:
            self.assertEqual(sorted(row["id"] for row in imported.active(10)), ids)
            self.assertEqual(legacy.read_text(encoding="utf-8"), raw)
        finally:
            imported.close()

    def test_protected_merge_rolls_back_canonical_update(self):
        first = self.seed()
        second = self.seed("爸爸的另一条偏好", "s2")
        self.store.db.execute("UPDATE memories SET protected=1 WHERE id=?", (second["id"],))
        second = self.store.get(second["id"])
        op = dict(create("合并后的完整偏好"), op="merge", id=first["id"], version=1,
                  **{"from": [{"id": second["id"], "version": 1}]})
        with self.assertRaisesRegex(MemoryChangeError, "人工保护"):
            self.store.apply([op], "protected-merge", {"S1": source()}, [first, second])
        self.assertEqual(self.store.get(first["id"])["version"], 1)


class TestMemoryCompatibility(unittest.TestCase):
    def test_add_long_recall_archived_and_readonly_injected(self):
        with tempfile.TemporaryDirectory(prefix="dsh-memory-") as tmp:
            mem = Memory(Path(tmp))
            try:
                dt = datetime.now().astimezone()
                mem.injected_path.write_text("这是人工写入的不可改记忆", encoding="utf-8")
                entries = [dict(text="爸爸喜欢一起玩游戏", people=["爸爸"])] * 3
                self.assertEqual(mem.add_long(entries, dt), 1)
                self.assertEqual(mem.add_long(entries, dt), 0)
                old = mem.long_events()[0]
                mem.remember("今天约好一起玩游戏", dt=dt)
                self.assertEqual(len(mem.recall("一起玩游戏", now=dt)), 2)
                mem.apply_long_changes([dict(op="archive", id=old["id"], version=old["version"], reason="偏好已过时")],
                                       "archive", {}, [old])
                self.assertEqual(mem.long_events(), [])
                self.assertEqual(mem.recall("爸爸喜欢")[0]["status"], "archived")
                self.assertFalse(mem.long_path.exists())
                self.assertEqual(mem.injected_path.read_text(encoding="utf-8"), "这是人工写入的不可改记忆")
            finally:
                mem.close()

    def test_keyword_search_does_not_discard_lower_ranked_records_first(self):
        with tempfile.TemporaryDirectory(prefix="dsh-search-") as tmp:
            mem = Memory(Path(tmp))
            try:
                mem.add_long([dict(text="旧年的独特关键约定")], datetime(2020, 1, 1).astimezone())
                mem.add_long([dict(text="普通的其他记忆%04d" % n) for n in range(405)])
                self.assertEqual(mem.recall("独特关键")[0]["text"], "旧年的独特关键约定")
            finally:
                mem.close()

    def test_config_rejects_invalid_budgets(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "memory.json"
            for data in ({"unknown": 2}, {"input_budget_tokens": 3000}, {"generation_max_tokens": True}):
                path.write_text(json.dumps(data), encoding="utf-8")
                with self.assertRaises(ConfigError):
                    load(path)
            self.assertEqual(load(Path(tmp) / "missing.json")["generation_max_tokens"], 6000)
