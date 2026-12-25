# -*- coding: utf-8 -*-
"""执行器视角的上下文：角色卡 + 人工记忆 + 三层记忆 + 情境。"""
from __future__ import annotations

from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional

from .clock import format_time, human, phase as sleep_phase, sleep_mode
from .session_context import timestamp
from .prompt_store import get_store
from .message_policy import is_user_blocked
from .session_context import prompt_snapshot, context_start
from .context_config import for_config, clipped
from .buffs import prompt_messages as buff_prompt_messages

TIME_GUIDANCE = get_store().render("time.md")
from .config import WorldConfig
from .memory import Memory
from .room import Room
from .persona import UNKNOWN_NAME
from .state import Relationships, State
from .relationship_view import RelationshipView
from .chat import chat_line, chat_meaning, group_message, mention_history


def long_memory_block(cfg, memory, display, *, snapshot=None, public_only=False):
    """人工记忆始终保留；关联项与普通项共享长期记忆名额，不向历史追加副本。"""
    from .clock import local_time
    limit = display["long_memory"]["limit"]
    related_limit = min(limit, display["related_memory"]["limit"])
    related, seen = [], set()
    for old in (snapshot or {}).get("items", []):
        row = memory.long_store.get(old["id"])
        if row and row["version"] == old["version"] and row["status"] == "active" and not (public_only and row["sensitivity"] == "private") and row["id"] not in seen:
            related.append(row)
            seen.add(row["id"])
        if len(related) >= related_limit:
            break
    if related_limit == 0:
        related, seen = [], set()
    # 从完整允许集合选普通项，不能先截取再过滤，导致私密项挤掉可见档案。
    rows = memory.long_store.active(limit=limit+len(related), public_only=True) if public_only else memory.long_events(limit=limit+len(related))
    stable = [row for row in rows if row["id"] not in seen and not (public_only and row["sensitivity"] == "private")][:max(0, limit-len(related))]
    lines = [memory.injected()] if memory.injected() else []
    for row in stable:
        date = (row.get("date") or row.get("ts") or "")[:10]
        head = ([date[5:]] if date else []) + (["/".join(str(p) for p in row["people"][:2])] if row.get("people") else [])
        prefix = "[%s] " % " ".join(head) if head else ""
        lines.append("- %s%s%s" % (prefix, clipped(row.get("text", ""), display["long_memory"]["max_chars"]), "（私下）" if row.get("sensitivity") == "private" else ""))
    block = "【长期记忆】\n" + ("\n".join(lines) if lines else "（本轮名额用于下列关联记忆）" if related else "（还没什么印象深的事）")
    if related:
        maximum = display["related_memory"]["max_chars"]
        ordinary = display["long_memory"]["max_chars"]
        if ordinary:
            maximum = min(maximum, ordinary) if maximum else ordinary
        items = ["- [事件时间：%s；人物：%s]%s %s" % (local_time(r["observed_at"]),
                   "/".join(str(p) for p in r.get("people", [])[:3]) or "未注明",
                   "（私下）" if r["sensitivity"] == "private" else "", clipped(r["text"], maximum)) for r in related]
        block += "\n" + get_store(cfg).render("memory/related.md", retrieved_at=snapshot.get("retrieved_at") or "未知", items="\n".join(items))
    return block


def apply_related_memory(rows, cfg, memory, settings, snapshot, ctx, *, allow_append=False):
    """替换构建器标记的完整区块；自定义提示词可由显式 Session 策略选择追加受预算约束的区块。"""
    public_only = ctx.get("scene") == "group" or str(ctx.get("conversation") or "").startswith("group:")
    block = long_memory_block(cfg, memory, settings["prompt"], snapshot=snapshot, public_only=public_only)
    result, replaced = [], False
    for original in rows:
        row = dict(original)
        old = row.get("_long_memory_block")
        if old and row.get("role") == "system" and str(row.get("content", "")).count(old) == 1:
            if not replaced:
                row["content"] = row["content"].replace(old, block, 1)
                row["_long_memory_block"] = block
                replaced = True
            else:
                # 兼容旧自定义 factory 同时携带初始与最新快照的情况，只保留一个管理区块。
                row["content"] = row["content"].replace(old, "", 1)
                row.pop("_long_memory_block", None)
        result.append(row)
    if not replaced and allow_append:
        result.append({"role":"system", "content":block, "_long_memory_block":block})
    return result

