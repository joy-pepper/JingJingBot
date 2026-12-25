# -*- coding: utf-8 -*-
"""生成当前 prompt 快照，供 /prompts 页面查看（不触发模型、不消费邮箱）。"""
from __future__ import annotations

import json
from datetime import datetime
from typing import Any, Dict, List

from .prompt import build_messages, message_delivery_prompt, speech_output_messages, build_group_followup_messages
from .prompt_store import get_store
from .session_context import prompt_snapshot, timestamp
from .voice_config import load as load_voice_config


def _owner(world) -> tuple:
    uid = world.relations.owner or ""
    if not uid and world.relations.items:
        uid = world.relations.items[0].get("user_id") or ""
    rel = world.relations.get(uid) or {} if uid else {}
    return uid, (rel.get("nickname") or "对方")


def _first_group(world) -> str:
    data = getattr(world.groups, "data", {}) or {}
    return next(iter(data), "")


def sections(world) -> List[Dict[str, Any]]:
    cfg = world.cfg
    now = datetime.now().astimezone()
    uid, name = _owner(world)
    gid = _first_group(world)
    out = []

    def with_session(name, text):
        return prompt_snapshot([{"role": "system", "content": text},
                                {"role": "system", "content": message_delivery_prompt(cfg)}], timestamp(now), name)[0]["content"]

    def sys_of(session_name: str = "", reply_target: str = "", **kwargs) -> str:
        msgs = build_messages(cfg, world.persona, world.state, world.relations,
                              world.memory, world.room, now, ids=world.ids,
                              groups=world.groups, preview=True,
                              mod_status=world.mod_status_lines(), **kwargs)
        system = world.mod_prompt_prefixes(kwargs.get("scene", ""))
        system.extend(m for m in msgs if m.get("role") == "system")
        system.append({"role": "system", "content": message_delivery_prompt(
            cfg, reply_target, getattr(world, "validate_target", None))})
        system.extend(speech_output_messages(cfg, world.speech))
        return prompt_snapshot(system, msgs.updated_at, session_name)[0]["content"]

    out.append({"key": "core", "label": "核心前缀（所有 job 共用的通用部分）",
                "text": sys_of("core", scene="", contact_id="", incoming=None,
                               extra_sections=world.mod_prompt_sections(""))})

    out.append({"key": "c2c", "label": "私聊 job（c2c）",
                "text": sys_of("c2c", scene="c2c", contact_id=uid, nickname=name,
                               reply_target=(world.state.data.get("reply_routes") or {}).get(uid, uid),
                               conversation=uid, incoming="（预览消息）",
                               extra_sections=world.mod_prompt_sections("c2c"))})

    out.append({"key": "group", "label": "群聊 job（group）",
                "text": sys_of("group", scene="group", contact_id=uid, nickname=name,
                               reply_target=(world.state.data.get("reply_routes") or {}).get("group:" + gid, "") if gid else "",
                               conversation="group:" + gid,
                               incoming="（预览：@了你）",
                               extra_sections=world.mod_prompt_sections("group"))})

    # 与语音执行入口使用同一场景及附加模板；预览不启动通话、不消费输入。
    call = getattr(getattr(world, "voice", None), "call", None)
    active_call = call is not None and not call.closed
    voice_cfg = call.settings if active_call else load_voice_config()
    voice_uid = call.user_id if active_call else voice_cfg["user_id"] or uid
    voice_person = world.relations.get(voice_uid) or {}
    voice_name = call.nickname if active_call else voice_person.get("nickname") or name
    voice_conv = getattr(call.session, "conv", "") if active_call else ""
    out.append({"key": "dialogue", "label": "语音对话 Session（dialogue）",
                "text": sys_of("dialogue", scene="dialogue", contact_id=voice_uid, nickname=voice_name,
                               conversation=voice_conv or "voice:preview", incoming="（预览：用户语音转写）",
                               extra_sections=world.mod_prompt_sections("dialogue") +
                               [get_store(cfg).render("scenes/dialogue.md")])})


    out.append({"key": "tick", "label": "定时自省 job（tick）",
                "text": sys_of("tick", scene="tick", contact_id="", conversation="",
                               incoming=None,
                               extra_sections=world.mod_prompt_sections("tick"))})

    # 注册场景的通用预览使用同一顶部入口，避免执行可能有副作用的任务 builder。
    for scene in world.mods.prompt_scenes():
        if scene in {row["key"] for row in out} or scene in {"effect", "group_followup", "hourly", "nightly", "memory_review"}:
            continue
        out.append({"key": scene, "label": f"模组场景（{scene}）",
                    "text": sys_of(scene, scene=scene, incoming="（预览：模组任务）",
                                   extra_sections=world.mod_prompt_sections(scene))})

    out.append({"key": "nightly", "label": "0 点整理 job（nightly）",
                "text": with_session("nightly", get_store(cfg).render("memory/nightly.md") + "\n\n" + get_store(cfg).render("memory/changes.md"))})

    out.append({"key": "hourly", "label": "整点整理 job（hourly）",
                "text": with_session("hourly", get_store(cfg).render("memory/hourly.md") + "\n\n" + get_store(cfg).render("memory/changes.md"))})

    out.append({"key": "memory_review", "label": "旧档案轮换复核（禁止新增）",
                "text": get_store(cfg).render("memory/review.md")})

    out.append({"key": "effect", "label": "物品使用 job（effect）",
                "text": sys_of("effect", scene="effect", incoming="执行这个效果。",
                               extra_sections=world.mod_prompt_sections("effect") + [world.effect_prompt(
                                   "鲸鲸心情 +10，并生成一碗米饭", "测试物品", "测试物品/说明.item")])})
    followup_limit = world.execution_settings("group_followup")["prompt"]["group_chat"]["limit"]
    followup = build_group_followup_messages(world, gid, world.groups.since_reply(gid, limit=max(1, followup_limit)) if gid else [],
                                           "group:" + gid, now=now)
    out.append({"key": "group_followup", "label": "群跟进只读判断（含核心人设与近期上下文）",
                "text": "\n\n".join(row["content"] for row in followup)})
    sources = list(get_store(cfg).sources.values()) + list(world.persona.get("_sources", []))
    from .context_config import PATH, resolve
    scenes = set(world.context_settings.get("scenes", {})) | {"c2c", "group", "tick", "group_followup", "dialogue"}
    out.append({"key": "context_settings", "label": "上下文最终配置与参数来源",
                "sources": [str(PATH)], "text": json.dumps({
                    "scenes": {name: resolve(world.context_settings, name) for name in sorted(scenes)},
                    "last_requests": world.context_effective}, ensure_ascii=False, indent=2)})
    for section in out:
        section.setdefault("sources", sources)
    for key, path in get_store(cfg).sources.items():
        section = {"key": "source:" + key, "label": "模板 " + key, "sources": [path]}
        section["text"] = (get_store(cfg).texts.get(key)
                           if key != "tools.json" else
                           json.dumps(get_store(cfg).tools, ensure_ascii=False, indent=2))
        out.append(section)
    out.extend([
        {"key": "persona", "label": "当前人物卡",
         "sources": world.persona.get("_sources", [])[:1],
         "text": json.dumps({key: value for key, value in world.persona.items()
                             if not key.startswith("_")}, ensure_ascii=False, indent=2)},
        {"key": "interaction", "label": "人物聊天策略",
         "sources": world.persona.get("_sources", [])[1:2],
         "text": world.persona.get("_interaction", "")},
        {"key": "behavior", "label": "人物行为偏好",
         "sources": world.persona.get("_sources", [])[2:3],
         "text": world.persona.get("_behavior", "")},
    ])
    return out
