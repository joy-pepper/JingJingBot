"""长期档案：当前版本、不可覆盖的修订记录、来源以及幂等整理批次。"""
from contextlib import contextmanager
from datetime import datetime, timezone
import hashlib
import json
import logging
from pathlib import Path
import re
import sqlite3
import threading
import uuid
from .clock import local_time

log = logging.getLogger("world.memory.long")


class MemoryChangeError(ValueError):
    pass


class ReviewBudgetReached(RuntimeError):
    """当日旧档案调用额度已用完，属于正常结束而非整理失败。"""


def encoded(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def digest(value):
    return hashlib.sha256(encoded(value).encode("utf-8")).hexdigest()


def stamp(value=None):
    if isinstance(value, str):
        try:
            value = datetime.fromisoformat(value)
        except ValueError:
            raise MemoryChangeError("记忆来源时间无效") from None
    if value is None:
        value = datetime.now().astimezone()
    if not isinstance(value, datetime):
        raise MemoryChangeError("记忆来源时间无效")
    if value.tzinfo is None:
        value = value.astimezone()
    return value.astimezone(timezone.utc).isoformat(timespec="microseconds")


def people_of(values):
    if not isinstance(values, list) or any(not isinstance(item, str) for item in values):
        raise MemoryChangeError("people 必须是字符串数组")
    return sorted(set(item.strip() for item in values if item.strip()))


class LongMemoryStore:
    def __init__(self, path, legacy_path, settings):
        self.path, self.settings = Path(path), settings
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.lock = threading.RLock()
        self.db = sqlite3.connect(str(self.path), timeout=5, isolation_level=None, check_same_thread=False)
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA foreign_keys=ON")
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.create_function("memory_score", 2, self._score)
        self.db.create_function("memory_has_person", 2, lambda people, wanted: bool(set(json.loads(people)) & set(json.loads(wanted))))
        try:
            self._schema()
            self._import_legacy(Path(legacy_path))
        except BaseException:
            self.db.close()
            raise

    @staticmethod
    def _score(weight, when):
        try:
            age = max(0, (datetime.now(timezone.utc) - datetime.fromisoformat(when)).total_seconds() / 86400)
        except (ValueError, TypeError):
            age = 0
        return float(weight) * .5 ** (age / 120)

    def _schema(self):
        self.db.executescript("""
            CREATE TABLE IF NOT EXISTS metadata(key TEXT PRIMARY KEY, value TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS memories(
                id TEXT PRIMARY KEY, version INTEGER NOT NULL, status TEXT NOT NULL,
                text TEXT NOT NULL, people TEXT NOT NULL, topic TEXT NOT NULL,
                weight INTEGER NOT NULL, sensitivity TEXT NOT NULL,
                created_at TEXT NOT NULL, updated_at TEXT NOT NULL, observed_at TEXT NOT NULL,
                protected INTEGER NOT NULL DEFAULT 0, archive_reason TEXT NOT NULL DEFAULT '',
                superseded_by TEXT NOT NULL DEFAULT '');
            CREATE INDEX IF NOT EXISTS memories_status ON memories(status, weight, observed_at);
            CREATE TABLE IF NOT EXISTS revisions(
                memory_id TEXT NOT NULL REFERENCES memories(id), version INTEGER NOT NULL,
                record TEXT NOT NULL, batch_id TEXT NOT NULL, operation TEXT NOT NULL,
                reason TEXT NOT NULL, changed_at TEXT NOT NULL,
                PRIMARY KEY(memory_id,version));
            CREATE TABLE IF NOT EXISTS evidence(ref TEXT PRIMARY KEY, record TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS memory_sources(
                memory_id TEXT NOT NULL REFERENCES memories(id), ref TEXT NOT NULL REFERENCES evidence(ref),
                introduced_version INTEGER NOT NULL, PRIMARY KEY(memory_id,ref));
            CREATE TABLE IF NOT EXISTS batches(id TEXT PRIMARY KEY, result TEXT NOT NULL, completed_at TEXT NOT NULL,
                stage TEXT NOT NULL, scope TEXT NOT NULL);
            CREATE INDEX IF NOT EXISTS batches_scope ON batches(stage,scope);
            CREATE TABLE IF NOT EXISTS processed_sources(
                stage TEXT NOT NULL, scope TEXT NOT NULL, ref TEXT NOT NULL,
                batch_id TEXT NOT NULL REFERENCES batches(id), PRIMARY KEY(stage,scope,ref));
            CREATE TABLE IF NOT EXISTS reviews(
                stage TEXT NOT NULL, memory_id TEXT NOT NULL REFERENCES memories(id),
                version INTEGER NOT NULL, reviewed_on TEXT NOT NULL, PRIMARY KEY(stage,memory_id));
            CREATE TABLE IF NOT EXISTS review_budget(day TEXT PRIMARY KEY, calls INTEGER NOT NULL);
        """)
        version = self.db.execute("SELECT value FROM metadata WHERE key='schema_version'").fetchone()
        if version is not None and version[0] not in ("1", "2"):
            raise MemoryChangeError("长期记忆数据库版本不受支持，未修改原始档案")
        with self.transaction():
            columns = {row[1] for row in self.db.execute("PRAGMA table_info(reviews)")}
            if "reviewed_at" not in columns:
                self.db.execute("ALTER TABLE reviews ADD COLUMN reviewed_at TEXT NOT NULL DEFAULT ''")
                # 旧日期仅作轮换顺序基准；原有复核版本和记录全部保留。
                for row in self.db.execute("SELECT stage,memory_id,reviewed_on FROM reviews").fetchall():
                    self.db.execute("UPDATE reviews SET reviewed_at=? WHERE stage=? AND memory_id=?",
                                    (stamp(row["reviewed_on"] + "T12:00:00"), row["stage"], row["memory_id"]))
            self.db.execute("INSERT OR REPLACE INTO metadata VALUES('schema_version','2')")

    @contextmanager
    def transaction(self):
        with self.lock:
            self.db.execute("BEGIN IMMEDIATE")
            try:
                yield
                self.db.execute("COMMIT")
            except BaseException:
                self.db.execute("ROLLBACK")
                raise

    def _import_legacy(self, path):
        # 原 JSONL 始终只读；一次事务导入并写标记，中断后整体重试而不会导入半套。
        with self.transaction():
            if self.db.execute("SELECT 1 FROM metadata WHERE key='legacy_import'").fetchone():
                return
            raw = path.read_bytes() if path.exists() else b""
            count, invalid = 0, 0
            for number, line in enumerate(raw.decode("utf-8-sig").splitlines(), 1):
                if not line.strip():
                    continue
                try:
                    item = json.loads(line)
                    if not isinstance(item, dict) or not isinstance(item.get("text"), str) or not item["text"].strip():
                        raise ValueError()
                    when = stamp(item.get("observed_at") or item.get("ts") or (item.get("date", "") + "T12:00:00"))
                    people = people_of(item.get("people") or [])
                    weight = max(1, min(5, int(item.get("weight") or 3)))
                except (ValueError, TypeError):
                    invalid += 1
                    continue
                ident = "lg_" + uuid.uuid5(uuid.NAMESPACE_URL, "legacy:%d:%s" % (number, digest(item))).hex
                record = dict(id=ident, version=1, status="active", text=item["text"].strip(), people=people,
                              topic=str(item.get("topic") or ""), weight=weight,
                              sensitivity="private" if item.get("sensitivity") == "private" else "public",
                              created_at=when, updated_at=when, observed_at=when,
                              protected=bool(item.get("protected", False)), archive_reason="", superseded_by="")
                self._insert(record)
                evidence = dict(item, ref="legacy:%d:%s" % (number, digest(item)), observed_at=when,
                                sensitivity=record["sensitivity"])
                self._add_evidence(record, [evidence])
                self._revision(record, "legacy-import", "import", "导入原始 JSONL")
                count += 1
            info = dict(imported=count, invalid=invalid, sha256=hashlib.sha256(raw).hexdigest(), at=stamp())
            self.db.execute("INSERT INTO metadata VALUES('legacy_import',?)", (encoded(info),))
            if invalid:
                log.warning("长期记忆导入跳过 %d 条无效记录，原始 JSONL 已保留", invalid)

    @staticmethod
    def _decode(row):
        if row is None:
            return None
        item = dict(row)
        item["people"] = json.loads(item["people"])
        item["protected"] = bool(item["protected"])
        item["ts"] = item["observed_at"]
        item["date"] = datetime.fromisoformat(item["observed_at"]).astimezone().strftime("%Y-%m-%d")
        return item

    def get(self, ident, version=None):
        with self.lock:
            if version is None:
                return self._decode(self.db.execute("SELECT * FROM memories WHERE id=?", (ident,)).fetchone())
            row = self.db.execute("SELECT record FROM revisions WHERE memory_id=? AND version=?", (ident, version)).fetchone()
            return json.loads(row[0]) if row else None

    def history(self, ident):
        with self.lock:
            return [dict(row, record=json.loads(row["record"])) for row in self.db.execute(
                "SELECT * FROM revisions WHERE memory_id=? ORDER BY version", (ident,))]

    def sources(self, ident, version=None):
        with self.lock:
            sql = "SELECT e.record FROM evidence e JOIN memory_sources s ON s.ref=e.ref WHERE s.memory_id=?"
            params = [ident]
            if version is not None:
                sql += " AND s.introduced_version<=?"
                params.append(version)
            return [json.loads(row[0]) for row in self.db.execute(sql + " ORDER BY e.ref", params)]

    def active(self, limit=20, public_only=False):
        with self.lock:
            return [self._decode(row) for row in self.db.execute(
                "SELECT * FROM memories WHERE status='active' " + ("AND sensitivity='public' " if public_only else "")
                + "ORDER BY memory_score(weight,observed_at) DESC,observed_at DESC,id LIMIT ?",
                (max(0, int(limit)),))]

    def change_marker(self):
        """只读变化标识供 Session 关联缓存失效；不保存查询或额外领域状态。"""
        with self.lock:
            return tuple(self.db.execute("SELECT count(*),coalesce(sum(version),0),coalesce(max(updated_at),'') FROM memories").fetchone())

    def search(self, keyword, limit=8, archived=True, public_only=False, people=(), start=None, end=None):
        conditions = ["(instr(text,?)>0 OR instr(topic,?)>0 OR instr(people,?)>0)"]
        params = [keyword, keyword, keyword]
        if not archived:
            conditions.append("status='active'")
        if public_only:
            conditions.append("sensitivity='public'")
        if people:
            conditions.append("memory_has_person(people,?)")
            params.append(encoded(list(people)))
        for value, expression in ((start, "observed_at>=?"), (end, "observed_at<?")):
            if value:
                conditions.append(expression)
                params.append(stamp(value))
        with self.lock:
            return [self._decode(row) for row in self.db.execute(
                "SELECT * FROM memories WHERE " + " AND ".join(conditions)
                + " ORDER BY CASE status WHEN 'active' THEN 0 ELSE 1 END,memory_score(weight,observed_at) DESC,observed_at DESC,id LIMIT ?",
                params + [max(0, int(limit))])]

    def related(self, texts, people=(), limit=20, matched_only=False):
        # 中文使用有上限的双字片段召回候选；是否同一事实仍由整理模型判断。
        terms = list(dict.fromkeys(str(person) for person in people if person))[:8]
        chunks = re.findall(r"[\u3400-\u9fff]{2,}|[A-Za-z0-9_]{3,}", " ".join(texts))
        for chunk in chunks:
            terms.extend([chunk] if chunk.isascii() else [chunk[i:i + 2] for i in range(len(chunk) - 1)])
        terms = list(dict.fromkeys(terms))[:32]
        if not terms:
            return [] if matched_only else self.active(limit)
        expression = "+".join("(instr(text,?)>0 OR instr(people,?)>0 OR instr(topic,?)>0)" for _ in terms)
        args = [term for term in terms for _ in range(3)]
        with self.lock:
            rows = self.db.execute("SELECT *, (" + expression + ") rank FROM memories WHERE status='active' "
                                   + ("AND rank>0 " if matched_only else "")
                                   + "ORDER BY rank DESC,memory_score(weight,observed_at) DESC,id LIMIT ?", args + [limit])
            return [self._decode(row) for row in rows]

    def maintenance(self, day, limit, exclude=()):
        with self.lock:
            exclusion = " AND m.id NOT IN (" + ",".join("?" for _ in exclude) + ")" if exclude else ""
            return [self._decode(row) for row in self.db.execute(
                "SELECT m.* FROM memories m LEFT JOIN reviews r ON r.stage='nightly' AND r.memory_id=m.id "
                "WHERE m.status='active' AND (r.memory_id IS NULL OR r.version<>m.version OR r.reviewed_on<?) "
                + exclusion + " ORDER BY coalesce(nullif(r.reviewed_at,''),m.created_at),m.id LIMIT ?", [day] + list(exclude) + [limit])]

    def review_calls(self, day):
        with self.lock:
            row = self.db.execute("SELECT calls FROM review_budget WHERE day=?", (day,)).fetchone()
            return row[0] if row else 0

    def review_remaining(self, day):
        with self.lock:
            return self.db.execute("SELECT count(*) FROM memories m LEFT JOIN reviews r "
                                   "ON r.stage='nightly' AND r.memory_id=m.id WHERE m.status='active' "
                                   "AND (r.memory_id IS NULL OR r.version<>m.version OR r.reviewed_on<?)", (day,)).fetchone()[0]

    def reserve_review_call(self, day):
        # HTTP 调用前持久化扣次，重试、重启和不同日期的补整理共用实际当天的额度。
        with self.transaction():
            used = self.review_calls(day)
            if used >= self.settings["maintenance_calls_per_day"]:
                raise ReviewBudgetReached("今日旧档案复核额度已用完")
            self.db.execute("INSERT OR REPLACE INTO review_budget VALUES(?,?)", (day, used + 1))
            return used + 1

    def review_references(self, targets, limit):
        """从全库召回相似及较新的参考，不将人物重合当成充分的事项关联。"""
        excluded = {row["id"] for row in targets}
        gathered = {}
        for target in targets:
            chunks = re.findall(r"[\u3400-\u9fff]{2,}|[A-Za-z0-9_]{3,}", target["text"] + " " + target["topic"])
            terms = list(dict.fromkeys(term for chunk in chunks for term in
                                      ([chunk] if chunk.isascii() else [chunk[i:i + 2] for i in range(len(chunk) - 1)])))[:32]
            if not terms:
                continue
            expression = "+".join("(instr(text,?)>0 OR instr(topic,?)>0)" for _ in terms)
            args = [term for term in terms for _ in range(2)]
            with self.lock:
                # 同时取最相似和匹配中的较新记录；检索不宣称覆盖完整时间线。
                for order in ("rank DESC,observed_at DESC,id", "observed_at DESC,rank DESC,id"):
                    rows = self.db.execute("SELECT *, (" + expression + ") rank FROM memories WHERE status='active' "
                                           "AND rank>0 AND id NOT IN (" + ",".join("?" for _ in excluded) + ") "
                                           "ORDER BY " + order + " LIMIT ?", args + list(excluded) + [limit]).fetchall()
                    for row in rows:
                        item = self._decode(row)
                        gathered[item["id"]] = item
        # 交替保留相似项与新事实，避免大量旧的近似措辞淹没最新证据。
        similar = sorted(gathered.values(), key=lambda row: (-row["rank"], row["id"]))
        recent = sorted(gathered.values(), key=lambda row: row["observed_at"], reverse=True)
        out, seen = [], set()
        for pair in zip(similar, recent):
            for row in pair:
                if row["id"] not in seen:
                    out.append(row)
                    seen.add(row["id"])
                if len(out) >= limit:
                    return out
        return out

    def stats(self):
        with self.lock:
            result = {row["status"]: row["n"] for row in self.db.execute("SELECT status,count(*) n FROM memories GROUP BY status")}
            result["active_chars"] = self.db.execute("SELECT coalesce(sum(length(text)),0) FROM memories WHERE status='active'").fetchone()[0]
            return {"active": result.get("active", 0), "archived": result.get("archived", 0), "active_chars": result["active_chars"]}

    def batch(self, batch_id):
        with self.lock:
            row = self.db.execute("SELECT result FROM batches WHERE id=?", (batch_id,)).fetchone()
            return json.loads(row[0]) if row else None

    def pending(self, stage, scope, sources):
        with self.lock:
            done = {row[0] for row in self.db.execute("SELECT ref FROM processed_sources WHERE stage=? AND scope=?", (stage, scope))}
        return [source for source in sources if source["ref"] not in done]

    def scope_results(self, stage, scope):
        with self.lock:
            return [dict(json.loads(row["result"]), batch_id=row["id"]) for row in self.db.execute(
                "SELECT id,result FROM batches WHERE stage=? AND scope=? ORDER BY completed_at,id", (stage, scope))]

    def uncovered_by_hourly(self, day, sources):
        """只跳过已成功长期入档的小时来源及其摘要；旧轻量/无标记回执保守补读。"""
        with self.lock:
            receipts = {row[0]: json.loads(row[1]) for row in self.db.execute(
                "SELECT id,result FROM batches WHERE stage='hourly' AND scope LIKE ?", (day + "T%",))}
            completed = {key: value for key, value in receipts.items() if value.get("long_term_processed") is True}
            covered = {row[0] for row in self.db.execute(
                "SELECT p.ref,p.batch_id FROM processed_sources p JOIN batches b ON b.id=p.batch_id "
                "WHERE p.stage='hourly' AND b.scope LIKE ?", (day + "T%",)) if row[1] in completed}
            summaries = {item["id"] for receipt in completed.values() for item in receipt.get("mid", [])}
        return [row for row in sources if row["ref"] not in covered and not (
            row.get("kind") == "mid" and (row.get("raw") or {}).get("kind") == "hourly"
            and (row.get("raw") or {}).get("id") in summaries)]

    def _insert(self, item):
        keys = ("id", "version", "status", "text", "people", "topic", "weight", "sensitivity", "created_at", "updated_at", "observed_at", "protected", "archive_reason", "superseded_by")
        values = [encoded(item[key]) if key == "people" else item[key] for key in keys]
        self.db.execute("INSERT INTO memories(" + ",".join(keys) + ") VALUES(" + ",".join("?" for _ in keys) + ")", values)

    def _update(self, item):
        self.db.execute("UPDATE memories SET version=?,status=?,text=?,people=?,topic=?,weight=?,sensitivity=?,updated_at=?,observed_at=?,archive_reason=?,superseded_by=? WHERE id=?",
                        (item["version"], item["status"], item["text"], encoded(item["people"]), item["topic"], item["weight"], item["sensitivity"], item["updated_at"], item["observed_at"], item["archive_reason"], item["superseded_by"], item["id"]))

    def _revision(self, item, batch_id, operation, reason):
        self.db.execute("INSERT INTO revisions VALUES(?,?,?,?,?,?,?)", (item["id"], item["version"], encoded(item), batch_id, operation, reason, stamp()))

    def _add_evidence(self, item, evidence):
        for source in evidence:
            self.db.execute("INSERT OR IGNORE INTO evidence VALUES(?,?)", (source["ref"], encoded(source)))
            self.db.execute("INSERT OR IGNORE INTO memory_sources VALUES(?,?,?)", (item["id"], source["ref"], item["version"]))

    def apply(self, operations, batch_id, sources, candidates, *, extras=None, review_day=None,
              stage="manual", scope="", source_refs=(), review_targets=None, context_limited=False):
        """候选版本校验、全部变更、来源、审计与幂等回执在同一事务提交。"""
        if not isinstance(operations, list) or len(operations) > self.settings["max_operations"]:
            raise MemoryChangeError("operations 不是数组或超过单批操作上限")
        with self.transaction():
            done = self.batch(batch_id)
            if done is not None:
                return done
            allowed = {row["id"]: row["version"] for row in candidates}
            reviewing = review_targets is not None or stage == "review" or review_day is not None
            review_ids = set(review_targets) if review_targets is not None else set(allowed) if reviewing else set()
            if reviewing and not review_ids.issubset(allowed):
                raise MemoryChangeError("复核目标不在实际提供的候选中")
            for ident, version in allowed.items():
                current = self.get(ident)
                if current is None or current["version"] != version or current["status"] != "active":
                    raise MemoryChangeError("候选版本已变化，请用最新候选重新整理")
            result = dict(created=0, updated=0, merged=0, archived=0, kept=0, ids=[], **(extras or {}))
            touched = set()
            def target(spec):
                ident, version = spec.get("id"), spec.get("version")
                if not isinstance(ident, str) or ident not in allowed or type(version) is not int or version != allowed[ident]:
                    raise MemoryChangeError("目标 ID 或版本不在本批候选中")
                item = self.get(ident)
                if item is None or item["version"] != version or item["status"] != "active":
                    raise MemoryChangeError("候选版本已变化，请用最新候选重新整理")
                if ident in touched:
                    raise MemoryChangeError("同一条记忆在一批中只能操作一次")
                touched.add(ident)
                return item
            for op in operations:
                if not isinstance(op, dict) or op.get("op") not in ("create", "update", "merge", "archive", "keep"):
                    raise MemoryChangeError("未知长期记忆操作")
                action = op["op"]
                if reviewing and action == "create":
                    raise MemoryChangeError("旧档案复核禁止 create 新增，只能修改已有档案或保持不变")
                if reviewing and context_limited and action != "keep":
                    raise MemoryChangeError("复核参考因预算被裁剪，本批只能保持原样，不能依据不完整上下文修改")
                old = target(op) if action != "create" else None
                if reviewing and action != "merge" and old["id"] not in review_ids:
                    raise MemoryChangeError("参考档案默认只读，不得顺带修改或标记已复核")
                if action == "keep":
                    result["kept"] += 1
                    continue
                refs = op.get("sources") or []
                if not isinstance(refs, list) or any(ref not in sources for ref in refs if isinstance(ref, str)) or any(not isinstance(ref, str) for ref in refs):
                    raise MemoryChangeError("记忆操作引用了未知来源")
                evidence = [sources[ref] for ref in refs]
                if reviewing and not refs:
                    raise MemoryChangeError("复核变更必须引用实际提供的来源")
                reason = op.get("reason", "")
                if not isinstance(reason, str) or not reason.strip():
                    raise MemoryChangeError("记忆变更必须说明 reason")
                merged = []
                if action == "merge":
                    if not isinstance(op.get("from"), list) or not op["from"]:
                        raise MemoryChangeError("merge 必须提供 from 数组及版本")
                    for spec in op["from"]:
                        if not isinstance(spec, dict):
                            raise MemoryChangeError("merge 的 from 必须包含 ID 和版本")
                        merged.append(target(spec))
                predecessors = ([old] if old else []) + merged
                if reviewing and action == "merge" and not any(row["id"] in review_ids for row in predecessors):
                    raise MemoryChangeError("合并必须涉及本批复核目标，不能只整理参考档案")
                if reviewing and action == "archive" and not any(sources[ref].get("id") != old["id"] for ref in refs):
                    raise MemoryChangeError("归档旧档案必须引用目标以外的明确证据")
                for previous in predecessors:
                    evidence.extend(self.sources(previous["id"]))
                if not evidence:
                    raise MemoryChangeError("长期记忆必须有可追溯来源")
                external = [sources[ref] for ref in refs if sources[ref].get("kind") != "long"]
                if action == "create" and stage in ("hourly", "nightly") and not external:
                    raise MemoryChangeError("新增档案必须引用本批中短期来源，不能仅凭旧档案新增")
                if action in ("update", "merge", "archive") and external and max(stamp(src["observed_at"]) for src in external) < max(row["observed_at"] for row in predecessors):
                    raise MemoryChangeError("旧事件不能覆盖较新的事实：目标 %s 的事件时间 %s，本操作来源最新时间 %s；"
                                            "请保持当前事实，勿用早期来源覆盖。" %
                                            (old["id"], local_time(max(row["observed_at"] for row in predecessors)),
                                             local_time(max(stamp(src["observed_at"]) for src in external))))
                if action == "archive":
                    if old["protected"]:
                        raise MemoryChangeError("人工保护的长期记忆不能被模型归档")
                    item = dict(old, version=old["version"] + 1, status="archived", updated_at=stamp(), archive_reason=reason,
                                sensitivity="private" if old["sensitivity"] == "private" or any(src.get("sensitivity") == "private" for src in evidence) else "public")
                    self._update(item)
                    self._revision(item, batch_id, action, reason)
                    self._add_evidence(item, evidence)
                    result["archived"] += 1
                    result["ids"].append(item["id"])
                    continue
                text = op.get("text")
                if not isinstance(text, str) or not 4 <= len(text.strip()) <= self.settings["max_text_chars"]:
                    raise MemoryChangeError("长期正文应为 4–%d 字" % self.settings["max_text_chars"])
                weight = op.get("weight", old["weight"] if old else 3)
                if type(weight) is not int or not 1 <= weight <= 5:
                    raise MemoryChangeError("长期记忆权重应为 1–5")
                people = people_of(op.get("people", old["people"] if old else []))
                topic = op.get("topic", old["topic"] if old else "")
                if not isinstance(topic, str) or len(topic) > 80:
                    raise MemoryChangeError("topic 应为不超过 80 字的字符串")
                if action == "create":
                    duplicate = self.db.execute("SELECT * FROM memories WHERE status='active' AND text=? AND people=? AND topic=? LIMIT 1", (text.strip(), encoded(people), topic)).fetchone()
                    if duplicate:
                        old = self._decode(duplicate)
                        if old["id"] in touched:
                            raise MemoryChangeError("新增内容与本批已操作条目重复")
                        touched.add(old["id"])
                        evidence.extend(self.sources(old["id"]))
                private = op.get("sensitivity") == "private" or any(src.get("sensitivity") == "private" for src in evidence) or any(row["sensitivity"] == "private" for row in predecessors + ([old] if old else []))
                when = max([stamp(src["observed_at"]) for src in evidence] + ([old["observed_at"]] if old else []))
                item = dict(id=old["id"] if old else "lg_" + uuid.uuid4().hex, version=old["version"] + 1 if old else 1,
                            status="active", text=text.strip(), people=people, topic=topic, weight=weight,
                            sensitivity="private" if private else "public", created_at=old["created_at"] if old else stamp(),
                            updated_at=stamp(), observed_at=when, protected=bool(old and old["protected"]), archive_reason="", superseded_by="")
                if old:
                    self._update(item)
                else:
                    self._insert(item)
                self._add_evidence(item, evidence)
                self._revision(item, batch_id, action, reason)
                result["updated" if old else "created"] += 1
                result["ids"].append(item["id"])
                for previous in merged:
                    if previous["protected"]:
                        raise MemoryChangeError("人工保护的长期记忆不能被合并归档")
                    previous.update(version=previous["version"] + 1, status="archived", updated_at=stamp(), archive_reason=reason, superseded_by=item["id"])
                    if item["sensitivity"] == "private":
                        previous["sensitivity"] = "private"
                    self._update(previous)
                    self._revision(previous, batch_id, "merge_archive", reason)
                    result["merged"] += 1
                    result["ids"].append(previous["id"])
            if review_day:
                for ident in (review_ids if reviewing else set(allowed)) | set(result["ids"]):
                    row = self.get(ident)
                    if row:
                        self.db.execute("INSERT OR REPLACE INTO reviews(stage,memory_id,version,reviewed_on,reviewed_at) VALUES('nightly',?,?,?,?)",
                                        (ident, row["version"], review_day, stamp()))
            self.db.execute("INSERT INTO batches VALUES(?,?,?,?,?)", (batch_id, encoded(result), stamp(), stage, scope))
            for ref in source_refs:
                try:
                    self.db.execute("INSERT INTO processed_sources VALUES(?,?,?,?)", (stage, scope, ref, batch_id))
                except sqlite3.IntegrityError:
                    raise MemoryChangeError("本批来源已经被其他整理提交，请刷新待处理来源") from None
            return result

    def close(self):
        with self.lock:
            self.db.close()
