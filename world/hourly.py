# -*- coding: utf-8 -*-
"""后台逐单元整理小时来源：生成中期摘要并维护长期档案。"""
from __future__ import annotations

from .memory_summary import SummaryRunner, materialize_mid, mid_sources, source_record, source_tag, source_units
from .long_memory import MemoryChangeError, stamp
from .llm import LLMError

import json
import logging
import httpx
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Dict, List, Optional

log = logging.getLogger("world.hourly")



class Hourly:
    def __init__(self, cfg, memory, llm, trace=None, groups=None, relations=None, ids=None):
        self.cfg = cfg
        self.memory = memory
        self.llm = llm
        self.trace = trace
        self.groups = groups
        self.relations = relations
        self.ids = ids
        self.path = Path(memory.brain) / "memory" / "hourly.json"
        self.min_entries = 8
        self.max_back = 6

    # ---------- 游标 ----------
    def _load(self) -> Dict[str, Any]:
        if not self.path.exists():
            return {"done": [], "status": {}, "tries": {}}
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {"done": [], "status": {}, "tries": {}}
        if not isinstance(data, dict):
            return {"done": [], "status": {}, "tries": {}}
        data.setdefault("done", [])
        data.setdefault("status", {})
        data.setdefault("tries", {})
        return data

    def _save(self, data: Dict[str, Any]) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        data["done"] = list(dict.fromkeys(data.get("done") or []))[-24 * 8:]
        keep = set(data["done"]) | set(sorted(data.get("tries", {}))[-12:])
        data["status"] = {key: value for key, value in data.get("status", {}).items() if key in keep}
        data["tries"] = {key: value for key, value in data.get("tries", {}).items() if key in keep}
        self.path.write_text(json.dumps(data, ensure_ascii=False, indent=2),
                             encoding="utf-8")

    @staticmethod
    def _key(dt: datetime) -> str:
        return dt.strftime("%Y-%m-%dT%H")

    def covered(self, day: datetime) -> bool:
        done = set(self._load().get("done") or [])
        prefix = day.strftime("%Y-%m-%dT")
        return all((prefix + "%02d" % hour) in done for hour in range(24))

    # ---------- 输入与统一变更 ----------
    def _source_tag(self, item):
        return source_tag(item, self.groups, self.relations, self.ids)

    def _short_entries(self, start, end):
        rows = []
        for index, item in enumerate(self.memory.day(start)):
            if item.get("kind") not in ("msg", "say"):
                continue
            try:
                when = stamp(item.get("observed_at") or item.get("ts"))
                if not stamp(start) <= when < stamp(end):
                    continue
                label, private = self._source_tag(item)
                rows.append(source_record(item, "short", "%s:%d" % (start.strftime("%Y-%m-%d"), index), private, label))
            except MemoryChangeError:
                log.warning("小时整理跳过时间无效来源：%s #%d", self._key(start), index)
        return rows

    def _mid_entries(self, start, end):
        # 小时整理只读取人工/工具笔记，不能把自己刚生成的摘要再作为新输入循环整理。
        return [row for row in mid_sources(self.memory, start)
                if row["raw"].get("kind") != "hourly" and stamp(start) <= row["observed_at"] < stamp(end)]

    async def run(self, now=None, dry=False):
        now = now or datetime.now().astimezone()
        done = set(self._load().get("done") or [])
        target = now.replace(minute=0, second=0, microsecond=0) - timedelta(hours=1)
        hour = target - timedelta(hours=self.max_back - 1)
        results = []
        while hour <= target:
            if self._key(hour) not in done:
                results.append(await self._run_hour(hour, dry=dry))
            hour += timedelta(hours=1)
        return results

    async def _run_hour(self, start, dry=False):
        end, key = start + timedelta(hours=1), self._key(start)
        short = self._short_entries(start, end)
        result = dict(hour=key, entries=len(short), mid=0, long=0, skipped=False)
        if len(short) < self.min_entries:
            if not dry:
                self._mark(key, "skipped")
            return dict(result, skipped=True)
        store = self.memory.long_store
        if not dry:
            for previous in store.scope_results("hourly", key):
                materialize_mid(self.memory, previous)
        sources = sorted(short + self._mid_entries(start, end), key=lambda row: (row["observed_at"], row["ref"]))
        pending = sources if dry else store.pending("hourly", key, sources)
        runner, previews, errors = SummaryRunner(self.cfg, self.memory, self.llm, self.trace), [], []
        units = source_units(pending, self.memory.settings, stage="hourly")
        for number, unit in enumerate(units, 1):
            log.info("小时摘要进度 %s：单元 %d/%d，来源 %d 条", key, number, len(units), len(unit))
            try:
                while unit:
                    batch, consumed = await runner.run(unit, stage="hourly", scope=key, dry=dry)
                    if consumed <= 0:
                        raise MemoryChangeError("小时整理单元没有取得进展")
                    if dry:
                        previews.append(batch["preview"])
                    unit = unit[consumed:]
            except (MemoryChangeError, LLMError, httpx.HTTPError) as exc:
                if dry:
                    raise
                # 单元失败只保留它自己的待处理来源，继续其他单元，不重放已提交成果。
                errors.append(str(exc))
                log.warning("小时整理单元未完成 %s unit=%s reason=%s", key, number, exc)
        if dry:
            return dict(result, dry=True, preview=previews)
        completed = store.scope_results("hourly", key)
        result.update(mid=sum(len(row.get("mid", [])) for row in completed),
                      long=sum(row["created"] for row in completed),
                      updated=sum(row["updated"] for row in completed),
                      archived=sum(row["archived"] + row["merged"] for row in completed))
        if errors:
            tries = self._bump_tries(key)
            if tries >= 3:
                self._mark(key, "error")
            result.update(error="；".join(errors)[:1200], failed_units=len(errors))
        else:
            self._mark(key, "ok")
        log.info("小时整理 %s：%d 条流水；中期 %d，长期新增 %d/更新 %d/归档 %d",
                 key, len(short), result["mid"], result["long"], result["updated"], result["archived"])
        return result

    def _bump_tries(self, key):
        cursor = self._load()
        tries = cursor.setdefault("tries", {})
        tries[key] = int(tries.get(key, 0)) + 1
        self._save(cursor)
        return tries[key]

    def _mark(self, key, status="ok"):
        cursor = self._load()
        done = list(cursor.get("done") or [])
        if key not in done:
            done.append(key)
        cursor["done"] = done
        cursor.setdefault("status", {})[key] = status
        cursor.setdefault("tries", {}).pop(key, None)
        self._save(cursor)