_FACE_CACHE = {}


def message_delivery_prompt(cfg, target="", validate_target=None):
    """只描述当前执行能力，不把身份、历史会话或管理员推断为文字发送地址。"""
    from .transport import AddressError
    status, detail = "未设置", "无"
    if target:
        status, detail = "已设置", str(target)
        if validate_target is not None:
            try:
                validate_target(target)
            except AddressError as exc:
                status, detail = "不可用", "%s（%s）" % (target, exc)
    return get_store(cfg).render("messaging.md", target_status=status, target_detail=detail)


def speech_output_messages(cfg, speech):
    reason = speech.unavailable_reason()
    if not reason:
        return []
    return [{"role": "system", "_prompt_section": "speech_output",
             "content": get_store(cfg).render("speech_unavailable.md", reason=reason)}]


class PromptMessages(list):
    """提示词重建配方随请求交给 Session，历史消息不参与重建。"""
    def __init__(self, messages, recipe):
        super().__init__(messages)
        self.recipe = recipe
        self.updated_at = timestamp(recipe["now"])

    def refresh(self, world):
        recipe = dict(self.recipe)
        for key in ("cfg", "persona", "state", "relations", "memory", "room", "groups", "ids"):
            recipe[key] = getattr(world, key)
        recipe.update(now=datetime.now().astimezone(), preview=True,
                      mod_status=world.mod_status_lines())
        recipe["wake_count"] = int((world.state.data.get("counters") or {}).get("sleep_wakes", 0))
        # 输入已经进入带时间戳的上下文；这里只保留原场景的交互规则。
        if recipe.get("incoming") is not None:
            recipe["incoming"] = ""
        # 静态附加指令原样保留；动态模组片段须通过 callable 在恢复时重新生成。
        fresh = build_messages(**recipe)
        return PromptMessages([m for m in fresh if m["role"] == "system"], fresh.recipe)


def face_names(cfg) -> list:
    import json
    path = Path(cfg.image_dir) / "avatar" / "faces.json"
    try:
        stamp = path.stat().st_mtime
    except OSError:
        return ["normal"]
    cached = _FACE_CACHE.get("names")
    if cached and cached[0] == stamp:
        return cached[1]
    try:
        names = list(json.loads(path.read_text(encoding="utf-8")).keys())
    except (OSError, ValueError):
        names = ["normal"]
    _FACE_CACHE["names"] = (stamp, names)
    return names






def _grade_line(persona: Dict[str, Any]) -> List[str]:
    grade = str(persona.get("grade") or "").strip()
    if grade and any(word in grade for word in ("年级", "高", "初", "小学", "大学", "班")):
        return ["年级：%s" % grade]
    return []


def _persona_list(values):
    """忽略列表里的空白项，避免只有标签或标点的设定。"""
    texts = (str(item).strip() for item in values or () if item is not None)
    return [text for text in texts if text]


def _persona_text(label: str, raw: Any, *, always_list=False) -> str:
    """背景和说话方式共用排版，文本列表逐条展示，不泄露 Python 列表表示。"""
    prefix = label + "："
    if isinstance(raw, (list, tuple)):
        lines = _persona_list(raw)
        if not lines:
            return ""
        if len(lines) == 1 and not always_list:
            return prefix + lines[0]
        return prefix + "\n" + "\n".join(
            "- " + (line.replace("\n", "\n  ") if always_list else line) for line in lines)
    text = "" if raw is None else str(raw).strip()
    return prefix + text if text else ""


def format_persona_traits(persona):
    """性格条目保持 Markdown 列表和多行结构，单条也不再拼成旁白句子。"""
    return _persona_text("性格", persona.get("traits") or [], always_list=True)


def _persona_relationship(persona: Dict[str, Any]) -> str:
    style = persona.get("relationship_style") or {}
    trust = persona.get("trust") or {}
    bits = []
    for label, values, separator in (
        ("跟人相处", style.get("notes"), "；"),
        ("会让我更信他", trust.get("gain"), "、"),
        ("会让我掉信任", trust.get("loss"), "、"),
        ("不算数", trust.get("neutral"), "、"),
    ):
        text = separator.join(_persona_list(values))
        if text:
            bits.append("%s：%s。" % (label, text))
    return "".join(bits)


