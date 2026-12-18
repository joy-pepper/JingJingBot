"""文字发送元数据与只供模型读取的紧凑历史格式。"""
from .clock import local_time
from .context_config import clipped


class OutgoingMessage(tuple):
    """保持旧 (target, text) 队列协议，元数据随同一条队列项流转，避免错配。"""
    def __new__(cls, target, text, meta=None):
        item = super().__new__(cls, (target, text))
        item.meta = dict(meta or {})
        return item

    def __getnewargs__(self):
        return self[0], self[1], self.meta


def epoch(value):
    from datetime import datetime
    try:
        if isinstance(value, (int, float)):
            return float(value)
        return datetime.fromisoformat(str(value).replace("Z", "+00:00")).timestamp()
    except (ValueError, TypeError, OverflowError):
        return 0.0


def message_key(row):
    """源消息 ID 优先；无 ID 的旧流水仅在时间和正文确实相同的情况下去重。"""
    meta = row.get("meta") or {}
    source_id = meta.get("message_id") or row.get("id")
    if row.get("kind") == "say" and row.get("chat_id") is not None:
        return ("say", row["chat_id"])
    if source_id:
        return ("msg", str(source_id))
    return (row.get("kind", "msg"), epoch(row.get("ts")), str(row.get("text") or ""))


def chat_meaning(row, max_chars):
    """把角色的内部意图放到独立的缩进行，保持正文边界清晰。"""
    meaning = (row.get("meta") or {}).get("meaning") if row.get("kind") == "say" else ""
    if not meaning or not max_chars:
        return ""
    text = " ".join(str(meaning).splitlines())
    return "\n  ↳ 内部意图：" + clipped(text, max_chars)


def chat_line(row, *, max_chars=160, meaning_chars=80, ids=None, character="角色"):
    from .faces import render as render_faces
    meta = row.get("meta") or {}
    outgoing = row.get("kind") == "say"
    who = character if outgoing else (meta.get("who") or "对方")
    if not outgoing and meta.get("user_id") and ids:
        who += " " + ids.person_code(meta["user_id"])
    audience = meta.get("audience") or []
    if outgoing and audience:
        who += "→" + ("全群" if audience == ["all"] else ",".join(
            ids.person_code(uid) if ids else uid for uid in audience))
    text = clipped(render_faces(row.get("text") or "").replace("\n", " "), max_chars)
    stamp = local_time(row.get("ts"))
    # 本地时间保留完整日期，省略秒；排序和检索仍使用未截断的原始时间。
    if len(stamp) == 19:
        stamp = stamp[:16]
    line = "[%s] %s：%s" % (stamp, who, text)
    return line + chat_meaning(row, meaning_chars)


def group_message(row, view, gid):
    uid = row.get("member") or ""
    records = view.records(uid, gid)
    name = records[0].get("nickname") if records else ""
    return dict(kind="msg", ts=row.get("ts"), text=row.get("text") or "", meta={
        "user_id": uid, "who": name or row.get("name") or "群友", "message_id": str(row.get("id") or "")})


def mention_history(memory, groups, gid, trigger, limits, existing, view, blocked=None):
    """从有界本群流水补用户发言，从 SQLite 受众索引补回复；两个来源共用一个输出预算。"""
    if not trigger or not groups or not limits["max_total_chars"]:
        return ""
    users = list(dict.fromkeys(trigger.get("users") or []))[:3]
    users = [uid for uid in users if not (blocked and blocked(uid))]
    before = epoch(trigger.get("before"))
    if not users or not before:
        return ""
    from .groups import MAX_KEEP
    excluded = {message_key(row) for row in existing}
    excluded.update(("msg", str(value)) for value in trigger.get("message_ids") or [])
    incoming = []
    for raw in groups.messages(gid, limit=MAX_KEEP):
        if raw.get("member") not in users or not 0 < epoch(raw.get("ts")) < before:
            continue
        row = group_message(raw, view, gid)
        if message_key(row) not in excluded:
            incoming.append(row)
    # 多人同时 @ 时轮流分配用户历史名额，避免一个人的密集发言挤掉其余人的全部历史。
    selected, seen = [], set()
    pools = [[row for row in reversed(incoming) if row["meta"]["user_id"] == uid] for uid in users]
    for index in range(min(limits["user_messages"], max((len(pool) for pool in pools), default=0))):
        for pool in pools:
            if len(selected) >= limits["user_messages"]:
                break
            if index < len(pool) and message_key(pool[index]) not in seen:
                selected.append(pool[index])
                seen.add(message_key(pool[index]))
    replies = memory.directed_replies("group:" + gid, users, trigger["before"], limits["role_replies"],
                                     [row["chat_id"] for row in existing if row.get("chat_id") is not None])
    rows = sorted(selected + replies, key=lambda row: epoch(row.get("ts")))
    if not rows:
        return ""
    subjects = []
    for uid in users:
        records = view.records(uid, gid)
        subjects.append(view.label(records[0] if records else {"user_id": uid}))
    header = "【本群相关历史｜%s】" % "、".join(subjects)
    lines = [chat_line(row, max_chars=limits["max_chars"], meaning_chars=limits["meaning_chars"],
                       ids=view.ids, character=view.character) for row in rows]
    # 按完整消息裁剪，正文与附属的内部意图一起保留或移除。
    omitted = False
    while lines and len(header) + 1 + len("\n".join(lines)) + (10 if omitted else 0) > limits["max_total_chars"]:
        lines.pop(0)
        omitted = True
    return header + ("\n（较早记录已省略）" if omitted else "") + "\n" + "\n".join(lines) if lines else ""
