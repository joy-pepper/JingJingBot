# -*- coding: utf-8 -*-
"""三层记忆 + 人工注入的重要记忆。

  short  短期：工具调用、收到的消息（流水，几小时）
  mid    中期：模型主动记的事，带 1-100 权重，2 小时线性衰减到 0
  long   长期：每晚归并出来的档案
  injected 重要记忆：只能由人写，永远在上下文里（模型只能读）
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import sqlite3
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Dict, List, Optional

DECAY_PER_MINUTE = 100.0 / 120.0   # 两小时从 100 掉到 0
HOT_LIMIT = 50
NOTEBOOK_LIMIT = 1200


def _read_jsonl(path: Path) -> List[Dict[str, Any]]:
    if not path.exists():
        return []
    out: List[Dict[str, Any]] = []
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            out.append(json.loads(line))
        except ValueError:
            continue
    return out


def _append_jsonl(path: Path, item: Dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(item, ensure_ascii=False) + "\n")


def _atomic_write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(text, encoding="utf-8")
    os.replace(str(tmp), str(path))


def conversation_key(user_id: str, conversation: str = "", scene: str = "c2c") -> str:
    """同一个人在网页和 QQ 里说话，应该落到同一条会话上。"""
    if scene == "c2c" and user_id and not user_id.startswith("web:"):
        return user_id
    return conversation or (("web:" + user_id) if user_id.startswith("web:") else user_id)


class Memory:
    def __init__(self, brain: Path, settings=None):
        self.brain = brain
        self.short_dir = brain / "memory" / "short"
        self.mid_dir = brain / "memory" / "mid"
        self.long_dir = brain / "memory" / "long"
        for directory in (self.short_dir, self.mid_dir):
            directory.mkdir(parents=True, exist_ok=True)
        self.notebook_path = brain / "notebook.md"
        self.notebook_archive = brain / "notebook"
        self.chat_db = brain / "memory" / "chat.db"
        self._chat = sqlite3.connect(str(self.chat_db), check_same_thread=False)
        self._chat.row_factory = sqlite3.Row
        self._chat_schema = set()
        try:
            self._chat.execute("PRAGMA journal_mode=WAL")
            self._chat.execute("PRAGMA synchronous=NORMAL")
        except sqlite3.DatabaseError:
            pass
        self._init_chat_db()
        from .memory_config import load
        from .long_memory import LongMemoryStore
        try:
            self.settings = dict(settings) if settings is not None else load()
            self.long_store = LongMemoryStore(self.brain / "memory" / "long.db", self.long_path, self.settings)
            self.vectors = None
        except BaseException:
            self._chat.close()
            raise

    # ---------- 聊天数据库 ----------
    def _init_chat_db(self) -> None:
        self._chat.execute(
            "CREATE TABLE IF NOT EXISTS speech_log ("
            "seq INTEGER PRIMARY KEY AUTOINCREMENT, speech_id TEXT NOT NULL UNIQUE, record TEXT NOT NULL)")
        self._chat.execute(
            "CREATE TABLE IF NOT EXISTS conversations ("
            "conversation TEXT PRIMARY KEY, scene TEXT, table_name TEXT NOT NULL, updated_at REAL)")
        # 只为明确标注的受众建立索引；旧回复不推测对象，也不重放历史流水。
        self._chat.execute("CREATE TABLE IF NOT EXISTS chat_audience ("
                           "conversation TEXT NOT NULL, row_id INTEGER NOT NULL, user_id TEXT NOT NULL, "
                           "at REAL NOT NULL, PRIMARY KEY(conversation,row_id,user_id))")
        self._chat.execute("CREATE INDEX IF NOT EXISTS chat_audience_lookup "
                           "ON chat_audience(conversation,user_id,at DESC,row_id DESC)")
        for row in self._chat.execute("SELECT table_name FROM conversations").fetchall():
            self._ensure_chat_table(row[0])
        if not self._chat.execute("SELECT 1 FROM speech_log LIMIT 1").fetchone():
            # 升级时补最近几天已播出的旧流水；不重复写流水，也不把工具参数当作实际发言。
            for path in sorted(self.short_dir.glob("*.jsonl"))[-3:]:
                for row in _read_jsonl(path):
                    meta = row.get("meta") or {}
                    if row.get("kind") != "say" or meta.get("via") != "speak_out":
                        continue
                    at = row.get("ts") or ""
                    item = dict(speech_id=meta.get("speech_id") or "legacy_" + hashlib.sha256(
                        json.dumps(row, ensure_ascii=False, sort_keys=True).encode()).hexdigest(),
                        session_id="", scene=meta.get("scene") or "room", speaker=meta.get("who") or "角色",
                        status=meta.get("status") or "completed",
                        played_text=row.get("text") or "", current_word="", playback_seconds=0,
                        created_at=at, settled_at=at, precision="旧实际发言流水，正文可能已截断")
                    self._chat.execute("INSERT OR IGNORE INTO speech_log(speech_id,record) VALUES(?,?)",
                                       (item["speech_id"], json.dumps(item, ensure_ascii=False)))
        self._chat.commit()

        if self._chat.execute("SELECT COUNT(*) FROM conversations").fetchone()[0]:
            return
        # 首次启动：把已有的 msg/say 流水导入数据库，避免旧聊天丢失。
        for path in sorted(self.short_dir.glob("*.jsonl")):
            for item in _read_jsonl(path):
                if item.get("kind") not in ("msg", "say"):
                    continue
                try:
                    ts = datetime.fromisoformat(item.get("ts", ""))
                except ValueError:
                    continue
                self._chat_add(item.get("kind"), item.get("text") or "", item.get("meta") or {}, ts, commit=False)
        self._chat.commit()

    def record_speech(self, result, session_id="", scene="room", speaker="角色"):
        """统一保存真实播放回执；生成但未播放的正文不能冒充角色已经说过的话。"""
        if not (result.get("played_text") or result.get("current_word") or result.get("playback_seconds", 0) > 0):
            return False
        if self._chat.execute("SELECT 1 FROM speech_log WHERE speech_id=?", (result["speech_id"],)).fetchone():
            return False
        item = {key: result.get(key, "") for key in
                ("speech_id", "status", "played_text", "current_word", "playback_seconds", "created_at", "settled_at", "precision")}
        item.update(session_id=session_id, scene=scene, speaker=speaker)
        cursor = self._chat.execute("INSERT OR IGNORE INTO speech_log(speech_id,record) VALUES(?,?)",
                                    (item["speech_id"], json.dumps(item, ensure_ascii=False)))
        self._chat.commit()
        if cursor.rowcount and item["played_text"]:
            self.log("say", item["played_text"], {"who": speaker, "scene": scene, "via": "speak_out", "speech_id": item["speech_id"],
                                                  "status": item["status"]},
                     dt=datetime.fromisoformat(item["settled_at"]).astimezone())
        return bool(cursor.rowcount)

    def speech_since(self, seq=0, limit=80):
        # 只向上下文补最近窗口，完整已播放内容保留在数据库，不受流水正文截断影响。
        rows = self._chat.execute("SELECT seq,record FROM speech_log WHERE seq>? ORDER BY seq DESC LIMIT ?",
                                  (seq, limit)).fetchall()
        return [dict(json.loads(row["record"]), seq=row["seq"]) for row in reversed(rows)]
    def _chat_table(self, conversation: str, scene: str = "") -> str:
        if scene == "group" or conversation.startswith("group:"):
            prefix = "g"
        elif conversation == "live" or conversation.startswith("live:"):
            prefix = "l"
        else:
            prefix = "u"
        digest = hashlib.sha1(conversation.encode("utf-8")).hexdigest()[:16]
        return "%s_%s" % (prefix, digest)

    def _chat_add(self, kind: str, text: str, meta: Dict[str, Any],
                  dt: datetime, commit: bool = True) -> None:
        conversation = str(meta.get("conversation") or "").strip()
        if not conversation:
            return
        scene = str(meta.get("scene") or ("group" if conversation.startswith("group:") else "c2c"))
        table = self._chat_table(conversation, scene)
        self._ensure_chat_table(table)
        self._chat.execute(
            "INSERT OR REPLACE INTO conversations(conversation, scene, table_name, updated_at) "
            "VALUES(?,?,?,?)", (conversation, scene, table, dt.timestamp()))
        role = "assistant" if kind == "say" else "user"
        speaker = (meta.get("who") or meta.get("target_name")
                   or ("鲸鲸" if role == "assistant" else "对方"))
        cursor = self._chat.execute(
            "INSERT INTO \"%s\"(ts, kind, role, speaker, text, metadata) VALUES(?,?,?,?,?,?)" % table,
            (dt.isoformat(), kind, role, str(speaker)[:80], str(text or "")[:4000],
             json.dumps(meta, ensure_ascii=False)))
        if kind == "say" and conversation.startswith("group:"):
            for uid in dict.fromkeys(meta.get("audience") or []):
                if uid != "all":
                    self._chat.execute("INSERT INTO chat_audience VALUES(?,?,?,?)",
                                       (conversation, cursor.lastrowid, uid, dt.timestamp()))
        if commit:
            self._chat.commit()

    def _ensure_chat_table(self, table):
        if table in self._chat_schema:
            return
        if not re.fullmatch(r"[gul]_[0-9a-f]{16}", table):
            raise ValueError("无效聊天表名")
        self._chat.execute('CREATE TABLE IF NOT EXISTS "%s" ('
                           'id INTEGER PRIMARY KEY AUTOINCREMENT, ts TEXT NOT NULL, kind TEXT NOT NULL, '
                           'role TEXT NOT NULL, speaker TEXT, text TEXT NOT NULL, '
                           'metadata TEXT NOT NULL DEFAULT \'{}\')' % table)
        columns = {row[1] for row in self._chat.execute('PRAGMA table_info("%s")' % table)}
        if "metadata" not in columns:
            self._chat.execute('ALTER TABLE "%s" ADD COLUMN metadata TEXT NOT NULL DEFAULT \'{}\'' % table)
        self._chat_schema.add(table)

    @staticmethod
    def _chat_row(row, conversation):
        meta = json.loads(row["metadata"] or "{}")
        meta.update(conversation=conversation, who=row["speaker"])
        return dict(ts=row["ts"], kind=row["kind"], text=row["text"], meta=meta, chat_id=row["id"])

    def directed_replies(self, conversation, users, before, limit=4, exclude_ids=()):
        """按群和受众查已发回复；每个受众都走索引，总量有限，不把全群消息算个人回复。"""
        if not conversation.startswith("group:") or not users or limit <= 0:
            return []
        table = self._chat_table_of(conversation)
        if not table:
            return []
        from .chat import epoch
        excluded = set(exclude_ids)
        found = {}
        for uid in users[:3]:
            rows = self._chat.execute(
                'SELECT c.* FROM chat_audience a JOIN "%s" c ON c.id=a.row_id '
                'WHERE a.conversation=? AND a.user_id=? AND a.at<? AND c.kind=\'say\' '
                'ORDER BY a.at DESC,a.row_id DESC LIMIT ?' % table,
                (conversation, uid, epoch(before), limit + len(excluded))).fetchall()
            for row in rows:
                if row["id"] not in excluded:
                    found[row["id"]] = self._chat_row(row, conversation)
        return sorted(found.values(), key=lambda r: (epoch(r["ts"]), r["chat_id"]))[-limit:]

    def _chat_table_of(self, conversation: str) -> str:
        row = self._chat.execute(
            "SELECT table_name FROM conversations WHERE conversation=?", (conversation,)).fetchone()
        return str(row["table_name"]) if row else ""

    # ---------- 短期流水 ----------
    def _short_path(self, dt: datetime) -> Path:
        return self.short_dir / (dt.strftime("%Y-%m-%d") + ".jsonl")

    def log(self, kind: str, text: str, meta: Optional[Dict[str, Any]] = None,
            dt: Optional[datetime] = None) -> None:
        dt = dt or datetime.now().astimezone()
        _append_jsonl(self._short_path(dt), {
            "ts": dt.isoformat(),
            "kind": kind,          # msg | tool | say | think
            "text": (text or "")[:400],
            "meta": meta or {},
        })
        if kind in ("msg", "say"):
            try:
                self._chat_add(kind, text or "", meta or {}, dt)
            except sqlite3.DatabaseError:
                pass

    def recent(self, hours: int = 3, limit: int = 40,
               dt: Optional[datetime] = None) -> List[Dict[str, Any]]:
        dt = dt or datetime.now().astimezone()
        cutoff = dt - timedelta(hours=hours)
        items: List[Dict[str, Any]] = []
        for offset in (0, 1):
            for item in _read_jsonl(self._short_path(dt - timedelta(days=offset))):
                try:
                    ts = datetime.fromisoformat(item.get("ts", ""))
                except ValueError:
                    continue
                if ts >= cutoff:
                    items.append(item)
        items.sort(key=lambda x: x.get("ts", ""))
        return items[-limit:]

    def day(self, dt: datetime) -> List[Dict[str, Any]]:
        return _read_jsonl(self._short_path(dt))

    # ---------- 中期 ----------
    def _mid_path(self, dt: datetime) -> Path:
        return self.mid_dir / (dt.strftime("%Y-%m-%d") + ".jsonl")

    def remember(self, text: str, weight: int = 50, people: Optional[List[str]] = None,
                 sensitivity: str = "public", kind: str = "note",
                 dt: Optional[datetime] = None,
                 extra: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        dt = dt or datetime.now().astimezone()
        item = {
            "id": "mid_%s_%03d" % (dt.strftime("%H%M%S"), len(_read_jsonl(self._mid_path(dt))) % 1000),
            "ts": dt.isoformat(),
            "text": (text or "")[:300],
            "weight": max(1, min(100, int(weight or 50))),
            "people": people or [],
            "sensitivity": sensitivity if sensitivity in ("public", "private") else "public",
            "kind": kind,
        }
        if extra:
            item.update(extra)
        if extra and extra.get("id"):
            # SQLite 回执提交后若进程中断，重放中期笔记时沿用稳定 ID，不重复追加。
            existing = next((row for row in _read_jsonl(self._mid_path(dt)) if row.get("id") == item["id"]), None)
            if existing is not None:
                return existing
        _append_jsonl(self._mid_path(dt), item)
        return item

    @staticmethod
    def score(item: Dict[str, Any], now: Optional[datetime] = None) -> float:
        now = now or datetime.now().astimezone()
        try:
            ts = datetime.fromisoformat(item.get("ts", ""))
        except ValueError:
            return -999.0
        minutes = max(0.0, (now - ts).total_seconds() / 60.0)
        return float(item.get("weight", 50)) - minutes * DECAY_PER_MINUTE

    def mid_hot(self, limit: int = HOT_LIMIT, now: Optional[datetime] = None,
                days: int = 2) -> List[Dict[str, Any]]:
        now = now or datetime.now().astimezone()
        pool: List[Dict[str, Any]] = []
        for offset in range(days):
            pool.extend(_read_jsonl(self._mid_path(now - timedelta(days=offset))))
        scored = [(self.score(item, now), item) for item in pool]
        scored = [(s, i) for s, i in scored if s >= 0]
        scored.sort(key=lambda pair: pair[0], reverse=True)
        return [i for _, i in scored[:limit]]

    def mid_day(self, dt: datetime) -> List[Dict[str, Any]]:
        return _read_jsonl(self._mid_path(dt))

    def hourly_covered(self, dt: datetime) -> bool:
        path = self.brain / "memory" / "hourly.json"
        if not path.exists():
            return False
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return False
        done = set((data or {}).get("done") or [])
        prefix = dt.strftime("%Y-%m-%dT")
        return all((prefix + "%02d" % hour) in done for hour in range(24))

    # ---------- 长期 ----------
    @property
    def long_path(self) -> Path:
        return self.long_dir / "archive.jsonl"

    def long_events(self, limit: int = 20) -> List[Dict[str, Any]]:
        return self.long_store.active(limit)

    def add_long(self, entries: List[Dict[str, Any]], dt: Optional[datetime] = None) -> int:
        # 兼容模组/CLI 旧 API；整理任务使用带候选版本的 apply_long_changes。
        from .long_memory import digest, stamp
        import uuid
        operations, sources, seen = [], {}, set()
        observed = stamp(dt)
        for entry in entries:
            text = str(entry.get("text") or "").strip()[:self.settings["max_text_chars"]]
            if len(text) < 4:
                continue
            identity = (text, tuple(sorted(set(entry.get("people") or []))))
            # 兼容入口先去重；同批重复项仍保留更严格的隐私级别。
            if identity in seen:
                if entry.get("sensitivity") == "private":
                    for previous in operations:
                        if (previous["text"], tuple(sorted(previous["people"]))) == identity:
                            previous["sensitivity"] = "private"
                continue
            seen.add(identity)
            source = dict(text=text, people=entry.get("people") or [], kind="manual",
                          sensitivity=entry.get("sensitivity", "public"), observed_at=observed, raw=dict(entry))
            ref = "manual:" + digest(source)
            sources[ref] = dict(source, ref=ref)
            operations.append(dict(op="create", text=text, people=source["people"],
                                   weight=max(1, min(5, int(entry.get("weight") or 3))),
                                   sensitivity=source["sensitivity"], sources=[ref], reason="兼容长期记忆写入"))
        added = 0
        size = self.settings["max_operations"]
        for start in range(0, len(operations), size):
            result = self.apply_long_changes(operations[start:start + size], "manual:" + uuid.uuid4().hex, sources, [])
            added += result["created"]
        return added

    def apply_long_changes(self, operations, batch_id, sources, candidates, **kwargs):
        return self.long_store.apply(operations, batch_id, sources, candidates, **kwargs)

    def long_candidates(self, sources, limit=None):
        limit = limit if limit is not None else self.settings["candidate_limit"]
        return self.long_store.related([row.get("text", "") for row in sources],
                                       [person for row in sources for person in row.get("people", [])], limit)

    def start_search(self, settings=None, embedder=None):
        """由运行入口启动 World 共享后台服务；不创建 Session，也不在构造时加载模型。"""
        if self.vectors is None:
            from .vector_config import load
            from .memory_vectors import VectorMemory
            self.vectors = VectorMemory(self, settings if settings is not None else load(), embedder)
        self.vectors.start()

    async def close_search(self):
        if self.vectors is not None:
            await self.vectors.close()

    async def long_candidates_async(self, sources, limit=None):
        limit = self.settings["candidate_limit"] if limit is None else limit
        if self.vectors is None or not self.vectors.running:
            return self.long_candidates(sources, limit)
        query = "\n".join(row.get("text", "") for row in sources)
        semantic = await self.vectors.search(query, limit)
        if not semantic:
            return self.long_candidates(sources, limit)
        # 原关键词通道无匹配时会填充高权重档案；融合时不将这些补位当作精确匹配。
        lexical = self.long_store.related([row.get("text", "") for row in sources],
                    [person for row in sources for person in row.get("people", [])], limit, matched_only=True)
        from .memory_vectors import merge_hits
        return merge_hits(lexical, semantic, limit, self.vectors.settings)

    async def review_references_async(self, targets, limit):
        if self.vectors is None or not self.vectors.running:
            return self.long_store.review_references(targets, limit)
        semantic = await self.vectors.search("\n".join(row.get("text", "") for row in targets), limit,
                                           exclude=[row["id"] for row in targets])
        lexical = self.long_store.review_references(targets, limit)
        if not semantic:
            return lexical
        from .memory_vectors import merge_hits
        mixed = merge_hits(lexical, semantic, limit, self.vectors.settings)
        # 保留较新的匹配证据位置，避免旧的近似说法占满参考；复核目标轮换不变。
        recent = sorted(lexical, key=lambda row: row["observed_at"], reverse=True)[:min(2, limit)]
        result, seen = [], set()
        for row in recent + mixed + lexical:
            if row["id"] not in seen:
                result.append(row)
                seen.add(row["id"])
        return result[:limit]

    # ---------- 检索 ----------
    def recall(self, keyword: str, limit: int = 8,
               now: Optional[datetime] = None) -> List[Dict[str, Any]]:
        now = now or datetime.now().astimezone()
        key = (keyword or "").strip()
        if not key:
            return []
        hits = self.long_store.search(key, limit=limit, archived=True)
        mids = [dict(item, status="mid") for item in self.mid_hot(limit=400, now=now) if key in item.get("text", "")]
        active = [item for item in hits if item["status"] == "active"]
        archived = [item for item in hits if item["status"] == "archived"]
        return (active + mids + archived)[:limit]

    async def recall_async(self, keyword, limit=8, now=None, **filters):
        from .long_memory import stamp
        keyword = (keyword or "").strip()
        if not keyword or limit <= 0:
            return []
        semantic = []
        if self.vectors is not None and self.vectors.running:
            semantic_filters = dict(filters, archived=filters.get("archived", True))
            for key in ("start", "end"):
                if semantic_filters.get(key):
                    semantic_filters[key] = stamp(semantic_filters[key])
            semantic = await self.vectors.search(keyword, max(24, limit*3), **semantic_filters)
        # 关键词正文在异步等待后重新读取，不能让超时前的旧版本混回结果。
        def allowed(row):
            if filters.get("public_only") and row.get("sensitivity") == "private":
                return False
            if filters.get("people") and not set(row.get("people") or []).intersection(filters["people"]):
                return False
            when = row.get("observed_at") or row.get("ts")
            if filters.get("start") and (not when or stamp(when) < stamp(filters["start"])):
                return False
            if filters.get("end") and (not when or stamp(when) >= stamp(filters["end"])):
                return False
            return filters.get("archived", True) or row.get("status") != "archived"
        longs = self.long_store.search(keyword, limit=max(24, limit*3),
                                      **{key: value for key, value in filters.items() if key in ("archived", "public_only", "people", "start", "end")})
        mids = [dict(row, status="mid") for row in self.mid_hot(limit=400, now=now)
                if keyword in row.get("text", "") and allowed(row)]
        lexical = [r for r in longs if r["status"] == "active"] + mids + [r for r in longs if r["status"] == "archived"]
        if not semantic:
            return lexical[:limit]
        from .memory_vectors import merge_hits
        longs = merge_hits([r for r in lexical if r.get("status") != "mid"], semantic, max(24, limit*3), self.vectors.settings)
        # 活跃事实、中期记录、归档历史继续分开，归档只作为历史，不冒充当前状态。
        return ([r for r in longs if r["status"] == "active"]
                + [r for r in lexical if r.get("status") == "mid"]
                + [r for r in longs if r["status"] == "archived"])[:limit]

    # ---------- 任务 ----------
    @property
    def _tasks_path(self) -> Path:
        return self.brain / "memory" / "tasks.json"

    def tasks(self) -> List[Dict[str, Any]]:
        if not self._tasks_path.exists():
            return []
        try:
            return json.loads(self._tasks_path.read_text(encoding="utf-8"))
        except (ValueError, OSError):
            return []

    def save_tasks(self, items: List[Dict[str, Any]]) -> None:
        _atomic_write(self._tasks_path,
                      json.dumps(items, ensure_ascii=False, indent=2))

    def open_tasks(self) -> List[Dict[str, Any]]:
        now = datetime.now().astimezone()
        out = []
        for task in self.tasks():
            if task.get("status") in ("done", "expired"):
                continue
            if self.task_expired(task, now):
                continue
            out.append(task)
        return out

    @staticmethod
    def task_age_hours(task: Dict[str, Any], now=None) -> float:
        now = now or datetime.now().astimezone()
        raw = task.get("updated_at") or task.get("started_at") or ""
        try:
            then = datetime.fromisoformat(raw)
        except (TypeError, ValueError):
            return 0.0
        return max(0.0, (now - then).total_seconds() / 3600.0)

    @staticmethod
    def task_expired(task: Dict[str, Any], now=None) -> bool:
        now = now or datetime.now().astimezone()
        raw = task.get("expires_at") or ""
        if not raw:
            return False
        try:
            return datetime.fromisoformat(raw) <= now
        except (TypeError, ValueError):
            return False

    def expire_tasks(self) -> int:
        """把到期的任务标成 expired。"""
        now = datetime.now().astimezone()
        items = self.tasks()
        changed = 0
        for task in items:
            if task.get("status") in ("done", "expired"):
                continue
            if self.task_expired(task, now):
                task["status"] = "expired"
                task["updated_at"] = now.isoformat()
                changed += 1
        if changed:
            self.save_tasks(items)
        return changed

    def upsert_task(self, title: str, status: str = "doing", note: str = "",
                    task_id: str = "", expires_hours: float = 0) -> Dict[str, Any]:
        items = self.tasks()
        now = datetime.now().astimezone().isoformat()
        target = None
        if task_id:
            target = next((i for i in items if i.get("id") == task_id), None)
        if target is None and title:
            # 模型经常自己编 id，按标题回退匹配，避免堆出重复任务
            target = next((i for i in items if i.get("title") == title), None)
        if target is not None:
            target.update({"status": status, "progress_note": note[:200],
                           "updated_at": now})
            if expires_hours:
                target["expires_at"] = (
                    datetime.now().astimezone()
                    + timedelta(hours=float(expires_hours))).isoformat()
            self.save_tasks(items)
            return target
        hours = float(expires_hours) if expires_hours else 12.0
        item = {
            "id": "task_%s" % datetime.now().strftime("%Y%m%d%H%M%S"),
            "title": title[:80],
            "status": status,
            "progress_note": note[:200],
            "started_at": now,
            "updated_at": now,
            "expires_at": (datetime.now().astimezone()
                           + timedelta(hours=hours)).isoformat(),
        }
        items.append(item)
        self.save_tasks(items[-60:])
        return item

    # ---------- 人工注入记忆（只读） ----------
    INJECTED_LIMIT = 1200

    @property
    def injected_path(self) -> Path:
        return self.brain / "memory" / "injected.md"

    def injected(self) -> str:
        """读取人工注入记忆：每行一条，# 开头的行是注释，总长不超过 1200 字。

        这个文件只能由人改，模型没有任何写入通道。
        """
        if not self.injected_path.exists():
            return ""
        entries = []
        total = 0
        try:
            raw = self.injected_path.read_text(encoding="utf-8")
        except OSError:
            return ""
        for line in raw.splitlines():
            text = line.strip()
            if not text or text.startswith("#"):
                continue
            if total + len(text) > self.INJECTED_LIMIT:
                entries.append("- ……（重要记忆超出 1200 字，后面的先放不下）")
                break
            entries.append("- " + text)
            total += len(text)
        return "\n".join(entries)

    def injected_entries(self) -> List[str]:
        text = self.injected()
        return [line[2:] for line in text.splitlines() if line.startswith("- ")]

    # ---------- 聊天记录 ----------
    def search_history(self, args, *, relations=None, groups=None, resolved_who=""):
        from .history import HistorySearch
        return HistorySearch(self, relations, groups).search(args, resolved_who)

    def chat_log(self, conversation: str, limit: int = 20,
                 hours: Optional[int] = None, kind: Optional[str] = None) -> List[Dict[str, Any]]:
        """从聊天数据库按容量取最近的对话，不遍历 JSON 文件。"""
        if not conversation:
            return []
        limit = max(1, int(limit))
        table = self._chat_table_of(conversation)
        if not table:
            return []
        sql = "SELECT id, ts, kind, speaker, text, metadata FROM \"%s\"" % table
        params: List[Any] = []
        clauses = []
        if hours is not None:
            cutoff = (datetime.now().astimezone() - timedelta(hours=int(hours))).isoformat()
            clauses.append("ts >= ?")
            params.append(cutoff)
        if kind is not None:
            # 先按类型筛选再限量，保证大量新消息不会挤掉角色最后的实际发言。
            clauses.append("kind = ?")
            params.append(kind)
        if clauses:
            sql += " WHERE " + " AND ".join(clauses)
        sql += " ORDER BY ts DESC, id DESC LIMIT ?"
        params.append(limit)
        rows = self._chat.execute(sql, params).fetchall()
        out = []
        for row in reversed(rows):
            out.append(self._chat_row(row, conversation))
        return out

    def close(self) -> None:
        self.long_store.close()
        try:
            self._chat.close()
        except sqlite3.DatabaseError:
            pass