def _fmt_chat(rows, max_chars=120, meaning_chars=80, ids=None, character="角色") -> str:
    if not rows:
        return "（这是角色和对方第一次说话）"
    return "\n".join(chat_line(row, max_chars=max_chars, meaning_chars=meaning_chars,
                                ids=ids, character=character) for row in rows)


def _fmt_short(items: List[Dict[str, Any]], limit: int = 18, max_chars=80) -> str:
    if not items or limit <= 0:
        return "（刚刚没什么）"
    lines = []
    for item in items[-limit:]:
        stamp = format_time(item.get("ts"))
        kind = item.get("kind")
        from .faces import render as render_faces
        text = render_faces(item.get("text") or "").replace("\n", " ")[:max_chars or None]
        meta = item.get("meta") or {}
        if kind == "msg":
            who = meta.get("who") or "有人"
            lines.append("%s %s说：%s" % (stamp, who, text))
        elif kind == "say":
            via = meta.get("via") or ""
            if via == "send_message" or (meta.get("target") and not via):
                name = meta.get("target_name") or "对方"
                lines.append("%s 角色发消息 → %s：%s" % (stamp, name, text))
            else:
                lines.append("%s 角色说过：%s" % (stamp, text))
        elif kind == "tool":
            # speak_out / send_message 已经由 say 行表达，不再重复
            if text.startswith(("speak_out(", "send_message(", "say(")):
                continue
            lines.append("%s （%s）" % (stamp, text))
        elif kind == "think":
            lines.append("%s 角色心里：%s" % (stamp, text))
    return "\n".join(lines) if lines else "（刚刚没什么）"


def _fmt_mid(items: List[Dict[str, Any]], max_chars=0) -> str:
    if not items:
        return "（还没记什么）"
    return "\n".join(
        "- [%s] [%d] %s%s" % (
            format_time(item.get("ts")), item.get("weight", 50), clipped(item.get("text", ""), max_chars),
            "（私下）" if item.get("sensitivity") == "private" else "")
        for item in items)


def _fmt_long(items: List[Dict[str, Any]]) -> str:
    if not items:
        return "（还没什么长期记忆）"
    return "\n".join("- %s" % item.get("text", "") for item in items)


def _character_prompt_parts(cfg, persona, state, relations, now, ids=None, rounds=1, wake_count=0):
    """正式会话与群跟进共用核心人设、行为及睡眠状态，避免维护两套身份。"""
    prompts = get_store(cfg)
    # 睡眠是角色的全局状态，各场景和恢复路径共用同一份当前判断。
    mode = sleep_mode(cfg, state)
    current_sleep = sleep_phase(now, cfg.sleep_start, cfg.sleep_end, mode=mode)
    if mode == "off":
        sleep_status = "关闭：角色不需要睡眠"
    elif mode == "on":
        sleep_status = "开启：角色当前正在睡眠"
    else:
        sleep_status = "自动：角色会在%02d:00-%02d:00时间段内睡觉，当前%s" % (
            cfg.sleep_start, cfg.sleep_end, "正在睡觉" if current_sleep == "sleep" else "没有睡觉")
    sleep_guidance = ""
    if current_sleep == "sleep":
        sleep_guidance = prompts.render("scenes/sleep.md", wake_count=wake_count)
    elif current_sleep == "presleep":
        sleep_guidance = prompts.render("scenes/presleep.md", sleep_start=cfg.sleep_start)

    owner_rel = relations.get(relations.owner) if relations.owner else {}
    owner_name = (owner_rel or {}).get("nickname") or "未设置"
    owner_code = ids.person_code(relations.owner) if (ids and relations.owner) else ""
    admin_line = "当前管理员身份：%s%s" % (
        owner_name, (" [%s]" % owner_code) if owner_code else "")
    grade_lines = _grade_line(persona)
    # 旧卡曾把身份记在 grade。明确填写 identity（包括留空）时以该字段为准。
    identity = persona.get("identity", None if grade_lines else persona.get("grade"))
    boundaries = "、".join(_persona_list(persona.get("boundaries")))
    parts = [
        prompts.render("model.md", admin_line=admin_line),
        "【人设】",
        "名字：%s" % (persona.get("name") or UNKNOWN_NAME),
        _persona_text("年龄", persona.get("age")),
        _persona_text("身份", identity),
        *grade_lines,
        format_persona_traits(persona),
        _persona_text("说话方式", persona.get("speech_style")),
        _persona_text("背景", persona.get("background")),
        "底线：%s。" % boundaries if boundaries else "",
        _persona_relationship(persona),
        prompts.render("core.md", rounds=rounds, sleep_status=sleep_status,
                       sleep_guidance=sleep_guidance),
        persona.get("_behavior", ""),
    ]

    return [part for part in parts if part]


