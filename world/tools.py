# -*- coding: utf-8 -*-
"""她能调用的工具：说话、内心、记忆、房间。

工具由 Engine 按序异步执行。文字消息经 outbox 发送，发言由共享语音服务结算。
"""
from __future__ import annotations

import asyncio
import logging
import math
import re

import json
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from .prompt_store import tool_text
from . import items as item_mod
from .clock import format_time, local_time
from .memory import Memory
from .room import MAX_FILENAME_LENGTH, Room, RoomError
from .transport import AddressError
from .state import Relationships, State
from .relationship_view import RelationshipView
from .chat import OutgoingMessage
from .deferred_replies import DeferredReplies
from .tool_registry import ToolRegistry

log = logging.getLogger("world.tool")

# 识别历史里的固定注释样式，只检查消息末尾，避免误伤正文中正常使用的词语。
MESSAGE_MEANING_SUFFIX = re.compile(
    r"(?:\[[ \t]*含义[ \t]*[：:][^\[\]]+\]|〔[ \t]*含义[ \t]*[：:][^〔〕]+〕"
    r"|(?:^|\n)[ \t]*↳[ \t]*内部意图[ \t]*[：:][^\r\n]+)\Z"
)

_BUILTIN_SCHEMAS: List[Dict[str, Any]] = [
    {
        "type": "function",
        "function": {
            "name": "send_message",
            "description": tool_text('send_message'),
            "parameters": {
                "type": "object",
                "properties": {
                    "text": {"type": "string", "description": tool_text('send_message.parameters.properties.text')},
                    "who": {"type": "string", "description": tool_text('send_message.parameters.properties.who')},
                    "meaning": {"type": "string", "maxLength": 200,
                                "description": tool_text('send_message.parameters.properties.meaning')},
                    "audience": {"type": "array", "maxItems": 3, "uniqueItems": True,
                                 "items": {"type": "string"},
                                 "description": tool_text('send_message.parameters.properties.audience')},
                },
                "required": ["text"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "speak_out",
            "description": tool_text('speak_out'),
            "parameters": {
                "type": "object",
                "properties": {
                    "text": {"type": "string", "description": tool_text('speak_out.parameters.properties.text')},
                    "emotion": {"type": "string",
                                "description": tool_text('speak_out.parameters.properties.emotion')},
                },
                "required": ["text"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "make_face",
            "description": tool_text('make_face'),
            "parameters": {
                "type": "object",
                "properties": {
                    "face": {"type": "string",
                             "description": tool_text('make_face.parameters.properties.face')},
                },
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "think",
            "description": tool_text('think'),
            "parameters": {
                "type": "object",
                "properties": {"text": {"type": "string"}},
                "required": ["text"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "remember",
            "description": (tool_text('remember')),
            "parameters": {
                "type": "object",
                "properties": {
                    "text": {"type": "string"},
                    "weight": {"type": "integer", "description": tool_text('remember.parameters.properties.weight')},
                    "people": {"type": "array", "items": {"type": "string"},
                               "description": tool_text('remember.parameters.properties.people')},
                    "sensitivity": {"type": "string", "enum": ["public", "private"],
                                    "description": tool_text('remember.parameters.properties.sensitivity')},
                },
                "required": ["text", "weight"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "recall",
            "description": tool_text('recall'),
            "parameters": {
                "type": "object",
                "properties": {"keyword": {"type": "string"}},
                "required": ["keyword"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "write_room_file",
            "description": tool_text('write_room_file'),
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {"type": "string", "description": tool_text('write_room_file.parameters.properties.path')},
                    "content": {"type": "string"},
                    "mode": {"type": "string", "enum": ["append", "overwrite"], "description": tool_text('write_room_file.parameters.properties.mode')},
                },
                "required": ["path", "content"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "read_room_file",
            "description": tool_text('read_room_file'),
            "parameters": {
                "type": "object",
                "properties": {"path": {"type": "string"}},
                "required": ["path"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "check_room",
            "description": tool_text('check_room'),
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {"type": "string", "description": tool_text('check_room.parameters.properties.path')},
                },
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "set_position",
            "description": tool_text('set_position'),
            "parameters": {
                "type": "object",
                "properties": {
                    "target": {"type": "string", "description": tool_text('set_position.parameters.properties.target')},
                    "x": {"type": "number"},
                    "y": {"type": "number"},
                },
                "required": ["target", "x", "y"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "search_room",
            "description": tool_text('search_room'),
            "parameters": {
                "type": "object",
                "properties": {"keyword": {"type": "string"}},
                "required": ["keyword"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "mkdir_room",
            "description": tool_text('mkdir_room'),
            "parameters": {
                "type": "object",
                "properties": {"path": {"type": "string"}},
                "required": ["path"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "move_room_file",
            "description": tool_text('move_room_file'),
            "parameters": {
                "type": "object",
                "properties": {"src": {"type": "string"}, "dst": {"type": "string"}},
                "required": ["src", "dst"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "delete_room_file",
            "description": tool_text('delete_room_file'),
            "parameters": {
                "type": "object",
                "properties": {"path": {"type": "string"}},
                "required": ["path"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "set_mood",
            "description": tool_text('set_mood'),
            "parameters": {
                "type": "object",
                "properties": {
                    "valence": {"type": "integer"},
                    "energy": {"type": "integer"},
                    "irritation": {"type": "integer"},
                    "curiosity": {"type": "integer"},
                    "label": {"type": "string"},
                    "reason": {"type": "string"},
                },
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "update_task",
            "description": tool_text('update_task'),
            "parameters": {
                "type": "object",
                "properties": {
                    "id": {"type": "string"},
                    "title": {"type": "string"},
                    "status": {"type": "string", "enum": ["doing", "paused", "done", "expired"]},
                    "progress_note": {"type": "string"},
                    "expires_in_hours": {"type": "number", "description": tool_text('update_task.parameters.properties.expires_in_hours')},
                },
                "required": ["title"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "note_relationship",
            "description": (tool_text('note_relationship')),
            "parameters": {
                "type": "object",
                "properties": {
                    "who": {"type": "string",
                            "description": tool_text('note_relationship.parameters.properties.who')},
                    "nickname": {"type": "string"},
                    "tags": {"type": "array", "items": {"type": "string"}},
                    "note": {"type": "string"},
                },
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "set_dnd",
            "description": tool_text('set_dnd'),
            "parameters": {
                "type": "object",
                "properties": {
                    "where": {"type": "string", "description": tool_text('set_dnd.parameters.properties.where')},
                    "hours": {"type": "number", "description": tool_text('set_dnd.parameters.properties.hours')},
                },
                "required": ["where"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "read_messages",
            "description": tool_text('read_messages'),
            "parameters": {
                "type": "object",
                "properties": {
                    "where": {"type": "string", "description": tool_text('read_messages.parameters.properties.where')},
                    "limit": {"type": "integer", "description": tool_text('read_messages.parameters.properties.limit')},
                    "mark_read": {"type": "boolean", "description": tool_text('read_messages.parameters.properties.mark_read')},
                },
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "see_image",
            "description": tool_text('see_image'),
            "parameters": {
                "type": "object",
                "properties": {
                    "target": {"type": "string", "description": tool_text('see_image.parameters.properties.target')},
                },
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "help",
            "description": tool_text('help'),
            "parameters": {
                "type": "object",
                "properties": {
                    "query": {"type": "string", "description": tool_text('help.parameters.properties.query')},
                },
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "who_is",
            "description": tool_text('who_is'),
            "parameters": {
                "type": "object",
                "properties": {
                    "query": {"type": "string", "description": tool_text('who_is.parameters.properties.query')},
                },
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "group_info",
            "description": tool_text('group_info'),
            "parameters": {
                "type": "object",
                "properties": {
                    "query": {"type": "string", "description": tool_text('group_info.parameters.properties.query')},
                },
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "note_group",
            "description": tool_text('note_group'),
            "parameters": {
                "type": "object",
                "properties": {
                    "query": {"type": "string", "description": tool_text('note_group.parameters.properties.query')},
                    "tags": {"type": "array", "items": {"type": "string"}},
                    "note": {"type": "string"},
                },
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "system_wait",
            "description": tool_text('system_wait'),
            "parameters": {
                "type": "object",
                "properties": {
                    "seconds": {"type": "number", "description": tool_text('system_wait.parameters.properties.seconds')},
                    "reason": {"type": "string", "description": tool_text('system_wait.parameters.properties.reason')},
                },
                "required": ["seconds"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "item_check",
            "description": tool_text('item_check'),
            "parameters": {
                "type": "object",
                "properties": {
                    "where": {"type": "string", "description": tool_text('item_check.parameters.properties.where')},
                    "params": {"type": "object", "description": tool_text('item_check.parameters.properties.params')},
                },
                "required": ["where"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "item_use",
            "description": tool_text('item_use'),
            "parameters": {
                "type": "object",
                "properties": {
                    "where": {"type": "string", "description": tool_text('item_use.parameters.properties.where')},
                    "params": {"type": "object", "description": tool_text('item_use.parameters.properties.params')},
                },
                "required": ["where"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "item_combine",
            "description": tool_text('item_combine'),
            "parameters": {
                "type": "object",
                "properties": {
                    "where": {"type": "string", "description": tool_text('item_combine.parameters.properties.where')},
                    "other": {"type": "string", "description": tool_text('item_combine.parameters.properties.other')},
                },
                "required": ["where", "other"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "item_split",
            "description": tool_text('item_split'),
            "parameters": {
                "type": "object",
                "properties": {
                    "where": {"type": "string", "description": tool_text('item_split.parameters.properties.where')},
                    "count": {"type": "integer", "description": tool_text('item_split.parameters.properties.count')},
                },
                "required": ["where", "count"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "adjust_relationship",
            "description": tool_text('adjust_relationship'),
            "parameters": {
                "type": "object",
                "properties": {
                    "who": {"type": "string", "description": tool_text('adjust_relationship.parameters.properties.who')},
                    "closeness_delta": {"type": "integer", "description": tool_text('adjust_relationship.parameters.properties.closeness_delta')},
                    "trust_delta": {"type": "integer", "description": tool_text('adjust_relationship.parameters.properties.trust_delta')},
                    "note": {"type": "string", "description": tool_text('adjust_relationship.parameters.properties.note')},
                },
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "defer_reply",
            "description": tool_text('defer_reply'),
            "parameters": {
                "type": "object",
                "properties": {
                    "minutes": {"type": "integer", "description": tool_text('defer_reply.parameters.properties.minutes')},
                    "note": {"type": "string"},
                },
                "required": ["minutes"],
            },
        },
    },
]

_SPAWN_SCHEMA = {
    "type": "function",
    "function": {
        "name": "item_spawn",
        "description": tool_text('item_spawn'),
        "parameters": {
            "type": "object",
            "properties": {
                "name": {"type": "string"},
                "description": {"type": "string"},
                "use_effect": {"type": "object"},
                "uses": {"type": "integer"},
                "amount": {"type": "integer"},
                "stackable": {"type": "boolean"},
            },
            "required": ["name"],
        },
    },
}

_BUILTIN_SCHEMAS.append({"type": "function", "function": {
    "name": "set_user_blocked", "description": tool_text("set_user_blocked"),
    "parameters": {"type": "object", "properties": {
        "who": {"type": "string", "description": tool_text("set_user_blocked.parameters.properties.who")},
        "blocked": {"type": "boolean", "description": tool_text("set_user_blocked.parameters.properties.blocked")}},
        "required": ["who", "blocked"], "additionalProperties": False},
}})

_BUFF_SCHEMA = {"type":"function", "function": {
    "name":"add_buff", "description":tool_text("add_buff"),
    "parameters":{"type":"object", "properties":{
        "id":{"type":"string"}, "name":{"type":"string"},
        "description":{"type":"string"}, "duration_seconds":{"type":"integer", "minimum":1}},
        "required":["id", "name", "description", "duration_seconds"], "additionalProperties":False}}}

def core_schemas(scene, registry=None):
    registry = registry if registry is not None else _CORE_TOOL_REGISTRY
    return [tool.schema(tool.description) for tool in registry.originals() if tool.visible(scene)]

_HISTORY_PROPERTIES = {
    "query": {"type": "string", "description": tool_text('search_history.parameters.properties.query')},
    "who": {"type": "string", "description": tool_text('search_history.parameters.properties.who')},
    "source": {"type": "string", "description": tool_text('search_history.parameters.properties.source'), "enum": ["all", "chat", "voice", "events", "memory"]},
    "start": {"type": "string", "description": tool_text('search_history.parameters.properties.start')},
    "end": {"type": "string", "description": tool_text('search_history.parameters.properties.end')},
    "limit": {"type": "integer", "description": tool_text('search_history.parameters.properties.limit')},
    "cursor": {"type": "string", "description": tool_text('search_history.parameters.properties.cursor')},
    "entry_id": {"type": "string", "description": tool_text('search_history.parameters.properties.entry_id')},
    "before": {"type": "integer", "description": tool_text('search_history.parameters.properties.before')},
    "after": {"type": "integer", "description": tool_text('search_history.parameters.properties.after')},
}
_HISTORY_SCHEMA = {"type": "function", "function": {"name": "search_history",
    "description": tool_text('search_history'), "parameters": {"type": "object", "properties": _HISTORY_PROPERTIES}}}
_BUILTIN_SCHEMAS.extend([_SPAWN_SCHEMA, _BUFF_SCHEMA, _HISTORY_SCHEMA])

_BUILTIN_SCHEMAS.append({
    "type": "function",
    "function": {
        "name": "item_move",
        "description": tool_text('item_move'),
        "parameters": {
            "type": "object",
            "properties": {
                "where": {"type": "string", "description": tool_text('item_move.parameters.properties.where')},
                "to": {"type": "string", "description": tool_text('item_move.parameters.properties.to')},
                "x": {"type": "number", "description": tool_text('item_move.parameters.properties.x')},
                "y": {"type": "number", "description": tool_text('item_move.parameters.properties.y')},
            },
            "required": ["where"],
        },
    },
})

_BUILTIN_SCHEMAS.append({
    "type": "function",
    "function": {
        "name": "item_rename",
        "description": tool_text('item_rename'),
        "parameters": {
            "type": "object",
            "properties": {
                "where": {"type": "string", "description": tool_text('item_rename.parameters.properties.where')},
                "name": {"type": "string", "description": tool_text('item_rename.parameters.properties.name')},
            },
            "required": ["where", "name"],
        },
    },
})


class Toolbox:
    def __init__(self, state: State, room: Room, memory: Memory, relations: Relationships,
                 ctx: Optional[Dict[str, Any]] = None):
        self.state = state
        self.room = room
        self.memory = memory
        self.relations = relations
        self.ctx = ctx or {}
        self.item_path = ""
        self.groups = None
        self.mods = None
        self.ids = None
        self.images = None
        self.scene = None
        self.control = None
        self.wait_count = 0
        self.side_runner = None      # World 注入：跑一段自然语言效果
        self.log: List[str] = []
        self.effect_results: List[str] = []
        self.effect_results_total = 0
        self.outbox: List[Tuple[str, str]] = []   # (target, text)
        self.target: Optional[str] = None
        self.validate_target = None
        self.prompt_messages = []
        self.context_messages = []

    @property
    def reply_to(self) -> str:
        return self.ctx.get("reply_to") or self.ctx.get("user_id") or ""

    def reply_receipts(self) -> List[str]:
        """恢复结论同时汇总实际文字发送和语音播放，不把生成但未播出的内容算作回复。"""
        from .session_context import dated
        receipts = list(getattr(self, "sent_messages", []))
        for raw in getattr(self, "spoken_messages", []):
            result = json.loads(raw)
            played = result.get("played_text") or ""
            seconds = result.get("playback_seconds", 0)
            if not played and seconds <= 0:
                continue
            # 中断/失败也可能已播出一部分；只采用结算回执，不引用请求正文或 unplayed_text。
            text = played or "已播放 %.3f 秒，无法确认完整文字" % seconds
            receipts.append(dated("语音播放状态：%s；实际播出：%s" % (result.get("status", "未知"), text),
                                  "语音播放结算", result.get("settled_at")))
        return receipts

    # ---------- 对外 ----------
    async def execute(self, name: str, args: Dict[str, Any]) -> str:
        from .session_context import timestamp
        began = timestamp()
        try:
            execute_tool = getattr(self.mods, "execute_tool", None)
            arguments = {} if args is None else args
            if execute_tool is not None:
                result = await execute_tool(name, arguments, self)
            else:
                result = await self.execute_original(name, arguments)
        except (RoomError, AddressError, item_mod.ItemError) as exc:
            result = "失败了：%s" % exc
        except Exception as exc:
            result = "出错了：%s" % type(exc).__name__
        if not hasattr(self, "log_times"):
            self.log_times = []
        self.log_times.append((began, timestamp()))
        self.log.append("%s(%s) -> %s" % (
            name, json.dumps(args, ensure_ascii=False)[:90], (result or "")[:80]))
        if self.ctx.get("scene") == "effect":
            self.effect_results_total += 1
            # 父 Session 需要实际结果，不能只拿到工具名；仅效果执行器保留有界回执。
            # 新生成物品的隐藏 use_effect 不回传；只有感受/记忆/文件写入等需要正文的动作带参数节选。
            if len(self.effect_results) < 12:
                detail = json.dumps(args, ensure_ascii=False)[:400] if name in (
                    "think", "remember", "write_room_file", "set_mood") else ""
                self.effect_results.append("%s(%s) → %s" % (name, detail, str(result or "")[:1200]))
        return result

    async def execute_original(self, name: str, args: Dict[str, Any]) -> str:
        """执行原工具，供模组替换和失败收尾绕开扩展，并由调用方记录回执。"""
        registry = getattr(self.mods, "tools", _CORE_TOOL_REGISTRY)
        tool = registry.get(name, original=True)
        return await registry.execute(tool, args, self, self.ctx.get("scene") or "")

    # ---------- 内部 ----------
    async def _recall(self, args):
        hits = await self.memory.recall_async(args.get("keyword", ""), public_only=self.ctx.get("scene") == "group")
        if not hits:
            return "没想起来"
        lines = []
        for hit in hits[:6]:
            state = "已归档的历史，不代表当前事实" if hit.get("status") == "archived" else "中期记录" if hit.get("status") == "mid" else "当前档案"
            when = local_time(hit.get("observed_at") or hit.get("ts"))
            reason = "；归档原因：" + hit["archive_reason"] if hit.get("archive_reason") else ""
            lines.append("- [%s；事件时间：%s%s] %s" % (state, when, reason, hit.get("text", "")))
        return "\n".join(lines)

    def _search_history(self, args):
        try:
            result = self.memory.search_history(args, relations=self.relations, groups=self.groups,
                resolved_who=self._resolve(str(args.get("who") or "")) or "")
            return json.dumps(result, ensure_ascii=False)
        except (ValueError, TypeError, OverflowError) as exc:
            return "查找失败：%s" % exc

    def _add_buff(self, args):
        from .buffs import BuffError, receipt_text
        try:
            source = "物品效果「%s」：%s" % (self.ctx.get("effect_item") or "某物品", self.item_path)
            cfg = getattr(getattr(self.mods, "world", None), "cfg", None)
            return receipt_text(self.state.buffs.add(args, source=source), cfg)
        except BuffError as exc:
            return "效果未添加：%s" % exc

    def _think(self, args):
        text = (args.get("text") or "")[:300]
        self.memory.log("think", text)
        # 内心独白也进中期记忆（低权重，约 18 分钟后淡出），别只在流水里一闪而过
        if text:
            self.memory.remember(text, weight=15, kind="thought")
        return "记下了"

    def _remember(self, args):
        people = args.get("people") or []
        if not people:
            uid = (self.ctx or {}).get("user_id") or ""
            rel = self.relations.get(uid) or {}
            people = [rel.get("nickname") or uid] if (rel.get("nickname") or uid) else []
        item = self.memory.remember(
            args.get("text", ""), int(args.get("weight") or 50),
            people, args.get("sensitivity", "public"))
        return "记住了（分 %d，两小时内会淡）" % item["weight"]

    def _write_room_file(self, args):
        rel = self.room.write(args["path"], args.get("content", ""),
                              args.get("mode", "append"))
        return "写好了：%s（本拍还剩 %d 字节）" % (rel, self.room.budget_left)

    def _mkdir_room(self, args):
        self.room.mkdir(args["path"])
        return "建好了"

    def _move_room_file(self, args):
        src, dst = args["src"], args["dst"]
        if src.endswith(".item") or dst.endswith(".item"):
            return "物品请用 item_move，一步改路径和位置"
        src_path = self.room._safe(src)
        is_item = src_path.suffix == ".item"
        old_point = self._target_point(src_path) if is_item else None
        old_hidden = self._hidden_furniture(src)
        self.room.move(src, dst)
        if is_item and old_point:
            new_path = self.room._safe(dst)
            data = item_mod.load(new_path) or {}
            image = data.get("image") or ""
            size = data.get("size") or [100, 100]
            new_hidden = self._hidden_furniture(dst)
            dst_rel = "/".join(self.room._parts(dst))
            if old_hidden and new_hidden:
                pass
            elif new_hidden and not old_hidden:
                fx, fy = self.room.absolute_furniture(new_hidden)
                self._emit("move_to_hidden", target="/".join(self.room._parts(src)),
                           **{"from": list(old_point), "to": [fx, fy],
                              "image": image, "size": size, "ms": 520})
            elif old_hidden and not new_hidden:
                fx, fy = self.room.absolute_furniture(old_hidden)
                new_point = self._target_point(new_path) or [fx, fy]
                self._emit("move_from_hidden", target=dst_rel,
                           **{"from": [fx, fy], "to": list(new_point),
                              "image": image, "size": size, "ms": 520})
            else:
                new_point = self._target_point(new_path) or [old_point[0], old_point[1]]
                self._emit("move", target="/".join(self.room._parts(src)),
                           path=dst_rel,
                           **{"from": list(old_point), "to": list(new_point), "ms": 500})
        return "挪好了"

    def _delete_room_file(self, args):
        self._emit("disappear", target=args["path"], ms=500)
        self.room.delete(args["path"])
        return "扔进回收站了"

    def _set_mood(self, args):
        self.state.set_mood(**args)
        return "心情：" + self.state.mood_line()

    def _update_task(self, args):
        item = self.memory.upsert_task(
            args.get("title", ""), args.get("status", "doing"),
            args.get("progress_note", ""), args.get("id", ""))
        return "任务：%s（%s）" % (item["title"], item["status"])

    def _note_relationship(self, args):
        who = (args.get("who") or "").strip()
        user_id, error = self._relationship_target(who)
        if error:
            return error
        nickname = args.get("nickname", "")
        if nickname and self.relations.owner and user_id == self.relations.owner:
            nickname = ""      # 管理员的名字不让模型改
        conv = (self.ctx or {}).get("conversation") or ""
        gid = conv[6:] if conv.startswith("group:") else ""
        view = self._relationship_view()
        before = view.write_snapshot(user_id, gid)
        item = self.relations.note(user_id, nickname,
                                   args.get("tags") or [], args.get("note", ""),
                                   gid=gid)
        if not item:
            return "群里没见过这个人，先等对方说话"
        self.relations.save()
        return view.receipt(user_id, gid, before, args,
                            protected_name=bool(args.get("nickname") and not nickname))

    async def _interact_with_item(self, args, *, use=False):
        path = item_mod.find(self.room.root, args.get("where", ""))
        if path is None:
            found = item_mod.list_items(self.room.root)
            names = "、".join("%s（%s，%s）" % (i["label"], i["path"], i["summary"])
                             for i in found) or "一件也没有"
            return "没有这个物品。现在房间里有：%s" % names
        if not use:
            await self._approach_for(path, only_if_far=150)
            try:
                item = item_mod.load(path) or {}
                if item.get("image") and self.images is not None:
                    img = self.images.resolve(item["image"], must_exist=True)
                    meta = self.images.meta_of(img)
                    if (meta.get("vlm") or {}).get("status") != "done":
                        await self.images.describe(img)
            except Exception:
                pass
            text = item_mod.check_text(path, images=self.images)
            return "文件：%s\n%s" % (path.name, text)
        await self._approach_for(path)
        point = self._target_point(path)
        rel_use = path.relative_to(self.room.root).as_posix()
        if point:
            self._emit("use", target=rel_use,
                       position=[point[0], point[1]], ms=450)
        before = item_mod.load(path) or {}
        item_id = before.get("id")
        old_image = before.get("image")
        result = await item_mod.use(path, self, args.get("params") or {})
        after_path = item_mod.find_by_id(self.room.root, item_id)
        if after_path is None:
            self._emit("disappear", target=rel_use, ms=500)
        else:
            after = item_mod.load(after_path) or {}
            if after.get("image") and after.get("image") != old_image:
                self._emit("image", target=rel_use,
                           image=after.get("image"),
                           path=after_path.relative_to(self.room.root).as_posix(),
                           ms=420)
        return result

    def _set_user_blocked(self, args):
        from .message_policy import resolve_user
        # 状态必须明确，不能把字符串 false 或缺参当成开启/取消屏蔽。
        if type(args.get("blocked")) is not bool:
            return "blocked 必须是布尔值：true 开启屏蔽，false 取消屏蔽"
        world = getattr(self.mods, "world", None)
        uid = resolve_user(self.relations, self.ids, getattr(world, "aliases", None), args.get("who"))
        if not uid:
            return "无法唯一确定该用户，请使用 #编号或完整内部用户ID"
        return self.relations.set_blocked(uid, args["blocked"])

    def _set_dnd(self, args):
        where = (args.get("where") or "").strip()
        hours = args.get("hours") or 0
        if where.startswith("group:"):
            if self.groups is None:
                return "现在看不了群"
            gid = self.groups.find(where)
            if not gid:
                return "不知道是哪个群"
            return self.groups.mute(gid, hours)
        uid = self._resolve(where)
        if not uid:
            return "想不起来这是谁"
        return self.relations.mute(uid, hours)

    def _item_spawn(self, args):
        data = dict(args)
        effect = data.get("use_effect") or {}
        if isinstance(effect, dict) and "buff" in effect:
            from .buffs import BuffError, definitions
            try:
                definitions(effect["buff"], self.state.buffs.settings)
            except BuffError as exc:
                return "物品未生成：%s" % exc
        img = (data.get("image") or "").strip()
        if img and self.images is not None:
            try:
                data["image"] = self.images.rel(
                    self.images.resolve(img, must_exist=True))
            except Exception as exc:
                return str(exc)
        try:
            return item_mod.spawn(self.room.root,
                                  (self.ctx or {}).get("effect_folder", ""), data)
        except item_mod.ItemError as exc:
            return str(exc)

    def _item_combine(self, args):
        try:
            return item_mod.combine(self.room.root, args.get("where", ""),
                                    args.get("other", ""))
        except item_mod.ItemError as exc:
            return str(exc)

    def _item_split(self, args):
        try:
            return item_mod.split(self.room.root, args.get("where", ""),
                                  args.get("count", 0))
        except item_mod.ItemError as exc:
            return str(exc)

    def _adjust_relationship(self, args):
        who = (args.get("who") or "").strip()
        uid, error = self._relationship_target(who)
        if error:
            return error
        conv = (self.ctx or {}).get("conversation") or ""
        gid = conv[6:] if conv.startswith("group:") else ""
        view = self._relationship_view()
        before = view.write_snapshot(uid, gid)
        item = self.relations.adjust(uid, args.get("closeness_delta") or 0,
                                     args.get("trust_delta") or 0,
                                     args.get("note") or "", gid=gid)
        if not item:
            return "群里没见过这个人，先等对方说话"
        self.relations.save()
        return view.receipt(uid, gid, before, args, adjustment=True)

    def _send_message(self, args, *, legacy_say=False):
        text = (args.get("text") or "").strip()
        if not text:
            return "没什么可说的"
        if not legacy_say and MESSAGE_MEANING_SUFFIX.search(text):
            return "消息未发送：请把 text 末尾的内部意图移到 meaning 参数，只保留实际台词后重试。"
        who = (args.get("who") or "").strip() if not legacy_say else ""
        target = self._outbound_target(who)
        if not target:
            if who:
                return "想不起来这是谁" if who.lower() not in ("group", "群", "群里", "大家") \
                    else "现在不在群里，也找不到这个群"
            return "发送失败：当前 Session 没有默认文字接收对象，请填写 who。消息未发送；这不表示对方不在线。"
        meaning = args.get("meaning", "")
        if not isinstance(meaning, str) or len(meaning) > 200:
            return "消息未发送：meaning 必须是 200 字以内的文字。"
        conv = self._message_conversation(target)
        audience, warning = [], ""
        requested = args.get("audience", [])
        if not isinstance(requested, list) or len(requested) > 3 or any(not isinstance(v, str) for v in requested):
            return "消息未发送：audience 应为最多三个用户短 ID 的数组，或单独 [\"all\"]。"
        if requested:
            if conv.startswith("group:"):
                if "all" in requested:
                    if requested != ["all"]:
                        return "消息未发送：all 必须单独使用。"
                    audience = ["all"]
                else:
                    gid = conv[6:]
                    members = self.relations.members.get(gid, {})
                    for query in requested:
                        uid = self.ids.user_of(query) if self.ids else None
                        if not uid and query in members:
                            uid = query
                        if not uid:
                            matches = {member for member, row in members.items() if query == row.get("nickname") or
                                       any(person.get("user_id") == member and query == person.get("nickname")
                                           for person in self.relations.items)}
                            if len(matches) != 1:
                                return "消息未发送：audience 用户 %s 在目标群不存在或同名，请填写明确的用户短 ID。" % query
                            uid = matches.pop()
                        aliases = getattr(getattr(self, "world", None), "aliases", None)
                        uid = aliases.resolve(uid) if aliases is not None else uid
                        if uid not in members:
                            return "消息未发送：audience 指定的用户不在目标群的已知成员资料中。"
                        if uid not in audience:
                            audience.append(uid)
            else:
                warning = "；目标不是已知群会话，audience 未应用"
        self.outbox.append(OutgoingMessage(target, text, dict(conversation=conv,
                                                           meaning=meaning.strip(), audience=audience)))
        log.debug("outbox hook: target=%r mods=%r world=%r",
                 target, bool(getattr(self, "mods", None)),
                 bool(getattr(self, "world", None)))
        if getattr(self, "mods", None) is not None:
            try:
                if target == self.reply_to:
                    conv = self.ctx.get("conversation") or ""
                    user_id = self.ctx.get("user_id") or ""
                else:
                    routes = self.state.data.get("reply_routes") or {}
                    conv = next((key for key, address in routes.items() if address == target), "")
                    user_id = conv
                self.mods.notify("on_message_out", {
                    "world": getattr(self, "world", None),
                    "user_id": user_id, "conversation": conv, "target": target, "text": text,
                })
            except Exception:
                pass
        return "消息已排队，是否发送成功以发送回执为准" + warning

    async def _speak_out(self, args):
        text = (args.get("text") or "").strip()
        if not text:
            return "没什么可说的"
        world = getattr(self, "world", None)
        if world is None or getattr(world, "speech", None) is None:
            return "发言失败：语音服务尚未初始化"
        result = await world.speech.speak(
            text, session=getattr(self.control, "session", None),
            emotion=args.get("emotion") or "")
        if not hasattr(self, "spoken_messages"):
            self.spoken_messages = []
        self.spoken_messages.append(json.dumps(result, ensure_ascii=False))
        if result["playback_seconds"] > 0:
            self.spoken_count = getattr(self, "spoken_count", 0) + 1
        played = result.get("played_text") or ""
        if played:
            if getattr(self, "trace", None) is not None:
                self.trace.say("", played)
        return json.dumps(result, ensure_ascii=False)

    def _make_face(self, args):
        face = (args.get("face") or "").strip()
        names = self._face_names()
        if not face or face not in names:
            return "可选表情：%s（共 %d 个）" % ("、".join(names), len(names))
        self._emit("face", face=face, ms=450)
        return "表情：%s" % face

    def _say_to(self, args):
        who = (args.get("who") or "").strip()
        text = (args.get("text") or "").strip()
        target = self._outbound_target(who) if who else None
        if not target:
            if (who.lower() in ("group", "群", "群里", "大家")):
                return "现在不在群里，也找不到这个群"
            return "想不起来这是谁"
        if not text:
            return "没什么可说的"
        self.outbox.append((target, text))
        return "说了"

    def _system_wait(self, args):
        if self.control is None:
            return "现在不能暂停"
        scene = (self.ctx or {}).get("scene") or ""
        if scene in ("tick", "defer"):
            return "这里没人可以等，直接结束这一轮就行"
        if self.wait_count >= 10:
            return "这一轮暂停得够多了，直接结束这一轮吧"
        try:
            seconds = float(args.get("seconds") or 1)
        except (TypeError, ValueError):
            seconds = 1.0
        seconds = max(1.0, min(60.0, seconds))
        self.wait_count += 1
        self.control.wait(seconds, args.get("reason") or "")
        return "已暂停 %.0f 秒，继续这一轮" % seconds

    def _defer(self, args: Dict[str, Any]) -> str:
        user_id = self.ctx.get("user_id")
        if not user_id:
            return "现在没人在跟角色说话"
        if self.validate_target is not None:
            self.validate_target(self.reply_to)
        deferred_replies = getattr(getattr(self, "world", None), "deferred_replies", None)
        if deferred_replies is None:
            deferred_replies = DeferredReplies(self.state)
        minutes = deferred_replies.create(user_id, self.reply_to, self.ctx.get("conversation"),
                                          minutes=args.get("minutes"), note=args.get("note"))
        return "约好了 %d 分钟后" % minutes

    async def _item_rename(self, args: dict) -> str:
        where = (args.get("where") or "").strip()
        if not where:
            return "要改哪个物品的名字？"
        new_name = (args.get("name") or "").strip()
        if not new_name:
            return "新名字不能为空"
        if new_name.endswith(".item"):
            new_name = new_name[:-5]
        new_name = new_name.strip()
        if not new_name:
            return "新名字不能为空"
        if "/" in new_name or "\\" in new_name:
            return "新名字不能带路径分隔符"
        path = item_mod.find(self.room.root, where)
        if path is None:
            try:
                cand = self.room._safe(where)
                if cand.suffix == ".item" and cand.exists():
                    path = cand
            except Exception:
                path = None
        if path is None:
            return "没有这个物品：%s" % where
        path = Path(path).resolve()
        if path.suffix != ".item":
            return "只能给物品改名"
        root = self.room.root.resolve()
        try:
            src_rel = path.relative_to(root).as_posix()
        except ValueError:
            return "这不是房间里的物品"
        dest = path.parent / (new_name + ".item")
        try:
            new_rel = dest.relative_to(root).as_posix()
            self.room._safe(new_rel)
        except Exception as exc:
            return str(exc)
        if dest == path:
            return "名字本来就是%s" % item_mod.title(item_mod.load(path))
        if dest.exists():
            other = item_mod.load(dest)
            return "已经有同名物品：%s" % (item_mod.label(other) if other else new_name)
        data = item_mod.load(path) or {}
        try:
            self.room.move(src_rel, new_rel)
            data["name"] = new_name
            item_mod.save(dest, data)
        except Exception as exc:
            return "改名失败：%s" % exc
        return "改名成功：%s → %s（%s）" % (Path(src_rel).name, item_mod.label(data), new_rel)

    async def _item_move(self, args: dict) -> str:
        import math
        where = (args.get("where") or "").strip()
        if not where:
            return "要移动哪个物品？"
        path = item_mod.find(self.room.root, where)
        if path is None:
            try:
                cand = self.room._safe(where)
                if cand.suffix == ".item" and cand.exists():
                    path = cand
            except Exception:
                path = None
        if path is None:
            for info in item_mod.list_items(self.room.root):
                if info["name"] == where or Path(info["path"]).stem == where:
                    path = Path(self.room.root) / info["path"]
                    break
        if path is None:
            return "没有这个物品：%s" % where
        path = Path(path).resolve()
        root = Path(self.room.root).resolve()
        src_rel = path.relative_to(root).as_posix()
        data = item_mod.load(path)
        if data is None:
            return "这个物品坏了"
        old_point = self._target_point(path)
        old_hidden = self._hidden_furniture(src_rel)

        to = (args.get("to") or "").strip()
        if to in ("/", "房间", "根目录", "根"):
            dest = root
        elif to:
            try:
                dest = self.room._safe(to)
            except Exception as exc:
                return str(exc)
            if not dest.exists() or not dest.is_dir():
                return "目标目录不存在：%s" % to
        else:
            dest = path.parent
        dest = Path(dest).resolve()
        dest_rel = "" if dest == root else dest.relative_to(root).as_posix()
        new_path = dest / path.name
        if dest != path.parent:
            # 拆分会在原目录复用文件名。跨目录移动时从目标目录选空闲名字，保留物品 ID。
            index = 2
            while new_path.exists() or new_path.is_symlink():
                suffix = "(%d)%s" % (index, path.suffix)
                new_path = dest / (path.stem[:MAX_FILENAME_LENGTH - len(suffix)] + suffix)
                index += 1
        new_rel = new_path.relative_to(root).as_posix()

        has_x = args.get("x") is not None
        has_y = args.get("y") is not None
        if has_x != has_y:
            return "x 和 y 要一起给，或者都不给"
        if has_x:
            try:
                ax, ay = float(args.get("x")), float(args.get("y"))
            except (TypeError, ValueError):
                return "坐标要是数字"
        else:
            if old_point is None:
                return "这个物品还没有位置，给个 x/y 吧"
            ax, ay = float(old_point[0]), float(old_point[1])

        parent = self.room.furniture_ancestor(dest_rel) if dest_rel else None
        box = self.room.placeable()
        if not (box["x"] <= ax <= box["x"] + box["w"]
                and box["y"] <= ay <= box["y"] + box["h"]):
            return "超出房间可放置范围"
        if parent:
            px, py = self.room.absolute_furniture(parent)
            local_x, local_y = ax - px, ay - py
            size = (self.room.furniture_info(parent).get("size") or [120, 120])
            if abs(local_x) > size[0] / 2 or abs(local_y) > size[1] / 2:
                return "超出 %s 的范围（中心 %g,%g，半宽 %g，半高 %g）" % (
                    parent, px, py, size[0] / 2, size[1] / 2)
            data["position"] = [round(local_x, 1), round(local_y, 1)]
        else:
            data["position"] = [round(ax, 1), round(ay, 1)]

        if new_rel != src_rel:
            self.room.move(src_rel, new_rel)
        item_mod.save(new_path, data)
        new_point = self._target_point(new_path) or [ax, ay]
        new_hidden = self._hidden_furniture(new_rel)

        if old_hidden and new_hidden:
            pass
        elif new_hidden and not old_hidden:
            fx, fy = self.room.absolute_furniture(new_hidden)
            self._emit("move_to_hidden", target=src_rel,
                       **{"from": list(old_point or [ax, ay]), "to": [fx, fy],
                          "image": data.get("image") or "",
                          "size": data.get("size") or [100, 100], "ms": 520})
        elif old_hidden and not new_hidden:
            fx, fy = self.room.absolute_furniture(old_hidden)
            self._emit("move_from_hidden", target=new_rel,
                       **{"from": [fx, fy], "to": list(new_point),
                          "image": data.get("image") or "",
                          "size": data.get("size") or [100, 100], "ms": 520})
        else:
            self._emit("move", target=src_rel, path=new_rel,
                       **{"from": list(old_point or [ax, ay]),
                          "to": list(new_point), "ms": 500})
        if old_point is not None and (abs(old_point[0] - ax) > 1 or abs(old_point[1] - ay) > 1):
            await self._approach_for(new_path, only_if_far=150)
        return "移好了：%s → %s（%g,%g）" % (
            item_mod.label(data), new_rel, ax, ay)

    async def _set_position(self, args: dict) -> str:
        target = (args.get("target") or "").strip()
        try:
            x = float(args.get("x"))
            y = float(args.get("y"))
        except (TypeError, ValueError):
            return "坐标要是数字"
        if target in ("自己", "我", "self", "character", "鲸鲸"):
            char = self.room.character_info()
            bx, by = x, y
            x, y = self.room.clamp_character(x, y)
            old = [float(char["position"][0]), float(char["position"][1])]
            char["position"] = [x, y]
            self.room.save_character(char)
            ms = int(max(350, min(1200, math.hypot(x - old[0], y - old[1]) * 2)))
            self._emit("walk", **{"from": old, "to": [x, y], "ms": ms})
            note = "" if (abs(bx - x) < 0.5 and abs(by - y) < 0.5) else \
                "（超出边界，已收回到可放置区内）"
            return "我挪到了 (%g,%g)%s" % (x, y, note)
        try:
            by_id = item_mod.find(self.room.root, target) if target.startswith("#") else None
            if target.startswith("#") and by_id is None:
                return "没有这个物品短 ID：%s" % target
            rel = Path(by_id).resolve() if by_id is not None else self.room._safe(target)
        except Exception as exc:
            return str(exc)
        if not rel.exists():
            found = item_mod.find(self.room.root, target)
            if found is not None:
                rel = Path(found).resolve()
        if not rel.exists():
            return "没有这个东西：%s（物品要写完整路径或名字，家具写目录名）" % target
        rel_norm = rel.relative_to(Path(self.room.root).resolve()).as_posix()
        old_point = self._target_point(rel)
        await self._approach_for(rel)
        if rel.is_dir() and self.room.furniture_ancestor(rel_norm) == rel_norm:
            try:
                self.room._check_point(x, y)
            except Exception as exc:
                return str(exc)
            info = self.room.set_furniture_position(rel_norm, x, y)
            new_point = self.room.absolute_furniture(rel_norm)
            self._emit("move", target=rel_norm,
                       **{"from": list(old_point or [x, y]),
                          "to": list(new_point), "ms": 500})
            return "%s 挪到了 (%g,%g)" % (rel_norm, x, y)
        if rel.is_file() and rel.suffix == ".item":
            data = item_mod.load(rel)
            if data is None:
                return "这个物品坏了"
            try:
                abs_x, abs_y = self.room.set_item_position(rel_norm, data, x, y)
            except Exception as exc:
                return str(exc)
            item_mod.save(rel, data)
            new_point = self._target_point(rel)
            self._emit("move", target=rel_norm,
                       **{"from": list(old_point or [abs_x, abs_y]),
                          "to": list(new_point or [abs_x, abs_y]), "ms": 500})
            return "%s 挪到了 (%g,%g)，实际位置 (%g,%g)" % (
                item_mod.label(data), x, y, abs_x, abs_y)
        return "只能挪自己、家具或物品"

    def _face_names(self):
        try:
            import json as _json
            path = Path(self.images.root) / "avatar" / "faces.json"
            return list(_json.loads(path.read_text(encoding="utf-8")).keys())
        except Exception:
            return ["normal"]

    def _emit(self, kind: str, **data) -> None:
        if self.scene is not None:
            try:
                self.scene.emit(kind, **data)
            except Exception:
                pass

    def _hidden_furniture(self, rel):
        parts = self.room._parts(rel)
        if len(parts) < 2:
            return None
        parent = self.room.furniture_ancestor("/".join(parts[:-1]))
        if not parent:
            return None
        info = self.room.furniture_info(parent)
        return None if info.get("is_show_contents") else parent

    def _target_point(self, path):
        path = Path(path).resolve()
        rel = path.relative_to(Path(self.room.root).resolve()).as_posix()
        parts = rel.split("/")
        parent = self.room.furniture_ancestor("/".join(parts[:-1]))
        if path.suffix == ".item":
            data = item_mod.load(path) or {}
            pos = data.get("position")
            if isinstance(pos, list) and len(pos) == 2:
                if parent:
                    px, py = self.room.absolute_furniture(parent)
                    return px + float(pos[0]), py + float(pos[1])
                return float(pos[0]), float(pos[1])
            if parent:
                return self.room.absolute_furniture(parent)
            return None
        if self.room.furniture_ancestor(rel) == rel:
            return self.room.absolute_furniture(rel)
        return None

    def _furniture_gap(self, rel: str) -> float:
        try:
            info = self.room.furniture_info(rel)
            return max(70.0, max(info["size"]) / 2 + 40)
        except Exception:
            return 70.0

    async def _walk_to(self, x: float, y: float, gap: float = 70.0,
                       only_if_far: float = 0) -> None:
        char = self.room.character_info()
        cx, cy = float(char["position"][0]), float(char["position"][1])
        dist = math.hypot(x - cx, y - cy)
        if only_if_far and dist <= only_if_far:
            return
        if dist <= gap or dist <= 1:
            return
        nx = x + (cx - x) / dist * gap
        ny = y + (cy - y) / dist * gap
        nx, ny = self.room.clamp_character(nx, ny)
        ms = int(max(400, min(1000, dist * 2.6)))
        char["position"] = [nx, ny]
        self.room.save_character(char)
        self._emit("walk", **{"from": [cx, cy], "to": [nx, ny], "ms": ms})

    async def _approach_for(self, path, only_if_far: float = 0) -> None:
        path = Path(path).resolve()
        point = self._target_point(path)
        if point is None:
            return
        rel = path.relative_to(Path(self.room.root).resolve()).as_posix()
        parts = rel.split("/")
        parent = self.room.furniture_ancestor("/".join(parts[:-1]))
        gap = 70.0
        if self.room.furniture_ancestor(rel) == rel:
            gap = self._furniture_gap(rel)
        elif parent:
            gap = self._furniture_gap(parent)
        await self._walk_to(point[0], point[1], gap, only_if_far)

    def _group_name(self, row) -> str:
        member = row.get("member") or ""
        rel = self.relations.get(member) or {}
        name = rel.get("nickname") or row.get("name") or "有人"
        code = self.ids.person_code(member) if (self.ids and rel) else ""
        return name + ((" " + code) if code else "")

    async def _see_image(self, target: str) -> str:
        if self.images is None:
            return "现在看不了图"
        target = (target or "").strip()
        try:
            if target:
                path = self.images.find(target)
            else:
                conv = (self.ctx or {}).get("conversation") or (self.ctx or {}).get("reply_to") or ""
                path = None
                for candidate in self.images.recent(50):
                    candidate_meta = self.images.meta_of(candidate) or {}
                    if (candidate_meta.get("source") or {}).get("conversation") == conv:
                        path = candidate
                        break
                if path is None:
                    return "这个会话最近没有图片"
        except Exception as exc:
            return str(exc)
        meta = self.images.meta_of(path)
        source = meta.get("source") or {}
        try:
            vlm = await self.images.describe(path)
        except Exception as exc:
            return "这张图我暂时看不清（%s）\n路径：%s" % (exc, self.images.rel(path))
        if vlm.get("sensitive"):
            return "这张图不太适合细看。"
        bits = ["[图片 %s] %s" % (meta.get("id", "?"), self.images.rel(path))]
        who = source.get("nickname") or "有人"
        short = source.get("short_id") or ""
        when = (meta.get("created_at") or "")[:16].replace("T", " ")
        where = source.get("conversation") or ""
        label = ("%s%s" % (who, short)) if short else who
        bits.append("来源：%s %s %s" % (label, when, where))
        bits.append("描述：" + (vlm.get("desc") or "（没描述）"))
        if vlm.get("text"):
            bits.append("图里的字：" + vlm["text"])
        if vlm.get("is_sticker"):
            bits.append("（是表情包）")
        return "\n".join(bits)

    def _help(self, query: str) -> str:
        import re as _re
        path = Path(__file__).resolve().parent.parent / "docs" / "capabilities.md"
        try:
            text = path.read_text(encoding="utf-8")
        except OSError:
            return "说明书不在了"
        chunks = _re.split(r"\n## ", text)
        sections = []
        for chunk in chunks[1:]:
            lines = chunk.splitlines()
            title = lines[0].strip()
            body = "\n".join(lines[1:]).strip()
            sections.append((title, body))
        query = (query or "").strip().lower()
        if not query:
            return "能查这些：\n" + "\n".join("- " + s[0] for s in sections)
        hits = sorted(sections, key=lambda s: (
            0 if query in s[0].lower() else 1,
            0 if query in s[1].lower() else 1))
        hits = [s for s in hits if query in (s[0] + s[1]).lower()]
        if not hits:
            return "没查到「%s」。能查这些：%s" % (query, "、".join(s[0] for s in sections))
        out = []
        for title, body in hits[:2]:
            out.append("## %s\n%s" % (title, body[:700]))
        return "\n\n".join(out)

    def _who_is(self, query: str) -> str:
        query = (query or "").strip()
        gid = str((self.ctx or {}).get("conversation") or "")
        gid = gid[6:] if gid.startswith("group:") else ""
        if not query:
            # 群成员同样是可查阅的用户；不能因为没有全局档案就回答“不认识任何人”。
            users = {row["user_id"] for row in self.relations.items}
            for group_id, members in self.relations.members.items():
                if not gid or group_id == gid:
                    users.update(members)
            rows = [row for uid in sorted(users) for row in self._who_records(uid, gid)]
            rows.sort(key=lambda r: r.get("group_last_seen") or r.get("last_seen") or "", reverse=True)
            if not rows:
                return "还不认识什么人"
            return self._who_candidates(rows, recent=True)
        uid = self.ids.user_of(query) if self.ids else None
        if not uid and (any(r.get("user_id") == query for r in self.relations.items) or
                        any(query in members for members in self.relations.members.values())):
            uid = query
        if uid:
            hits = self._who_records(uid, gid)
            if not hits:
                return "当前群没有这个用户的资料" if gid else "这个编号暂时没有对应的人"
        else:
            hits = []
            for row in self.relations.items:
                name = row.get("nickname") or ""
                if name and (query in name or name in query):
                    hits.extend(self._who_records(row["user_id"], gid))
            for group_id, members in self.relations.members.items():
                if gid and group_id != gid:
                    continue
                for row in members.values():
                    name = row.get("nickname") or ""
                    if name and (query in name or name in query):
                        hits.extend(self._who_records(row["user_id"], group_id))
        # 同一全局身份可能同时命中全局昵称和群昵称，只展示一次，且保留群内统计。
        unique = {}
        for row in hits:
            key = (row["user_id"], "" if row.get("_who_global") else row.get("group_id", ""))
            if key not in unique or row.get("group_id"):
                unique[key] = row
        hits = list(unique.values())
        if not hits:
            return "没有这个人。要是不确定，可以不带参数看看最近聊过谁。"
        if len(hits) == 1:
            return self._person_text(hits[0])
        if len({r["user_id"] for r in hits}) > 1:
            return self._who_candidates(hits)
        # 私聊中按 ID 查询同一人在多个群的档案时分别标明范围，不混合各群的标签/备注。
        return "同一用户有 %d 份群成员资料，以下分别展示，不能合并视为全局关系。\n\n%s%s" % (
            len(hits), "\n\n".join(self._person_text(r) for r in hits[:3]),
            "\n\n另有 %d 份群资料未显示。" % (len(hits)-3) if len(hits) > 3 else "")

    def _relationship_view(self):
        world = getattr(self, "world", None)
        display_name = getattr(world, "display_name", None)
        return RelationshipView(self.relations, self.ids, getattr(self, "groups", None),
                                getattr(world, "cfg", None),
                                display_name() if callable(display_name) else "当前模拟角色")

    def _relationship_target(self, query):
        """写关系时沿用查询的群范围与消歧规则，群发送地址不能冒充用户身份。"""
        conv = (self.ctx or {}).get("conversation") or ""
        gid = conv[6:] if conv.startswith("group:") else ""
        uid = None
        if query:
            uid = self.ids.user_of(query) if self.ids else None
            if not uid and (any(row.get("user_id") == query for row in self.relations.items) or
                            any(query in rows for rows in self.relations.members.values())):
                uid = query
            if not uid:
                rows = list(self.relations.items)
                for group_id, members in self.relations.members.items():
                    if not gid or group_id == gid:
                        rows.extend(members.values())
                matches = {row["user_id"] for row in rows if row.get("nickname") and
                           (query in row["nickname"] or row["nickname"] in query)}
                if len(matches) > 1:
                    candidates = [row for member in sorted(matches) for row in self._who_records(member, gid)]
                    return None, "未修改关系资料；请先消歧。\n" + self._who_candidates(candidates)
                uid = next(iter(matches)) if matches else self._resolve(query)
        else:
            uid = self.ctx.get("user_id") or self.reply_to
        if not uid or uid == "group" or uid.startswith("group:"):
            return None, "未修改关系资料：需要明确的用户身份，不能使用群发送地址。"
        return uid, ""

    def _who_records(self, uid, gid=""):
        return self._relationship_view().records(uid, gid)

    def _who_label(self, rel):
        return self._relationship_view().label(rel)

    def _who_group_label(self, gid):
        return self._relationship_view().group_label(gid)

    def _who_scope(self, rel):
        return self._relationship_view().scope(rel)

    def _who_candidates(self, rows, recent=False):
        maximum = 6 if recent else 5
        lines = ["## 最近用户资料" if recent else "## 用户查询候选", "",
                 "按短 ID 调用 who_is 查看具体关系资料。" if recent else
                 "找到 %d 个候选，尚未确定资料对象；请使用短 ID 进一步查询。" % len(rows), ""]
        for row in rows[:maximum]:
            lines.append("- %s；%s" % (self._who_label(row), self._who_scope(row)))
        if len(rows) > maximum:
            lines.append("- 另有 %d 项未显示。" % (len(rows)-maximum))
        return "\n".join(lines)

    @staticmethod
    def _who_list(values, maximum, chars, *, recent=False):
        return RelationshipView.text_list(values, maximum, chars, recent=recent)

    def _person_text(self, rel, brief: bool = False) -> str:
        subject = self._who_label(rel)
        if brief:
            return "- %s；%s" % (subject, self._who_scope(rel))
        world = getattr(self, "world", None)
        display_name = getattr(world, "display_name", None)
        character = display_name() if callable(display_name) else "当前模拟角色"
        facts = []
        view = self._relationship_view()
        current_id = (self.ctx or {}).get("user_id") or ""
        if current_id:
            conv = (self.ctx or {}).get("conversation") or ""
            rows = view.records(current_id, conv[6:] if conv.startswith("group:") else "")
            current = rows[0] if len(rows) == 1 else {"user_id": current_id}
            facts.append("- 当前交互用户：%s%s" % (self._who_label(current), "（即资料对象）" if current_id == rel["user_id"] else "（不是资料对象）"))
        facts.extend(view.facts(rel, detail=True))
        event_text = view.event_text(rel, 5, 180)
        from .prompt_store import get_store
        return get_store(getattr(world, "cfg", None)).render("tools/who_is.md", subject=subject,
            scope=self._who_scope(rel), character=character, queried_at=local_time(datetime.now().astimezone()),
            facts="\n".join(facts), tags=self._who_list(rel.get("tags"), 6, 160),
            notes=self._who_list(rel.get("notes"), 8, 120, recent=True),
            events=event_text)

    def _group_of(self, query: str) -> Optional[str]:
        query = (query or "").strip()
        if not query:
            conv = (self.ctx or {}).get("conversation") or ""
            return conv[6:] if conv.startswith("group:") else None
        if self.ids:
            gid = self.ids.group_of(query)
            if gid:
                return gid
        return self.groups.find(query) if self.groups else None

    def _group_info(self, query: str) -> str:
        if self.groups is None:
            return "现在看不了群"
        gid = self._group_of(query)
        if not gid:
            return "没有这个群"
        item = self.groups.ensure(gid)
        code = self.ids.group_code(gid) if self.ids else ""
        lines = ["%s%s（%d 人，privacy：%s）" % (
            self.groups.name_of(gid), (" " + code) if code else "",
            len(item.get("members") or {}), item.get("privacy") or "private")]
        if item.get("tags"):
            lines.append("标签：" + "、".join(item["tags"][:6]))
        if item.get("notes"):
            lines.append("印象：" + "；".join(item["notes"][-5:]))
        rows = self.groups.messages(gid, limit=5)
        if rows:
            def show(r):
                rel = self.relations.get(r.get("member") or "") or {}
                name = rel.get("nickname") or r.get("name") or "有人"
                code = self.ids.person_code(r["member"]) if (self.ids and rel) else ""
                return name + ((" " + code) if code else "")
            lines.append("最近：" + "；".join("%s：%s" % (show(r), (r.get("text") or "")[:40])
                                            for r in rows))
        return "\n".join(lines)

    def _note_group(self, args: dict) -> str:
        if self.groups is None:
            return "现在看不了群"
        gid = self._group_of(args.get("query") or "")
        if not gid:
            return "没有这个群"
        item = self.groups.ensure(gid)
        tags = args.get("tags") or []
        if tags:
            merged = list(dict.fromkeys((item.get("tags") or []) + [str(t)[:12] for t in tags]))
            item["tags"] = merged[-6:]
        note = (args.get("note") or "").strip()
        if note:
            notes = item.setdefault("notes", [])
            notes.append(note[:80])
            item["notes"] = notes[-5:]
        self.groups.save()
        return "记下了：%s" % self.groups.name_of(gid)

    def _outbound_target(self, who: str) -> Optional[str]:
        if not who:
            target = self.reply_to
        elif ":" in who:
            # 显式地址直接校验，旧的 group: 地址也不会转发到默认渠道。
            target = who
        else:
            target = self._resolve(who)
            if target and target == self.ctx.get("conversation"):
                target = self.reply_to
            elif target:
                target = (self.state.data.get("reply_routes") or {}).get(target, target)
        if target and self.validate_target is not None:
            self.validate_target(target)
        return target

    def _message_conversation(self, target):
        if target == self.reply_to:
            return self.ctx.get("conversation") or self.ctx.get("user_id") or ""
        return next((key for key, address in (self.state.data.get("reply_routes") or {}).items()
                     if address == target), "")

    def _read_messages(self, where, limit, mark_read):
        """统一当前/指定会话的查阅；只有显式要求才更新已读，历史查询不产生副作用。"""
        conv = self._resolve(where) if where else self.ctx.get("conversation") or self.ctx.get("user_id") or ""
        if not conv:
            return "想不起来这是谁" if where else "当前没有可查阅的会话，请填写 where 指定联系人或群"
        head = ""
        if conv.startswith("group:"):
            if self.groups is None:
                return "现在看不了群"
            gid = self.groups.find(conv)
            if not gid:
                return "不知道是哪个群"
            conv = "group:" + gid
            head = "群：%s（privacy：%s）\n" % (self.groups.name_of(gid),
                    (self.groups.get(gid) or {}).get("privacy") or "private")
            unread = self.groups.unread(gid, limit=limit) if mark_read else []
            incoming = unread or self.groups.messages(gid, limit=limit)
            rows = [dict(ts=row.get("ts"), kind="msg", text=row.get("text"),
                         meta={"who": self._group_name(row)}) for row in incoming]
            if not unread:
                history = self.memory.chat_log(conv, limit=limit)
                # 群流水覆盖尚未进入角色会话的消息；聊天库补充角色回复，避免重复展示入站消息。
                rows.extend(row for row in history if not incoming or row.get("kind") == "say")
                rows = sorted(rows, key=lambda row: row.get("ts") or "")[-limit:]
            if mark_read:
                self.groups.mark_read(gid)
        else:
            rows = self.memory.chat_log(conv, limit=limit)
            if mark_read and self.relations.get(conv):
                self.relations.mark_read(conv)
        if not rows:
            return head + "翻不到前面的聊天"
        from .faces import render as render_faces
        lines = []
        for row in rows:
            who = "角色" if row.get("kind") == "say" else (row.get("meta") or {}).get("who") or "有人"
            lines.append("%s %s：%s" % (format_time(row.get("ts")), who, render_faces(row.get("text") or "")))
        return head + "\n".join(lines)

    def _resolve(self, who: str) -> Optional[str]:
        if not who:
            return None
        low = who.lower()
        if who.startswith("#") and self.ids is not None:
            uid = self.ids.user_of(who)
            if uid:
                return uid
            gid = self.ids.group_of(who)
            if gid:
                return "group:" + gid
        if low in ("group", "群", "群里", "大家"):
            conv = (self.ctx or {}).get("conversation") or ""
            if conv.startswith("group:"):
                return conv
            # 不在群里：只有一个群就用它，没有就明确说
            known = list(getattr(self.groups, "data", {}).keys()) if self.groups else []
            if len(known) == 1:
                return "group:" + known[0]
            return None
        if low.startswith("group:"):
            if self.groups is not None:
                gid = self.groups.find(who)
                return "group:" + gid if gid else "group:" + who[6:]
            return "group:" + who[6:]
        if self.groups is not None:
            gid = self.groups.find(who)
            if gid:
                return "group:" + gid
        for item in self.relations.items:
            name = (item.get("nickname") or "").strip()
            if name and (name == who or who in name or name in who):
                return item.get("user_id")
        if low.startswith("u_") or len(who) > 20:
            return who
        return None


def _normalize_read_messages(args):
    # 保留旧调用的条数截取和默认值，更新已读必须由模型显式传布尔值。
    mark_read = args.get("mark_read", False)
    if type(mark_read) is not bool:
        raise ValueError("mark_read 必须是 true 或 false")
    try:
        limit = max(1, min(100, int(args.get("limit") or 20)))
    except (TypeError, ValueError):
        limit = 20
    return {"where": str(args.get("where") or "").strip(), "limit": limit, "mark_read": mark_read}


def _build_core_tool_registry():
    registry = ToolRegistry()
    handlers = {
        "who_is": lambda box, args: box._who_is(args["query"]),
        "read_messages": lambda box, args: box._read_messages(**args),
        "send_message": Toolbox._send_message,
        "speak_out": Toolbox._speak_out,
        "make_face": Toolbox._make_face,
        "system_wait": Toolbox._system_wait,
        "defer_reply": Toolbox._defer,
        "think": Toolbox._think,
        "remember": Toolbox._remember,
        "write_room_file": Toolbox._write_room_file,
        "mkdir_room": Toolbox._mkdir_room,
        "move_room_file": Toolbox._move_room_file,
        "delete_room_file": Toolbox._delete_room_file,
        "set_position": Toolbox._set_position,
        "set_mood": Toolbox._set_mood,
        "update_task": Toolbox._update_task,
        "note_relationship": Toolbox._note_relationship,
        "item_rename": Toolbox._item_rename,
        "item_move": Toolbox._item_move,
        "item_check": Toolbox._interact_with_item,
        "item_use": lambda box, args: box._interact_with_item(args, use=True),
        "set_user_blocked": Toolbox._set_user_blocked,
        "set_dnd": Toolbox._set_dnd,
        "note_group": Toolbox._note_group,
        "item_spawn": Toolbox._item_spawn,
        "item_combine": Toolbox._item_combine,
        "item_split": Toolbox._item_split,
        "add_buff": Toolbox._add_buff,
        "adjust_relationship": Toolbox._adjust_relationship,
        "recall": Toolbox._recall,
        "read_room_file": lambda box, args: box.room.read(args["path"]),
        "check_room": lambda box, args: box.room.check_path(args.get("path") or ""),
        "search_room": lambda box, args: box.room.search(args.get("keyword", "")),
        "search_history": Toolbox._search_history,
        "see_image": lambda box, args: box._see_image(args.get("target") or ""),
        "help": lambda box, args: box._help(args.get("query") or ""),
        "group_info": lambda box, args: box._group_info(args.get("query") or ""),
    }
    normalizers = {
        "who_is": lambda args: dict(args, query=args.get("query") or ""),
        "read_messages": _normalize_read_messages,
    }
    # 保留原有场景的模型可见范围。移动和改名在效果场景可通过旧调用执行。
    scene_errors = {"add_buff": "未执行：只有物品效果执行场景可以添加 buff。",
                    "item_spawn": "现在不能造物品"}
    for row in _BUILTIN_SCHEMAS:
        function = row["function"]
        name = function["name"]
        normalize = normalizers.get(name)
        hidden_in = frozenset({"effect"}) if name in ("item_move", "item_rename") else frozenset()
        spec = {"description": function["description"], "parameters": function["parameters"], "handler": handlers[name]}
        if name in scene_errors:
            spec["scenes"] = ["effect"]
        registry.register(None, name, spec, normalize=normalize,
                          validate_arguments=normalize is not None, hidden_in=hidden_in,
                          scene_error=scene_errors.get(name, ""))

    # 兼容旧调用名，隐藏入口不出现在模型工具列表中。
    registry.register(None, "say", {"description": "旧版当前对象发言", "parameters": {"type": "object"},
                                    "handler": lambda box, args: box._send_message(args, legacy_say=True)},
                      validate_arguments=False, hidden_in=None)
    registry.register(None, "say_to", {"description": "旧版指定对象发言", "parameters": {"type": "object"},
                                       "handler": Toolbox._say_to},
                      validate_arguments=False, hidden_in=None)
    return registry


_CORE_TOOL_REGISTRY = _build_core_tool_registry()


def make_tool_registry():
    # 内置定义只校验一次，各 World 独立保存模组注册和覆盖关系。
    return ToolRegistry(originals=_CORE_TOOL_REGISTRY.originals())
