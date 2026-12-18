"""跨来源历史检索与展开；只操作临时资料，不请求模型或语音服务。"""
from copy import deepcopy
from datetime import datetime, timedelta
import json
from pathlib import Path
import tempfile
import unittest

from world.config import WorldConfig
from world.engine import World
from world.tools import Toolbox
from world.persona import seed
from config import ConfigError


class HistoryTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        self.world = World(WorldConfig(root / "brain", root / "room", root / "image", root / "audio", "", "", ""), mod_root=root / "mod")
        self.addAsyncCleanup(self.world.close)
        self.world.relations.touch("dad", "爸爸")
        self.box = Toolbox(self.world.state, self.world.room, self.world.memory, self.world.relations)
        self.box.groups = self.world.groups
        self.at = datetime(2026, 11, 28, 21).astimezone()

    async def search(self, **args):
        result = await self.box.execute("search_history", args)
        self.assertFalse(result.startswith("查找失败"), result)
        return json.loads(result)

    async def test_chat_keyword_person_local_time_and_read_only(self):
        mem = self.world.memory
        mem.log("msg", "一起玩小丑牌", {"conversation":"dad","who":"爸爸"}, dt=self.at)
        mem.log("say", "小丑牌已经开始", {"conversation":"dad","via":"send_message"}, dt=self.at + timedelta(minutes=1))
        original = deepcopy(self.world.relations.items)
        rows = (await self.search(query="小丑牌", who="爸爸", source="chat",
                    start="2026-11-28 21:00:00", end="2026-11-28 21:01:00"))["items"]
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["time"], "2026-11-28 21:00:00")
        self.assertTrue(rows[0]["private"])
        self.assertEqual(self.world.relations.items, original)
        utc = mem.search_history({"source":"chat","start":self.at.isoformat(),"end":(self.at+timedelta(minutes=1)).isoformat()})
        self.assertEqual([r["id"] for r in utc["items"]], [r["id"] for r in rows])

    async def test_keyset_pagination_with_equal_timestamps_and_no_duplicates(self):
        for i in range(7):
            self.world.memory.log("msg", "记录%d" % i, {"conversation":"dad"}, dt=self.at)
        seen, cursor = [], None
        while True:
            page = await self.search(source="chat", limit=2, **({"cursor":cursor} if cursor else {}))
            seen.extend(r["id"] for r in page["items"])
            if not page["has_more"]:
                break
            cursor = page["cursor"]
        self.assertEqual(len(seen), 7)
        self.assertEqual(len(set(seen)), 7)
        error = await self.box.execute("search_history", {"source":"chat","query":"别的条件","cursor":cursor})
        self.assertIn("游标无效", error)

    async def test_expand_returns_same_conversation_in_order(self):
        for i in range(5):
            self.world.memory.log("msg", "消息%d" % i, {"conversation":"dad"}, dt=self.at+timedelta(minutes=i))
        self.world.memory.log("msg", "另一会话不能混入上下文", {"conversation":"other"}, dt=self.at)
        hit = (await self.search(query="消息2", source="chat"))["items"][0]
        context = await self.search(entry_id=hit["id"], before=1, after=1)
        self.assertEqual([r["text"] for r in context["items"]], ["消息1","消息2","消息3"])
        missing = await self.search(entry_id="../../not-a-file")
        self.assertEqual(missing["items"], [])

    async def test_speech_dedup_and_asr_context_keep_actual_played_text(self):
        mem = self.world.memory
        receipt = dict(speech_id="speech-one",status="interrupted",played_text="已经播出的回答",
                       unplayed_text="没有播出的内容",current_word="",playback_seconds=1,
                       created_at=self.at.isoformat(),settled_at=(self.at+timedelta(seconds=5)).isoformat())
        mem.record_speech(receipt, "dialogue-one", "dialogue", "鲸鲸")
        path = mem.brain / "voice" / "call-one.jsonl"
        path.parent.mkdir()
        rows = [dict(kind="started",user_id="dad",at=self.at.isoformat()),
                dict(kind="recognized",sequence=1,text="爸爸的语音转写",started_at=self.at.isoformat(),at=self.at.isoformat()),
                dict(receipt,kind="speech_result",at=receipt["settled_at"]),
                dict(receipt,kind="speech_result",at=receipt["settled_at"])]
        path.write_text("\n".join(json.dumps(r,ensure_ascii=False) for r in rows),encoding="utf-8")
        result = await self.search(source="voice",who="爸爸")
        self.assertEqual(len(result["items"]), 2)
        self.assertEqual(sum(r["id"]=="speech:speech-one" for r in result["items"]), 1)
        self.assertNotIn("没有播出的内容", json.dumps(result,ensure_ascii=False))
        asr = next(r for r in result["items"] if r["id"].startswith("asr:"))
        self.assertIn("可能有误", asr["kind"])
        context = await self.search(entry_id=asr["id"])
        self.assertEqual(len(context["items"]), 2)
        role = await self.search(source="voice",who="鲸鲸")
        self.assertEqual(len(role["items"]), 1)

    async def test_group_raw_messages_and_chat_copy_are_not_duplicated(self):
        self.world.groups.ensure("friends","朋友群")
        raw = self.world.groups.log("friends","dad","爸爸","群里的关键消息")
        self.world.memory.log("msg",raw["text"],{"conversation":"group:friends","who":"爸爸"},dt=datetime.fromisoformat(raw["ts"]))
        rows = (await self.search(source="chat",who="朋友群"))["items"]
        self.assertEqual(len(rows),1)
        self.assertTrue(rows[0]["private"])
        self.assertEqual(self.world.groups.get("friends")["last_read_at"], "")

    async def test_events_and_memory_include_archived_facts_but_not_audit_reasoning(self):
        mem = self.world.memory
        mem.remember("小丑牌输了的结果", dt=self.at, kind="game_result")
        mem.log("tool","item_use 返回失败的工具事件",dt=self.at)
        mem.add_long([dict(text="很早以前的小丑牌经历",people=["爸爸"])],self.at)
        old = mem.long_events()[0]
        mem.apply_long_changes([dict(op="archive",id=old["id"],version=old["version"],sources=["L1"],reason="测试归档")],
                               "archive-test",{"L1":dict(old,kind="long",ref="long:"+old["id"])},[old])
        (mem.brain / "audit" / "test.jsonl").write_text('{"reasoning":"不应进入检索的审计推理"}',encoding="utf-8")
        result = await self.search()
        self.assertTrue(any(r.get("status")=="archived" for r in result["items"]))
        self.assertTrue(any(r["source"]=="events" for r in result["items"]))
        self.assertNotIn("不应进入检索的审计推理",json.dumps(result,ensure_ascii=False))

    async def test_invalid_input_and_corrupt_rows_are_handled(self):
        for args in ({"source":"audit"},{"start":"bad-time"},{"start":"2026-11-29","end":"2026-11-28"},
                     {"cursor":"not-base64"},{"entry_id":"id","query":"不能混用"}):
            self.assertIn("查找失败",await self.box.execute("search_history",args))
        (self.world.memory.short_dir / "corrupt.jsonl").write_text('bad-json\n{"kind":"think","ts":"bad-time","text":"坏时间"}\n',encoding="utf-8")
        result = await self.search()
        self.assertGreaterEqual(result["skipped_invalid_records"],2)

    async def test_output_is_bounded_and_expand_exposes_available_full_text(self):
        for i in range(60):
            self.world.memory.log("msg","很长的消息"*50+str(i),{"conversation":"dad"},dt=self.at+timedelta(seconds=i))
        result = await self.search(source="chat",limit=500)
        self.assertLessEqual(len(result["items"]),50)
        self.assertTrue(result["has_more"])
        self.assertTrue(result["items"][0]["truncated"])
        expanded = await self.search(entry_id=result["items"][0]["id"],before=0,after=0)
        self.assertFalse(expanded["items"][0]["truncated"])

    async def test_file_reader_cannot_escape_brain_and_long_chat_can_expand(self):
        from world.history import HistorySearch
        outside = self.world.memory.brain.parent / "outside.jsonl"
        outside.write_text('{"text":"不属于当前brain"}',encoding="utf-8")
        reader = HistorySearch(self.world.memory)
        self.assertEqual(list(reader.lines(outside)), [])
        text = "长内容" * 900 + "结尾关键词"
        self.world.memory.log("msg",text,{"conversation":"dad"},dt=self.at)
        hit = (await self.search(query="结尾关键词",source="chat"))["items"][0]
        self.assertIn("结尾关键词",hit["text"])
        expanded = await self.search(entry_id=hit["id"],before=0,after=0)
        self.assertEqual(expanded["items"][0]["text"],text)