def build_group_followup_messages(world, gid, new_rows, conversation, now=None):
    """只读判断会话：共享核心人设，附带有界的群流水和实际已发送回复。"""
    now = now or datetime.now().astimezone()
    settings = for_config(world.cfg, "group_followup")
    display = settings["prompt"]
    new_rows = [row for row in new_rows if not is_user_blocked(world, row.get("member") or "")]
    parts = _character_prompt_parts(world.cfg, world.persona, world.state, world.relations, now, world.ids, settings["max_rounds"])
    parts.append(world.persona.get("_interaction", ""))
    prompts = get_store(world.cfg)
    parts.append(prompts.render("scenes/group_chat.md", group_name=world.groups.name_of(gid) or "当前群"))
    # 复用群聊动态模组入口，每次判断都重新读取自身账号、直播状态等信息。
    parts.extend(str(section)[:2000] for section in world.mod_prompt_sections("group")[:8])
    parts.append(prompts.render("scenes/group_followup.md"))
    parts.append(prompts.render("chat_history.md"))
    view = RelationshipView(world.relations, world.ids, world.groups, world.cfg, world.display_name())

    def epoch(value):
        try:
            return datetime.fromisoformat(str(value).replace("Z", "+00:00")).timestamp()
        except (ValueError, TypeError, OverflowError):
            return 0.0

    fresh = {(row.get("id"), row.get("member"), row.get("ts")) for row in new_rows}
    rows = world.groups.messages(gid, limit=max(40, display["group_chat"]["limit"]))
    keys = {(row.get("id"), row.get("member"), row.get("ts")) for row in rows}
    rows += [row for row in new_rows if (row.get("id"), row.get("member"), row.get("ts")) not in keys]
    context = []
    for row in rows:
        member = row.get("member") or ""
        if is_user_blocked(world, member):
            continue
        records = view.records(member, gid)
        rel = records[0] if records else {}
        label = (rel.get("nickname") or row.get("name") or "群友")
        label += " " + world.ids.person_code(member) if member else ""
        key = (row.get("id"), member, row.get("ts"))
        tag = "新消息" if key in fresh else "此前群消息"
        tag += "，已@角色" if row.get("mention") else "，未@角色"
        context.append((epoch(row.get("ts")), row, label, tag))
    context = context[-display["group_chat"]["limit"]:] if display["group_chat"]["limit"] else []
    spoken = world.memory.chat_log(conversation, limit=display["own_replies"]["limit"], kind="say") if display["own_replies"]["limit"] else []
    for row in spoken:
        context.append((epoch(row.get("ts")), row, "角色本人（%s，已发送）" % world.display_name(), "角色发言"))
    context.sort(key=lambda item: item[0])
    lines = []
    for at, row, label, tag in context:
        stamp = datetime.fromtimestamp(at).astimezone().strftime("%Y-%m-%d %H:%M:%S") if at else "时间未知"
        text = str(row.get("text") or "")
        maximum = display["own_replies" if tag == "角色发言" else "group_chat"]["max_chars"]
        text = clipped(text, maximum)
        if tag == "角色发言":
            text += chat_meaning(row, display["chat"]["meaning_chars"])
        message_id = "；消息ID=" + str(row["id"]) if row.get("id") else ""
        lines.append("[%s][%s%s] %s：%s" % (stamp, tag, message_id, label, text))
    began = datetime.fromtimestamp(context[0][0]).astimezone() if context and context[0][0] else now
    speaker = ""
    if new_rows:
        last = new_rows[-1]
        records = view.records(last.get("member") or "", gid)
        rel = records[0] if records else {"user_id": last.get("member") or "", "nickname": last.get("name") or "群友"}
        speaker = "\n【最后发言者】" + view.label(rel)
        # 只提供本次新消息发送者的简短关系依据；最多五人，不扩成完整关系查询。
        members = list(dict.fromkeys(row.get("member") for row in reversed(new_rows) if row.get("member")))
        summaries = [view.summary(row, tags=2, notes=1) for uid in members[:5] for row in view.records(uid, gid)]
        if summaries:
            parts += ["### 本次新消息发言者关系摘要", "\n\n".join(summaries), view.guidance()]
        if len(members) > 5:
            parts.append("另有 %d 位新消息发言者未注入关系摘要。" % (len(members)-5))
    system = prompt_snapshot(world.mod_prompt_prefixes("group_followup") +
                             [{"role": "system", "content": "\n".join(parts)}] +
                             buff_prompt_messages(world.cfg, world.state, now), timestamp(now), "群跟进判断")
    return system + [context_start(timestamp(began)), {
        "role": "user", "content": "【当前群聊上下文】\n" + "\n".join(lines) + speaker +
        "\n【本次待判断的新消息数量】%d；只判断是否需要继续发言。" % len(new_rows)}]


