"""只读历史检索：流式读取已有来源，有限结果、稳定ID和游标，不建立第二份记忆。"""
import base64
from datetime import datetime
import hashlib
import heapq
import json
import re

from .clock import local_time


def encoded(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def digest(value):
    return hashlib.sha256(encoded(value).encode()).hexdigest()[:24]


def epoch(value):
    if isinstance(value, str):
        value = datetime.fromisoformat(value.replace("Z", "+00:00"))
    return value.astimezone().timestamp()


class HistorySearch:
    def __init__(self, memory, relations=None, groups=None):
        self.memory, self.relations, self.groups = memory, relations, groups
        self.invalid = 0

    def person(self, ident):
        person = self.relations.get(ident) if self.relations and ident else None
        return (person or {}).get("nickname") or ident

    def privacy(self, conversation):
        if conversation.startswith("group:"):
            group = self.groups.get(conversation[6:]) if self.groups else None
            return (group or {}).get("privacy", "private") == "private"
        person = self.relations.get(conversation) if self.relations and conversation else None
        return (person or {}).get("privacy", "private") == "private"

    def lines(self, path):
        try:
            # 检索范围固定在当前 brain，目录中的软链接不能将查询引到外部文件。
            path.resolve().relative_to(self.memory.brain.resolve())
            with path.open(encoding="utf-8-sig") as stream:
                for index, line in enumerate(stream, 1):
                    if not line.strip():
                        continue
                    try:
                        row = json.loads(line)
                        if not isinstance(row, dict):
                            raise ValueError()
                        yield index, row
                    except ValueError:
                        self.invalid += 1
        except FileNotFoundError:
            return
        except (ValueError, RuntimeError, OSError):
            self.invalid += 1
            return

    def record(self, ident, source, kind, when, text, scope, *, speaker="", people=(), private=False, **extra):
        try:
            moment = epoch(when)
        except (ValueError, TypeError, AttributeError, OverflowError):
            self.invalid += 1
            return None
        speaker = str(speaker or "")
        people = [people] if isinstance(people, str) else people if isinstance(people, (list, tuple, set)) else []
        return dict(id=ident, source=source, kind=kind, time=local_time(when), speaker=speaker,
                    text=str(text or ""), private=private, **extra,
                    _key=(moment, ident), _scope=scope, _people={p for p in people if isinstance(p, str)} | {speaker})

    def speech(self, row, scope, people=()):
        text = row.get("played_text") or ""
        if not text and not row.get("current_word") and not row.get("playback_seconds"):
            return None
        return self.record("speech:" + str(row["speech_id"]), "voice", "实际语音发言", row.get("settled_at"),
                           text or "已播放语音，无法确认完整文字", scope, speaker=row.get("speaker") or "角色",
                           people=people, status=row.get("status", ""), current_word=row.get("current_word", ""), scene=row.get("scene", ""))

    def records(self, sources):
        mem = self.memory
        spoken_ids = set()
        if "voice" in sources:
            # 通话文件保留转写、绑定身份及实际发言；播放表中的同一 speech_id 不再重复返回。
            for path in sorted((mem.brain / "voice").glob("*.jsonl")):
                person = ""
                for index, row in self.lines(path):
                    if row.get("kind") == "started":
                        person = str(row.get("user_id") or "")
                    scope = "voice:" + path.stem
                    if row.get("kind") == "recognized":
                        yield self.record("asr:" + path.stem + ":" + str(row.get("sequence", index)), "voice", "语音自动转写，可能有误",
                                          row.get("started_at") or row.get("at"), row.get("text"), scope,
                                          speaker=self.person(person), people=[person], private=self.privacy(person),
                                          recognized_at=local_time(row.get("at")))
                    elif row.get("kind") == "speech_result" and row.get("speech_id"):
                        if row["speech_id"] in spoken_ids:
                            continue
                        saved = mem._chat.execute("SELECT record FROM speech_log WHERE speech_id=?", (row["speech_id"],)).fetchone()
                        if saved:
                            row = dict(row, **json.loads(saved[0]))
                        result = self.speech(row, scope, [person, self.person(person)])
                        if result:
                            spoken_ids.add(row["speech_id"])
                            yield result
            for result in mem._chat.execute("SELECT record FROM speech_log"):
                row = json.loads(result[0])
                if row["speech_id"] not in spoken_ids:
                    yield self.speech(row, "speech")
        if "chat" in sources:
            group_starts = {}
            for path in sorted((mem.brain / "memory" / "group").glob("*.jsonl")):
                conv = "group:" + path.stem
                seen = set()
                for index, row in self.lines(path):
                    if conv not in group_starts:
                        group_starts[conv] = row.get("ts", "")
                    speaker = self.person(row.get("member") or "") or row.get("name", "")
                    ident = "group:" + digest([conv, row.get("id") or row])
                    if ident in seen:
                        continue
                    seen.add(ident)
                    yield self.record(ident, "chat", "群消息", row.get("ts"), row.get("text"), conv,
                                      speaker=speaker, people=[conv, row.get("member", "")], private=self.privacy(conv),
                                      conversation=self.groups.name_of(path.stem) if self.groups else conv)
            for conv, scene, table in mem._chat.execute("SELECT conversation,scene,table_name FROM conversations"):
                # 表名来自内部目录且再次校验；参数和记录ID不能变成任意SQL或文件路径。
                if not re.fullmatch(r"[ugl]_[a-f0-9]{16}", table):
                    continue
                for ident, when, kind, speaker, text in mem._chat.execute('SELECT id,ts,kind,speaker,text FROM "' + table + '"'):
                    if kind == "msg" and conv in group_starts:
                        try:
                            if epoch(when) >= epoch(group_starts[conv]):
                                continue
                        except (ValueError, TypeError):
                            pass
                    yield self.record("chat:" + table + ":" + str(ident), "chat", "角色文字回复" if kind == "say" else "聊天原文",
                                      when, text, conv, speaker=speaker, people=[conv, self.person(conv)], private=self.privacy(conv),
                                      conversation=self.groups.name_of(conv[6:]) if conv.startswith("group:") and self.groups else self.person(conv))
        if "events" in sources:
            for path in sorted(mem.short_dir.glob("*.jsonl")):
                for index, row in self.lines(path):
                    if row.get("kind") in ("msg", "say", "night"):
                        continue
                    text = str(row.get("text") or "")
                    if row.get("kind") == "tool" and text.startswith(("speak_out(", "send_message(", "say(")):
                        continue
                    meta = row.get("meta") or {}
                    conv = str(meta.get("conversation") or "")
                    yield self.record("event:" + path.stem + ":" + str(index) + ":" + digest(row), "events", str(row.get("kind") or "事件"),
                                      row.get("observed_at") or row.get("ts"), text, "events:" + path.stem,
                                      speaker=meta.get("who", ""), people=[conv, meta.get("user_id", "")],
                                      private=row.get("kind") in ("think", "tool") or meta.get("sensitivity") == "private" or (bool(conv) and self.privacy(conv)))
            for path in sorted(mem.mid_dir.glob("*.jsonl")):
                for index, row in self.lines(path):
                    if row.get("kind") == "hourly":
                        continue
                    yield self.record("note:" + path.stem + ":" + str(index) + ":" + digest(row), "events", "事件笔记",
                                      row.get("observed_at") or row.get("ts"), row.get("text"), "notes:" + path.stem,
                                      people=row.get("people") or [], private=row.get("sensitivity") == "private")
        if "memory" in sources:
            with mem.long_store.lock:
                for raw in mem.long_store.db.execute("SELECT * FROM memories"):
                    row = mem.long_store._decode(raw)
                    yield self.record("memory:" + row["id"], "memory", "长期档案" if row["status"] == "active" else "已归档历史，非当前事实",
                                      row["observed_at"], row["text"], "memory:" + row["topic"], people=row["people"],
                                      private=row["sensitivity"] == "private", status=row["status"], version=row["version"])
            for path in sorted(mem.mid_dir.glob("*.jsonl")):
                for index, row in self.lines(path):
                    if row.get("kind") == "hourly":
                        yield self.record("summary:" + str(row.get("id") or digest([path.stem, index, row])), "memory", "小时整理摘要",
                                          row.get("observed_at") or row.get("ts"), row.get("text"), "notes:" + path.stem,
                                          people=row.get("people") or [], private=row.get("sensitivity") == "private")

    @staticmethod
    def public(row, size=240, query=""):
        out = {key: value for key, value in row.items() if not key.startswith("_") and key != "text"}
        text = row["text"]
        offset = max(0, text.casefold().find(query.casefold()) - 60) if query else 0
        out["text"] = ("…" if offset else "") + text[offset:offset + size]
        out["truncated"] = bool(offset or len(text) > offset + size)
        return out

    def search(self, args, resolved_who=""):
        entry = str(args.get("entry_id") or "")
        source = str(args.get("source") or "all")
        sources = {"chat", "voice", "events", "memory"} if source == "all" else {source}
        if not sources <= {"chat", "voice", "events", "memory"}:
            raise ValueError("source 只能是 all/chat/voice/events/memory")
        query, who = str(args.get("query") or "").strip(), str(args.get("who") or "").strip()
        if len(query) > 200:
            raise ValueError("query 最多200字，请缩小关键词")
        if entry:
            if any(args.get(key) for key in ("query", "who", "start", "end", "cursor")) or source != "all":
                raise ValueError("entry_id 展开只接受 before/after，不与检索筛选或游标混用")
            before, after = max(0, min(5, int(args.get("before", 2)))), max(0, min(5, int(args.get("after", 2))))
            category = {"chat":"chat","group":"chat","speech":"voice","asr":"voice","event":"events",
                        "note":"events","memory":"memory","summary":"memory"}.get(entry.split(":",1)[0])
            if category is None:
                return {"items": [], "message": "记录ID无效"}
            sources = {category}
            target = next((r for r in self.records(sources) if r and r["id"] == entry), None)
            if target is None:
                return {"items": [], "message": "记录不存在或已不在保留范围内"}
            left = heapq.nlargest(before, (r for r in self.records(sources) if r and r["_scope"] == target["_scope"] and r["_key"] < target["_key"]), key=lambda r:r["_key"])
            right = heapq.nsmallest(after, (r for r in self.records(sources) if r and r["_scope"] == target["_scope"] and r["_key"] > target["_key"]), key=lambda r:r["_key"])
            return {"entry_id": entry, "items": [self.public(r, 4000 if r["id"] == entry else 1000)
                    for r in sorted(left + [target] + right, key=lambda r:r["_key"])]}
        limit = max(1, min(50, int(args.get("limit") or 20)))
        try:
            start = epoch(args["start"]) if args.get("start") else None
            end = epoch(args["end"]) if args.get("end") else None
        except (ValueError, TypeError):
            raise ValueError("start/end 请填写本地日期或 年-月-日 时:分:秒") from None
        if start is not None and end is not None and start >= end:
            raise ValueError("end 必须晚于 start；时间范围包含 start，不包含 end")
        fingerprint = digest([query, who, resolved_who, source, start, end])
        anchor = None
        if args.get("cursor"):
            try:
                token = str(args["cursor"])
                if len(token) > 2048:
                    raise ValueError()
                cursor = json.loads(base64.urlsafe_b64decode(token.encode()))
                if cursor["filter"] != fingerprint or len(cursor["key"]) != 2:
                    raise ValueError()
                anchor = (float(cursor["key"][0]), str(cursor["key"][1]))
            except (ValueError, KeyError, TypeError, UnicodeError):
                raise ValueError("游标无效或查询条件已改变，请从第一页重新搜索") from None
        people = {s.casefold() for s in (who, resolved_who, self.person(resolved_who)) if s}
        def matches():
            for row in self.records(sources):
                if row is None or (start is not None and row["_key"][0] < start) or (end is not None and row["_key"][0] >= end):
                    continue
                if anchor and row["_key"] >= anchor:
                    continue
                if query and query.casefold() not in row["text"].casefold():
                    continue
                if people and not people.intersection(str(p).casefold() for p in row["_people"]):
                    continue
                yield row
        found = heapq.nlargest(limit + 1, matches(), key=lambda r:r["_key"])
        items, emitted = [], []
        for row in found[:limit]:
            item = self.public(row, query=query)
            if items and len(encoded(items + [item])) > 16000:
                break
            items.append(item)
            emitted.append(row)
        more = len(found) > len(emitted)
        cursor = base64.urlsafe_b64encode(encoded({"filter":fingerprint,"key":emitted[-1]["_key"]}).encode()).decode() if more and emitted else None
        return {"items":items, "has_more":more, "cursor":cursor, "order":"事件时间从新到旧；全部为本地时间",
                "skipped_invalid_records":self.invalid}