class EmptyProfileTests(unittest.IsolatedAsyncioTestCase):
    async def test_empty_brain_and_room_initialize_without_inheriting_existing_history(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg = WorldConfig(root/"new-brain",root/"new-room",root/"image",root/"audio","","","")
            cfg.brain_dir.mkdir();cfg.room_dir.mkdir()
            world = World(cfg,mod_root=root/"mod")
            try:
                self.assertTrue(cfg.persona_file.exists())
                self.assertTrue((cfg.room_dir/".room").exists())
                self.assertEqual(world.memory.chat_log("dad"),[])
                self.assertEqual(world.relations.items,[])
                self.assertFalse((cfg.brain_dir/"memory"/"long").exists())
            finally:
                await world.close()
            seed(cfg)
            self.assertTrue((cfg.room_dir/"爸爸的箱子"/"爸爸留的话").exists())
            self.assertTrue((cfg.brain_dir/"memory"/"injected.md").exists())

    async def test_partial_flat_persona_is_not_silently_replaced(self):
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp)
            cfg=WorldConfig(root/"brain",root/"room",root/"image",root/"audio","","","")
            cfg.persona_dir.mkdir(parents=True)
            (cfg.persona_dir / "behavior.md").write_text("自定义行为偏好",encoding="utf-8")
            with self.assertRaises(ConfigError):
                World(cfg,mod_root=root/"mod")

    async def test_empty_persona_directory_initializes_three_flat_files(self):
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp)
            cfg=WorldConfig(root/"brain",root/"room",root/"image",root/"audio","","","")
            cfg.persona_dir.mkdir(parents=True)
            world=World(cfg,mod_root=root/"mod")
            try:
                self.assertEqual({p.name for p in cfg.persona_dir.iterdir()},
                                 {"persona.json","interaction.md","behavior.md"})
                self.assertFalse((cfg.brain_dir / "persona.json").exists())
            finally:
                await world.close()

    async def test_nested_old_persona_is_not_implicitly_selected(self):
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp)
            cfg=WorldConfig(root/"brain",root/"room",root/"image",root/"audio","","","")
            (cfg.persona_dir/"old-card").mkdir(parents=True)
            with self.assertRaises(ConfigError):
                World(cfg,mod_root=root/"mod")
            self.assertFalse(cfg.persona_file.exists())