def build_messages(
    cfg: WorldConfig,
    persona: Dict[str, Any],
    state: State,
    relations: Relationships,
    memory: Memory,
    room: Room,
    now: datetime,
    scene: str = "c2c",
    contact_id: str = "",
    nickname: str = "",
    incoming: Optional[str] = None,
    incoming_count: int = 0,
    noisy: str = "",
    defer: Optional[str] = None,
    rounds: Optional[int] = None,
    conversation: str = "",
    groups=None,
    ids=None,
    extra_sections=None,
    phase: str = "awake",
    wake_count: int = 0,
    preview: bool = False,
    mod_status: Optional[List[str]] = None,
    context_scene: Optional[str] = None,
    contact_ids: Optional[List[str]] = None,
    group_trigger: Optional[Dict[str, Any]] = None,
) -> List[Dict[str, str]]:
    recipe = locals().copy()
    prompts = get_store(cfg)
    policy = for_config(cfg, context_scene or scene)
    display = policy["prompt"]
    view = RelationshipView(relations, ids, groups, cfg, persona.get("name") or "当前模拟角色")
    rounds = policy["max_rounds"] if rounds is None else rounds
    activity = state.data.get("activity", {})
    counters = state.data.get("counters", {})
    parts = _character_prompt_parts(cfg, persona, state, relations, now, ids, rounds, wake_count)
    parts.extend([prompts.render("memory/recording.md"), "", prompts.render("room.md"), ""])

    if scene in ("c2c", "group", "resume", "defer", "dialogue"):
        parts.append(persona.get("_interaction", ""))

    names = face_names(cfg)
    if names:
        shown = names[:20]
        line = "【表情】" + "、".join(shown)
        if len(names) > 20:
            line += "（共 %d 个，只列前 20 个）" % len(names)
        parts.append(line)

    if callable(extra_sections):
        extra_sections = extra_sections()
    if extra_sections:
        parts.extend(str(s) for s in extra_sections if s)
    parts.append("【现在】%s" % human(now))
    parts.append(prompts.render("time.md"))
    parts.append("【状态】%s" % state.mood_line())
    parts.append("【手上】%s" % (activity.get("busy_note") or "发呆"))

    tasks = memory.open_tasks()
    if tasks:
        lines = []
        for task in tasks[:4]:
            age = memory.task_age_hours(task)
            status = task.get("status", "")
            if status == "paused" and age >= 2:
                note = "，放了 %.0f 小时，可能不用等了" % age
            elif status == "doing":
                note = "，进行 %.0f 小时" % age
            else:
                note = ""
            lines.append("%s（%s%s）" % (task.get("title", ""), status, note))
        parts.append("【没做完的事】" + "；".join(lines)
                     + "。（等太久或已经做完的，自己 update_task 关掉或标 expired，别一直挂着）")

    parts.append(room.index_text())
    from . import mailbox as mailbox_mod
    new_mail = [] if preview else mailbox_mod.take_pending(room, state, 3)
    if new_mail:
        parts.append("【邮箱】刚到的：\n" + "\n".join(new_mail))
    memory_block = long_memory_block(cfg, memory, display, public_only=scene == "group" or conversation.startswith("group:"))
    parts.append(memory_block)
    hot = [i for i in memory.mid_hot(limit=display["mid_memory"]["limit"]) if i.get("kind") != "hourly"] if display["mid_memory"]["limit"] else []
    parts.append("【还记得】\n" + _fmt_mid(hot, display["mid_memory"]["max_chars"]))
    hourly = [i for i in memory.mid_hot(limit=max(80, display["hourly_summary"]["limit"])) if i.get("kind") == "hourly"] if display["hourly_summary"]["limit"] else []
    if hourly:
        parts.append("【上一小时】\n" + "\n".join(
            "- [%s] %s%s" % (format_time(i.get("ts")), "[private] " if i.get("sensitivity") == "private" else "",
                        clipped(i.get("text", ""), display["hourly_summary"]["max_chars"])) for i in hourly[:display["hourly_summary"]["limit"]]))
    recent_chat = []
    if conversation:
        recent_chat = memory.chat_log(conversation, limit=display["chat"]["limit"]) if display["chat"]["limit"] else []
        parts.append("【最近的对话】\n" + _fmt_chat(recent_chat, display["chat"]["max_chars"],
                     display["chat"]["meaning_chars"], ids=ids, character=view.character))
        parts.append(prompts.render("chat_history.md"))
        parts.append("（上面这些不够用的话，可以调 read_messages 翻更早的。）")
        # 实际说出口的话是跨会话共享的经历；文字聊天仍只从各自会话历史读取。
        parts.append("【最近】\n" + _fmt_short(
            [r for r in memory.recent(hours=display["events"]["hours"], limit=max(40, display["events"]["limit"]))
             if r.get("kind") not in ("msg", "say") or
             (r.get("kind") == "say" and (r.get("meta") or {}).get("via") == "speak_out")], display["events"]["limit"], display["events"]["max_chars"]))
    else:
        parts.append("【最近】\n" + _fmt_short(memory.recent(hours=display["events"]["hours"], limit=max(40, display["events"]["limit"])), display["events"]["limit"], display["events"]["max_chars"]))

    def group_name(row, gid=""):
        records = view.records(row.get("member") or "", gid)
        rel = records[0] if len(records) == 1 else None
        if rel and rel.get("nickname"):
            code = ids.person_code(row["member"]) if ids else ""
            return rel["nickname"] + ((" " + code) if code else "")
        return row.get("name") or "有人"

    if scene == "group":
        gid = (conversation or "").replace("group:", "")
        visible_group = groups.messages(gid, limit=display["group_chat"]["limit"]) if groups and display["group_chat"]["limit"] else []
        history = mention_history(memory, groups, gid, group_trigger, display["mention_history"],
                                  recent_chat + [group_message(row, view, gid) for row in visible_group],
                                  view, blocked=relations.blocked)
        if history:
            parts.append(history)
        gname = groups.name_of(gid) if groups else gid[:8]
        gcode = ids.group_code(gid) if ids else ""
        parts.append(prompts.render("scenes/group_chat.md", group_name=gname))
        item = (groups.get(gid) if groups else None) or {}
        members = item.get("members") or {}
        head = "【这个群】%s%s（%d 人" % (gname, (" " + gcode) if gcode else "", len(members))
        tags = (item.get("tags") or [])[:4]
        head += ("，标签：" + "、".join(tags)) if tags else ""
        head += "）"
        parts.append(head)
        notes = (item.get("notes") or [])[-2:]
        if notes:
            parts.append("  印象：" + "；".join(n[:50] for n in notes))
        # 结构化参与者由消息批次传入，不从聊天正文猜测身份；恢复时保存在提示词构建配方中。
        speakers = list(dict.fromkeys(([contact_id] if contact_id else []) + list(contact_ids or [])))
        shown_speakers = set(speakers[:5])
        relationship_parts = []
        for uid in speakers[:5]:
            records = view.records(uid, gid)
            if records:
                relationship_parts.extend(view.summary(row) for row in records)
            else:
                relationship_parts.append("- %s；当前群尚无关系资料。" % view.label({"user_id": uid, "nickname": nickname if uid == contact_id else ""}))
        if relationship_parts:
            parts += ["### 本次发言用户资料", "\n\n".join(relationship_parts)]
            if len(speakers) > 5:
                parts.append("另有 %d 位本次发言用户未注入关系摘要。" % (len(speakers)-5))
        if groups:
            seen = []
            for row in reversed(groups.messages(gid, limit=20)):
                member = row.get("member") or ""
                if member and member not in seen and not relations.blocked(member):
                    seen.append(member)
            seen = seen[:5]
            if seen:
                bits = []
                for member in seen:
                    records = view.records(member, gid)
                    rel = records[0] if records else {"user_id": member}
                    if member in shown_speakers:
                        bits.append("- %s，详见本次发言用户资料。" % view.label(rel))
                    elif records:
                        bits.append(view.summary(rel, tags=2, notes=0))
                    else:
                        bits.append("- %s；当前群尚无关系资料。" % view.label(rel))
                parts += ["### 近期发言者", "\n\n".join(bits)]
            if relationship_parts or seen:
                parts.append(view.guidance())
            parts.append("【群里的最近消息】\n" + (groups.format(gid, limit=display["group_chat"]["limit"],
                name_of=lambda row: group_name(row, gid), max_chars=display["group_chat"]["max_chars"]) if display["group_chat"]["limit"] else "（未注入）"))
        elif relationship_parts:
            parts.append(view.guidance())
    elif contact_id:
        if scene == "c2c":
            parts.append(prompts.render("scenes/private_chat.md"))
        records = view.records(contact_id)
        parts.append("### 当前交互用户资料")
        if records:
            if len(records) > 1:
                parts.append("同一用户的各群资料分开展示，不合并视为全局关系。")
            parts.extend(view.summary(row, tags=6, notes=4, note_chars=40, events=3) for row in records[:3])
            if len(records) > 3:
                parts.append("另有 %d 份群资料未显示。" % (len(records)-3))
            parts.append(view.guidance())
        else:
            parts.append("- %s；尚无关系资料。" % view.label({"user_id": contact_id, "nickname": nickname}))

    # 未读：静音中的私聊 + 有未读的群
    unread_lines = []
    for rel in relations.items:
        if not relations.muted(rel.get("user_id", "")):
            continue
        since = rel.get("last_read_at") or ""
        rows = [r for r in memory.chat_log(rel.get("user_id", ""), limit=50)
                if not since or (r.get("ts") or "") > since]
        if rows:
            unread_lines.append("%s（静音中，未读 %d 条）：%s" % (
                rel.get("nickname") or "有人", len(rows),
                (rows[-1].get("text") or "")[:40]))
    if groups is not None:
        for gid in list(groups.data.keys()):
            rows = groups.unread(gid, limit=50)
            if not rows:
                continue
            tag = "静音中" if groups.muted(gid) else "未 @ 角色"
            from .faces import render as render_faces
            preview = "；".join("%s：%s" % (group_name(r, gid),
                                           render_faces(r.get("text") or "")[:24])
                               for r in rows[-3:])
            unread_lines.append("group:%s（%s，未读 %d 条）：%s" % (
                groups.name_of(gid), tag, len(rows), preview))
    if unread_lines:
        parts.append("【未读】\n" + "\n".join(unread_lines))

    contacts = [item for item in relations.items if item.get("nickname")]
    if contacts:
        parts.append("【认识的人】" + "、".join(
            "%s%s（%d/%d）" % (item["nickname"],
                              (" " + ids.person_code(item["user_id"])) if ids else "",
                              item.get("closeness", 0), item.get("trust", 0))
            for item in contacts[:8]))

    if incoming is not None:
        parts.append(prompts.render("scenes/incoming.md"))
    elif defer:
        parts.append(prompts.render("scenes/defer.md", note=defer))
    else:
        parts.append(prompts.render("scenes/tick.md" if scene in ("", "tick") else "scenes/event.md"))

    if incoming is None and not defer:
        parts.append("今天已经主动找人说话 %d 次（上限 %d）。回复别人的消息不占这个额度。" % (
            counters.get("proactive_today", 0), cfg.proactive_daily_max))

    if mod_status:
        status = [str(s).strip()[:220] for s in mod_status if str(s).strip()][:5]
        if status:
            parts.append("【插件状态】\n" + "\n".join("- " + s for s in status))

    system = "\n".join(parts)

    if incoming is not None:
        user = "【收到的话】\n" + incoming
        if noisy:
            user += "\n（%s）" % noisy
    elif defer:
        user = "（时间到了）"
    else:
        user = "（一个人待着）"

    return PromptMessages([
        {"role": "system", "content": system, "_long_memory_block": memory_block},
        *buff_prompt_messages(cfg, state, now),
        {"role": "user", "content": user},
    ], recipe)
