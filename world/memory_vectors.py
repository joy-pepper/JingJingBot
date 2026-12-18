"""可重建的 SQLite 向量索引：本地 CPU 推理，正文始终从原档案读取。"""
import asyncio
from concurrent.futures import ThreadPoolExecutor
import hashlib
import json
import logging
import math
import sqlite3

from config import ROOT

log = logging.getLogger("world.memory.vectors")


def document(row):
    return ((row.get("topic") or "") + "\n" + row["text"]).strip()


def text_hash(text, topic):
    return hashlib.sha256(document(dict(text=text, topic=topic)).encode("utf-8")).hexdigest()


class LocalEmbedding:
    """懒加载 ONNX CPU 模型；运行时只读缓存，下载由准备命令显式执行。"""
    def __init__(self, settings):
        self.settings, self.model = settings, None

    def encode(self, texts, *, query=False):
        if self.model is None:
            from fastembed import TextEmbedding
            s = self.settings
            self.model = TextEmbedding(model_name=s["model"], cache_dir=str(ROOT / s["cache_dir"]),
                                       threads=s["threads"], providers=["CPUExecutionProvider"],
                                       local_files_only=True)
        rows = self.model.query_embed(texts) if query else self.model.embed(texts, batch_size=self.settings["batch_size"])
        return [row.tolist() for row in rows]


class VectorMemory:
    def __init__(self, memory, settings, embedder=None):
        self.memory, self.settings = memory, dict(settings)
        self.embedder = embedder or LocalEmbedding(self.settings)
        # 模型/维度/预处理变化产生独立身份；旧索引不得混入新模型空间。
        from importlib.metadata import version, PackageNotFoundError
        try:
            implementation = version("fastembed")
        except PackageNotFoundError:
            implementation = "missing"
        self.model_key = hashlib.sha256(json.dumps(["fastembed", implementation, settings["model"],
                                                    settings["dimensions"], "topic-text-v1"], ensure_ascii=False).encode()).hexdigest()
        self.path = memory.brain / "memory" / "vectors.db"
        self.db = None
        self.executor, self.task, self.future = None, None, None
        self.running = False
        self.last_error = ""

    def start(self):
        if self.settings["enabled"] and not self.running:
            self.running = True
            self.executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="memory-vectors")
            self.task = asyncio.create_task(self._loop(), name="memory-vectors")

    def _open(self):
        if self.db is not None:
            return self.db
        import sqlite_vec
        db = sqlite3.connect(str(self.path), timeout=2, isolation_level=None, uri=True)
        try:
            db.enable_load_extension(True)
            try:
                sqlite_vec.load(db)
            finally:
                db.enable_load_extension(False)
            db.row_factory = sqlite3.Row
            db.execute("PRAGMA journal_mode=WAL")
            db.execute("ATTACH DATABASE ? AS original", (self.memory.long_store.path.resolve().as_uri() + "?mode=ro",))
            db.create_function("memory_text_hash", 2, text_hash)
            db.create_function("has_person", 2, lambda people, wanted: bool(set(json.loads(people)) & set(json.loads(wanted))))
            db.execute("CREATE TABLE IF NOT EXISTS vectors(memory_id TEXT PRIMARY KEY, version INTEGER NOT NULL, text_hash TEXT NOT NULL, model_key TEXT NOT NULL, vector BLOB NOT NULL)")
            self.db = db
        except BaseException:
            db.close()
            raise
        return db

    def _encode(self, texts, query=False):
        import sqlite_vec
        rows = self.embedder.encode(texts, query=query)
        if len(rows) != len(texts):
            raise ValueError("向量条数不匹配")
        result = []
        for row in rows:
            if len(row) != self.settings["dimensions"] or any(not math.isfinite(float(v)) for v in row):
                raise ValueError("向量维度或数值无效")
            if sum(float(v) ** 2 for v in row) <= 0:
                raise ValueError("向量不能全为零")
            result.append(sqlite_vec.serialize_float32(row))
        return result

    def _batch(self):
        db = self._open()
        # 更新或删除原档案不需要同步写辅助库；读取时按当前版本、正文摘要核验。
        rows = db.execute("SELECT m.* FROM original.memories m LEFT JOIN vectors v ON v.memory_id=m.id "
                          "WHERE v.memory_id IS NULL OR v.version<>m.version OR v.model_key<>? "
                          "OR v.text_hash<>memory_text_hash(m.text,m.topic) "
                          "ORDER BY CASE m.status WHEN 'active' THEN 0 ELSE 1 END,m.updated_at,m.id LIMIT ?",
                          (self.model_key, self.settings["batch_size"])).fetchall()
        if not rows:
            db.execute("DELETE FROM vectors WHERE memory_id NOT IN (SELECT id FROM original.memories)")
            return 0
        blobs = self._encode([document(dict(row)) for row in rows])
        count = 0
        with db:
            for row, blob in zip(rows, blobs):
                current = db.execute("SELECT version,text,topic FROM original.memories WHERE id=?", (row["id"],)).fetchone()
                signature = text_hash(row["text"], row["topic"])
                if current is None or current["version"] != row["version"] or text_hash(current["text"], current["topic"]) != signature:
                    continue
                db.execute("INSERT OR REPLACE INTO vectors VALUES(?,?,?,?,?)", (row["id"], row["version"], signature, self.model_key, blob))
                count += 1
        return count

    def _search(self, query, limit, filters):
        db = self._open()
        vector = self._encode([query[:self.settings["max_query_chars"]]], query=True)[0]
        conditions = ["v.model_key=?", "v.version=m.version", "v.text_hash=memory_text_hash(m.text,m.topic)"]
        params = [self.model_key]
        if not filters.get("archived", False):
            conditions.append("m.status='active'")
        if filters.get("public_only"):
            conditions.append("m.sensitivity='public'")
        if filters.get("people"):
            conditions.append("has_person(m.people,?)")
            params.append(json.dumps(list(filters["people"])))
        if filters.get("exclude"):
            conditions.append("m.id NOT IN (" + ",".join("?" for _ in filters["exclude"]) + ")")
            params.extend(filters["exclude"])
        for key, expression in (("start", "m.observed_at>=?"), ("end", "m.observed_at<?")):
            if filters.get(key):
                conditions.append(expression)
                params.append(filters[key])
        # 当前档案量很小，直接在过滤后的集合中用扩展计算余弦距离；不先全库 top-k 再过滤。
        rows = db.execute("SELECT m.id,m.version,vec_distance_cosine(v.vector,?) distance "
                          "FROM vectors v JOIN original.memories m ON m.id=v.memory_id WHERE " + " AND ".join(conditions)
                          + " ORDER BY distance,m.id LIMIT ?", [vector] + params + [max(1, min(100, limit))]).fetchall()
        return [dict(row, similarity=1-row["distance"]) for row in rows
                if math.isfinite(row["distance"]) and 1-row["distance"] >= self.settings["min_similarity"]]

    async def _work(self, function, *args, timeout=None):
        # 一条工作线程不排积压队列：索引或查询忙时立即回退关键词，不占 Session 等待槽。
        if not self.running or (self.future is not None and not self.future.done()):
            return None
        self.future = asyncio.get_running_loop().run_in_executor(self.executor, function, *args)
        # 超时后线程继续完成，但异常必须被取走；同一时刻仍不接受后续积压工作。
        self.future.add_done_callback(lambda f: f.exception() if not f.cancelled() else None)
        try:
            if timeout:
                return await asyncio.wait_for(asyncio.shield(self.future), timeout)
            return await asyncio.shield(self.future)
        except asyncio.TimeoutError:
            self._error("查询超时")
        except Exception as exc:
            self._error(type(exc).__name__)
        return None

    def _error(self, reason):
        if self.last_error != reason:
            log.warning("长期记忆向量检索暂不可用，沿用关键词：%s", reason)
        self.last_error = reason

    async def _loop(self):
        while True:
            count = await self._work(self._batch)
            if count:
                self.last_error = ""
                log.info("长期记忆向量索引进度：本批 %s 条 model=%s", count, self.settings["model"])
                await asyncio.sleep(.05)
            else:
                await asyncio.sleep(self.settings["poll_seconds"])

    async def search(self, query, limit=20, **filters):
        if not query.strip():
            return []
        rows = await self._work(self._search, query, limit, filters, timeout=self.settings["query_timeout_seconds"])
        if rows is not None:
            self.last_error = ""
        out = []
        for row in rows or []:
            current = self.memory.long_store.get(row["id"])
            # 工作线程结束后原文仍可能被整理更新，再核对一次；绝不返回索引里的旧正文。
            if current and current["version"] == row["version"]:
                out.append(current)
        return out

    async def close(self):
        self.running = False
        if self.task is not None:
            self.task.cancel()
            await asyncio.gather(self.task, return_exceptions=True)
            self.task = None
        if self.future is not None:
            await asyncio.gather(self.future, return_exceptions=True)
        if self.executor is not None:
            if self.db is not None:
                await asyncio.get_running_loop().run_in_executor(self.executor, self.db.close)
                self.db = None
            self.executor.shutdown(wait=True)
            self.executor = None


