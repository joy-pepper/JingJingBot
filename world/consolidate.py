# -*- coding: utf-8 -*-
"""记忆整理：把某一天的短期/中期记忆压成长期档案。

- consolidated.json 记录每天整理到哪一步（条数），用于启动补整理与增量整理
- 文件锁避免 CLI 和运行中的 bot 同时整理
"""
from __future__ import annotations

from .memory_summary import SummaryRunner, mid_sources, source_record, source_tag, source_units
from .long_memory import MemoryChangeError, ReviewBudgetReached

import json
import logging
import os
import time
import httpx
from contextlib import contextmanager
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Dict, List, Optional

from .config import WorldConfig
from .llm import LLM, LLMError
from .memory import Memory
from .trace import Trace, null_trace

log = logging.getLogger("world.consolidate")

MIN_ENTRIES = 4
LOOKBACK_DAYS = 7



class ConsolidateBusy(RuntimeError):
    pass


class Consolidator:
    def __init__(self, cfg: WorldConfig, memory: Memory, llm: LLM,
                 trace: Optional[Trace] = None, groups=None, relations=None, ids=None):
        self.cfg = cfg
        self.memory = memory
        self.llm = llm
        self.trace = trace or null_trace()
        self.dir = cfg.brain_dir / "memory"
        self.groups, self.relations, self.ids = groups, relations, ids

    # ---------- 整理记录 ----------
    @property
    def registry_path(self) -> Path:
        return self.dir / "consolidated.json"

    def registry(self) -> Dict[str, Any]:
        if not self.registry_path.exists():
            return {}
        try:
            return json.loads(self.registry_path.read_text(encoding="utf-8"))
        except (ValueError, OSError):
            return {}

    def _save_registry(self, data: Dict[str, Any]) -> None:
        self.dir.mkdir(parents=True, exist_ok=True)
        tmp = self.registry_path.with_suffix(".tmp")
        tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(str(tmp), str(self.registry_path))

    def mark(self, day: datetime, entries: int, produced: int = 0,
             note: str = "", tries: int = 0) -> None:
        data = self.registry()
        data[day.strftime("%Y-%m-%d")] = {
            "done_at": datetime.now().astimezone().isoformat(),
            "entries": entries,
            "produced": produced,
            "note": note,
            "tries": tries,
        }
        self._save_registry(data)

    def day_entries(self, day: datetime) -> int:
        # "night" 是整理本身留下的标记，不算内容，否则会永远判定"有新内容"
        short = [i for i in self.memory.day(day) if i.get("kind") != "night"]
        return len(short) + len(mid_sources(self.memory, day))

    def needs(self, day: datetime) -> bool:
        """这一天有没有“还没整理进去”的内容。"""
        count = self.day_entries(day)
        info = self.registry().get(day.strftime("%Y-%m-%d"))
        if not info:
            # 昨天即使没有足够的新流水，也应复核一次已有活跃档案。
            return count >= MIN_ENTRIES or self._quiet_maintenance(day)
        note = str(info.get("note") or "")
        if "待继续" in note:
            return True
        if "失败" in note:
            return int(info.get("tries", 0)) < 3 or count > int(info.get("entries", 0))
        # 来源账本使晚到笔记可增量整理，而不重复应用已经提交的批次。
        return count >= MIN_ENTRIES and count > int(info.get("entries", 0))

    def _quiet_maintenance(self, day):
        now = datetime.now().astimezone()
        today = now.strftime("%Y-%m-%d")
        yesterday = now.date() - timedelta(days=1)
        store = self.memory.long_store
        return (day.date() == yesterday and store.review_calls(today) < self.memory.settings["maintenance_calls_per_day"]
                and bool(store.maintenance(today, 1)))

    async def _review_old(self):
        """跨天轮换旧档案；来源日期不占用独立额度，避免补整理/重启重置预算。"""
        day = datetime.now().astimezone().strftime("%Y-%m-%d")
        store, settings = self.memory.long_store, self.memory.settings
        runner = SummaryRunner(self.cfg, self.memory, self.llm, self.trace)
        error, failed = "", set()
        while store.review_calls(day) < settings["maintenance_calls_per_day"]:
            candidates = store.maintenance(day, 1, exclude=failed)
            if not candidates:
                break
            before = store.review_calls(day)
            try:
                await runner.run([], stage="review", scope=day, maintenance=candidates)
            except ReviewBudgetReached:
                break
            except (MemoryChangeError, LLMError, httpx.HTTPError) as exc:
                error = str(exc)
                failed.update(row["id"] for row in candidates)
                log.warning("旧档案复核单元失败 day=%s reason=%s，目标保留，继续其他目标", day, exc)
                # 若未发出请求就失败（例如单条过大），也只尝试本次有限目标数，不能扫描全库空转。
                if len(failed) >= settings["maintenance_calls_per_day"]:
                    break
                continue
            if store.review_calls(day) == before:
                # 幂等回执或并发变化没有发出新调用时，不能空转占住后台任务。
                break
        result = dict(review_day=day, review_calls=store.review_calls(day),
                      review_remaining=store.review_remaining(day), review_error=error)
        log.info("旧档案复核结束 day=%s calls=%s/%s remaining=%s", day, result["review_calls"],
                 settings["maintenance_calls_per_day"], result["review_remaining"])
        return result

    def pending_days(self, now: Optional[datetime] = None, include_today: bool = False,
                     lookback: int = LOOKBACK_DAYS) -> List[datetime]:
        now = now or datetime.now().astimezone()
        today = now.replace(hour=0, minute=0, second=0, microsecond=0)
        days: List[datetime] = []
        for offset in range(lookback + 1):
            day = today - timedelta(days=offset)
            if offset == 0 and not include_today:
                continue
            if self.needs(day):
                days.append(day)
            elif offset == 0:
                continue
        return sorted(days)

    # ---------- 锁 ----------
    @contextmanager
    def lock(self):
        path = self.dir / ".consolidate.lock"
        self.dir.mkdir(parents=True, exist_ok=True)
        fd = os.open(str(path), os.O_CREAT | os.O_RDWR)
        try:
            # 系统在关闭句柄/进程退出时释放锁；不按运行时长强行抢走长任务的锁。
            if os.name == "nt":
                import msvcrt
                msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            os.close(fd)
            raise ConsolidateBusy("正在整理中（另一个整理任务持有锁），稍后再试") from None
        try:
            os.ftruncate(fd, 0)
            os.write(fd, json.dumps({"pid": os.getpid(), "ts": time.time()}).encode())
            yield
        finally:
            # 保留同一锁文件，避免 Unix 删除后不同进程锁住不同 inode；文件存在不代表被占用。
            os.close(fd)

    # ---------- 整理 ----------
    async def run(self, day: Optional[datetime] = None, dry: bool = False,
                  force: bool = False) -> Dict[str, Any]:
        day = (day or datetime.now().astimezone()).replace(
            hour=12, minute=0, second=0, microsecond=0)
        key = day.strftime("%Y-%m-%d")
        count = self.day_entries(day)

        if not force and not self.needs(day):
            info = self.registry().get(key) or {}
            return {"day": key, "entries": count, "added": 0, "skipped": True,
                    "note": "已经整理过" if info else "内容太少"}

        if count < MIN_ENTRIES and not (self._quiet_maintenance(day) or
                ((force or "待继续" in str((self.registry().get(key) or {}).get("note", ""))) and
                 self.memory.long_store.maintenance(key, 1))):
            if not dry:
                self.mark(day, count, 0, "内容太少，跳过")
            return {"day": key, "entries": count, "added": 0, "skipped": True}

        if dry:
            return {"day": key, "entries": count, "added": 0, "skipped": False, "dry": True}

        with self.lock():
            import uuid
            scope = key + (":forced:" + uuid.uuid4().hex if force else "")
            sources = []
            # 小时游标中的 skipped/error 不代表来源已被摘要覆盖，夜间仍扫描原始流水。
            # 分批和来源账本限制上下文并支持重试，长期候选负责语义去重。
            for index, item in enumerate(self.memory.day(day)):
                if item.get("kind") not in ("msg", "say", "think", "remember"):
                    continue
                try:
                    label, private = source_tag(item, self.groups, self.relations, self.ids)
                    sources.append(source_record(item, "short", "%s:%d" % (key, index), private, label))
                except MemoryChangeError:
                    log.warning("夜间整理跳过时间无效来源：%s #%d", key, index)
            sources.extend(mid_sources(self.memory, day))
            sources.sort(key=lambda row: (row["observed_at"], row["ref"]))
            store = self.memory.long_store
            # 小时已完成长期判断的来源不再入档，失败/轻量摘要/晚到来源仍补读；显式 force 可全量重跑。
            uncovered = sources if force else store.uncovered_by_hourly(key, sources)
            log.info("夜间来源覆盖 %s：来源 %d，小时已完成 %d", key, len(sources), len(sources) - len(uncovered))
            pending = store.pending("nightly", scope, uncovered)
            runner = SummaryRunner(self.cfg, self.memory, self.llm, self.trace)
            info = self.registry().get(key) or {}
            tries = int(info.get("tries", 0)) + 1
            errors = []
            for number, unit in enumerate(source_units(pending, self.memory.settings), 1):
                try:
                    while unit:
                        _, consumed = await runner.run(unit, stage="nightly", scope=scope)
                        if consumed <= 0:
                            raise MemoryChangeError("夜间整理单元没有取得进展")
                        unit = unit[consumed:]
                except (MemoryChangeError, LLMError, httpx.HTTPError) as exc:
                    errors.append(str(exc))
                    log.warning("夜间整理单元失败 day=%s unit=%s reason=%s，继续其他单元", key, number, exc)
            review = await self._review_old()
            batches = store.scope_results("nightly", scope)
            added = sum(item["created"] for item in batches)
            updated = sum(item["updated"] for item in batches)
            archived = sum(item["archived"] + item["merged"] for item in batches)
            # 当天来源完成就成功；旧库尚有剩余是正常状态，不能因此反复补跑。
            self.mark(day, count, added, "部分单元整理失败：" + "；".join(errors)[:1200] if errors else "", tries=tries if errors else 0)
            self.memory.log("night", "整理 %s：新增 %d / 更新 %d / 归档 %d" % (key, added, updated, archived))
            result = {"day": key, "entries": count, "added": added, "updated": updated,
                      "archived": archived, "skipped": False, "incomplete": bool(errors), "failed_units": len(errors), **review}
            if errors:
                result["error"] = "；".join(errors)[:1200]
            return result

    async def catch_up(self, now: Optional[datetime] = None, include_today: bool = False,
                       dry: bool = False, force: bool = False) -> List[Dict[str, Any]]:
        results = []
        days = self.pending_days(now=now, include_today=include_today)
        if force:
            from datetime import timedelta
            base = (now or datetime.now().astimezone())
            days = [base.replace(hour=12, minute=0, second=0, microsecond=0) - timedelta(days=i)
                    for i in range(LOOKBACK_DAYS + 1)]
            if not include_today:
                days = days[1:]
        for day in days:
            try:
                results.append(await self.run(day, dry=dry, force=force))
            except ConsolidateBusy as exc:
                results.append({"day": day.strftime("%Y-%m-%d"), "error": str(exc)})
                break
        return results