def merge_hits(lexical, semantic, limit, settings):
    """按名次融合而非混用字词得分与余弦分数；同分优先关键词，保持总量上限。"""
    scores, records = {}, {}
    for weight, rows in ((settings["lexical_weight"], lexical), (settings["semantic_weight"], semantic)):
        for rank, row in enumerate(rows, 1):
            key = row["id"]
            records[key] = row
            scores[key] = scores.get(key, 0) + weight / (60 + rank)
    lexical_rank = {row["id"]: rank for rank, row in enumerate(lexical)}
    return [records[key] for key in sorted(scores, key=lambda k: (-scores[k], lexical_rank.get(k, 1000000), k))[:limit]]


if __name__ == "__main__":
    # 准备命令只下载并验证公开模型，不打开角色记忆，也不调用聊天 API。
    import argparse
    from .vector_config import load
    parser = argparse.ArgumentParser(description="准备本地中文记忆向量模型（不读取角色档案）")
    parser.add_argument("command", choices=["prepare"])
    parser.parse_args()
    settings = load()
    import os
    # 公开小模型采用普通 HTTPS 下载，避免额外的 Xet 下载进程与网络代理不兼容。
    os.environ.setdefault("HF_HUB_DISABLE_XET", "1")
    from fastembed import TextEmbedding
    model = TextEmbedding(model_name=settings["model"], cache_dir=str(ROOT / settings["cache_dir"]),
                          threads=settings["threads"], providers=["CPUExecutionProvider"], local_files_only=False)
    vector = list(model.embed(["本地中文记忆模型准备检查"]))[0]
    if len(vector) != settings["dimensions"]:
        raise ValueError("模型实际维度与配置不一致")
    print("模型已准备：%s；%s 维；CPU；缓存 %s" % (settings["model"], len(vector), ROOT / settings["cache_dir"]))
