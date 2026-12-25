# -*- coding: utf-8 -*-
"""世界循环：模型推理 + 调工具，说话只是其中一个工具。"""
from __future__ import annotations

import asyncio

import json
import logging
import re
import time
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Awaitable, Callable, Dict, List, Optional, Tuple

from .clock import format_time, human, phase, sleep_mode
from .config import WorldConfig
from .consolidate import Consolidator
from .hourly import Hourly
from .groups import GroupBox
from .group_followup import GroupFollowup
from .deferred_replies import DeferredReplies
from .mods import ModRegistry
from .stack import EVENT_WAIT, Control, Session, MAX_SESSION_DEPTH
from .session_registry import SessionRegistry
from .aliases import AliasBox
from .ids import IdBox
from .scene import SceneBus
from .shutdown import shutdown_step
from .tts import TTS
from .imagestore import ImageStore
from .vlm import VLM
from .commands import CommandRouter, install_defaults
from .message_policy import is_user_blocked
from .llm import LLM
from .memory import Memory, conversation_key
from .memory_maintenance import MemoryMaintenance
from .persona import ensure_card, load_persona
from .prompt_store import PromptStore, describe_tools, get_store
from .prompt import (build_messages, message_delivery_prompt, speech_output_messages,
                     build_group_followup_messages, apply_related_memory)
from .session_context import timestamp, dated, prompt_snapshot, context_start
from .context_config import load as load_context_config, resolve as resolve_context
from .room import Room
from .state import Relationships, State
from .relationship_view import RelationshipView
from .tools import Toolbox, core_schemas
from .trace import Trace, null_trace
from .transport import AddressError

log = logging.getLogger("world")
PAREN = re.compile(r"[（(][^（()）]*[）)]")
SPEECH_ID = re.compile(r"#\s*(?:i[a-z0-9_-]{1,8}(?![a-z0-9_-])|(?:g)?\d{3,4})[，,、\s]*", re.I)
Emitter = Callable[[str, str], Awaitable[None]]
Drain = Callable[[], List[Any]]
MAX_ROUNDS = 15


def _fmt_args(args: Dict[str, Any]) -> str:
    try:
        return json.dumps(args, ensure_ascii=False, separators=(",", ":"))
    except Exception:
        return str(args)


def strip_ids(text: str) -> str:
    """说话时不要把内部短 ID 念出来。"""
    cleaned = SPEECH_ID.sub("", text or "")
    cleaned = re.sub(r"[ \t]{2,}", " ", cleaned)
    return cleaned.strip(" ，、")


def strip_paren(text: str) -> str:
    cleaned = PAREN.sub("", text or "").strip()
    return re.sub(r"[ \t]{2,}", " ", cleaned)


def format_batch(messages: List[Any]) -> Tuple[str, int, str]:
    """把合并后的若干条消息拼成一段，返回 (文本, 条数, 提醒)。"""
    lines: List[str] = []
    speakers = set()
    for item in messages:
        name = getattr(item, "nickname", "") or "有人"
        speakers.add(name)
        text = (getattr(item, "text", "") or "").strip()
        if text:
            lines.append("[%s] %s：%s" % (timestamp(getattr(item, "ts", None)), name, text))
    noisy = ""
    if len(lines) >= 3:
        noisy = "群里好几个人几乎同时说，挺乱的" if len(speakers) > 1 else "同一个人连着发了好多条"
    return "\n".join(lines), len(messages), noisy


class World:
    def __init__(self, cfg: WorldConfig, emitter: Optional[Emitter] = None,
                 trace: Optional[Trace] = None, *, mod_root: Optional[Path] = None,
                 validate_target=None):
        self.cfg = cfg
        cfg.ensure_dirs()
        ensure_card(cfg)
        persona = load_persona(cfg.persona_file)
        cfg._prompts = PromptStore(cfg.prompts_dir)
        self.sessions = SessionRegistry()
        self.state = State(cfg.world_file, getattr(cfg, "buff_settings", None))
        self.state.load()
        self.deferred_replies = DeferredReplies(self.state)
        self.group_followup = GroupFollowup()
        self.memory = Memory(cfg.brain_dir)
        self.context_settings = load_context_config()
        from .fallback import load_settings as load_fallback_settings
        self.fallback_settings = load_fallback_settings()
        cfg._context_policy = self.context_settings
        self.context_effective = {}
        self.room = Room(cfg.room_dir)
        self.relations = Relationships(cfg.relations_file)
        self.relations.load()
        self.llm = LLM(cfg)
        self._scene_models = {}
        self.persona = persona
        self.trace = trace or null_trace()
        self.emitter = emitter or self._console_emit
        self.validate_target = validate_target
        self.groups = GroupBox(cfg.brain_dir)
        self.aliases = AliasBox(cfg.brain_dir)
        self.ids = IdBox(cfg.brain_dir)
        # 维护与角色执行共用配置/记忆，但不共用流式客户端或角色思考展示。
        self.memory_llm = LLM(cfg)
        self.hourly = Hourly(cfg, self.memory, self.memory_llm, null_trace(),
                             self.groups, self.relations, ids=self.ids)
        self.consolidator = Consolidator(cfg, self.memory, self.memory_llm, null_trace(),
                                        self.groups, self.relations, self.ids)
        self.maintenance = MemoryMaintenance(self)
        self.scene = SceneBus()
        self.tts = TTS(cfg)
        from .speech import SpeechService
        from .voice import VoiceService
        self.speech = SpeechService(self)
        self.voice = VoiceService(self)
        self.vlm = VLM(cfg)
        self.images = ImageStore(cfg.image_dir, vlm=self.vlm,
                                 daily_limit=cfg.vlm_daily_limit)
        self.room.images = self.images
        self.room.ensure_scene_files()
        self.relations.owner = cfg.owner_id
        for rel in self.relations.items:
            if rel.get("user_id"):
                self.ids.person_no(rel["user_id"])
        for gid in self.groups.data:
            self.ids.group_no(gid)
        self.mods = ModRegistry(mod_root or Path(cfg.brain_dir).parent / "mod", self)
        self.mods.load()
        cfg._prompts = PromptStore(cfg.prompts_dir, self.mods.prompt_roots)
        self.mods.validate_prompt_files(cfg._prompts)
        for mod_name, image_root in getattr(self.mods, "images", {}).items():
            self.images.mount(mod_name, image_root)
        self.scheduler = None
        self.pending_hang = None
        self.commands = CommandRouter(cfg, self)
        install_defaults(self.commands)
        self.mods.register_commands(self.commands)

    def execution_settings(self, scene="", task=None):
        return resolve_context(self.context_settings, scene, task)

    def reload_context(self):
        # 完整校验后一次替换；进行中的 HTTP 请求仍使用发出时的参数。
        settings = load_context_config()
        self.context_settings = settings
        self.cfg._context_policy = settings
        return settings

    def reload_persona(self):
        # 同步完成所有读取和校验后再替换，无 await，其他 Session 看不到半套配置。
        persona = load_persona(self.cfg.persona_file)
        prompts = PromptStore(self.cfg.prompts_dir, self.mods.prompt_roots)
        self.mods.validate_prompt_files(prompts)
        describe_tools(core_schemas("effect", self.mods.tools), prompts)
        self.persona = persona
        self.cfg._prompts = prompts
        return persona

    def sleep_enabled(self) -> bool:
        return self.sleep_mode() != "off"

    def sleep_mode(self) -> str:
        return sleep_mode(self.cfg, self.state)

    def sleep_phase(self, now=None) -> str:
        return phase(now or datetime.now().astimezone(), self.cfg.sleep_start,
                     self.cfg.sleep_end, self.sleep_enabled(), self.sleep_mode())

    @staticmethod
    def _mod_active(module) -> bool:
        fn = getattr(module, "is_active", None)
        if callable(fn):
            try:
                return bool(fn())
            except Exception:
                return True
        return True

    def mod_status_lines(self) -> list:
        lines = []
        for module in getattr(self.mods, "mods", {}).values():
            fn = getattr(module, "status_lines", None)
            if not callable(fn):
                continue
            try:
                rows = fn() or []
            except Exception:
                continue
            for row in rows:
                text = str(row).strip()[:220]
                if text:
                    lines.append(text + "；观测时间：" + timestamp())
                if len(lines) >= 5:
                    return lines
        return lines

    def mod_tool_notes(self) -> dict:
        out = {}
        for mod_name, module in getattr(self.mods, "mods", {}).items():
            if not self._mod_active(module):
                continue
            for name, value in (getattr(module, "TOOL_NOTES", {}) or {}).items():
                out[name] = self._mod_section(mod_name, value)
        return out

    def display_name(self) -> str:
        return str((self.persona or {}).get("name") or "角色")

    def _mod_section(self, name, section):
        if isinstance(section, dict):
            if "file" in section:
                return get_store(self.cfg).render("mods/" + name + "/" + section["file"],
                                                  name=self.display_name())
            return str(section.get("text") or "")
        return str(section)

    def _collect_mod_prompt_sections(self, scene: str, position: str) -> list:
        out = []
        for mod_name, module in getattr(self.mods, "mods", {}).items():
            if position == "top":
                # 动态前缀自行决定是否显示，便于模组描述关闭等运行状态。
                prefix = getattr(module, "prompt_prefix", None)
                if callable(prefix):
                    try:
                        text = prefix(scene)
                        if text:
                            out.append(str(text))
                    except Exception:
                        log.exception("mod prompt_prefix 失败：%s", mod_name)
            if not self._mod_active(module):
                continue
            for section in getattr(module, "GLOBAL_SECTIONS", []) or []:
                if (section.get("position", "body") if isinstance(section, dict) else "body") == position:
                    out.append(self._mod_section(mod_name, section))
            for section in getattr(module, "PROMPT_SECTIONS", []) or []:
                if isinstance(section, dict):
                    if section.get("position", "body") == position and section.get("scene") in (None, "", scene):
                        out.append(self._mod_section(mod_name, section))
                elif position == "body":
                    out.append(self._mod_section(mod_name, section))
        name = self.display_name()
        if position == "body":
            for mod_name, module in (self.mods.mods or {}).items():
                builder = getattr(module, "PROMPT_BUILDER", None)
                if not callable(builder):
                    continue
                try:
                    text = builder(self, scene)
                except Exception:
                    log.exception("mod prompt 失败：%s", mod_name)
                    text = ""
                if text:
                    out.append(str(text))
        return [s.replace("{name}", name) for s in out if s.strip()]

    def mod_prompt_sections(self, scene: str = "") -> list:
        return self._collect_mod_prompt_sections(scene, "body")

    def mod_prompt_prefixes(self, scene: str = "") -> list:
        # 顶部分区独立于普通场景模板，由执行入口在每次重建提示词时重新采集。
        return [{"role": "system", "content": text, "_prompt_section": "mod_prefix"}
                for text in self._collect_mod_prompt_sections(scene, "top")]

    def _schemas(self, scene: str = ""):
        base = describe_tools(core_schemas(scene, self.mods.tools), get_store(self.cfg))
        # 模组工具自带 schema 与说明，不要求写入核心 prompts/tools.json。
        base = self.mods.merge_tool_schemas(base, scene)
        notes = self.mod_tool_notes()
        if not notes:
            return base
        out = []
        for item in base:
            name = (item.get("function") or {}).get("name")
            if name in notes:
                item = json.loads(json.dumps(item))
                item["function"]["description"] = notes[name].replace(
                    "{name}", self.display_name())
            out.append(item)
        return out

    def model_for(self, scene="", session=None):
        """World 共享无状态客户端；具体 Session 自己保留选中的模型配置。"""
        name = getattr(self.cfg, "model_routes", {}).get(scene, self.cfg.default_model_profile)
        if session is not None:
            name = session.bind_model_profile(name)
        return self.model_client(name)

    def model_client(self, name=None):
        """模组辅助请求也复用具名无状态客户端，由 World 统一关闭，不改变 Session 路由。"""
        if not name or name == self.cfg.default_model_profile:
            return self.llm
        if name not in self._scene_models:
            self._scene_models[name] = LLM(self.cfg, profile=name)
        return self._scene_models[name]

    async def close(self) -> None:
        with shutdown_step("后台记忆整理"):
            await self.maintenance.close()
        with shutdown_step("记忆索引"):
            await self.memory.close_search()
        with shutdown_step("语音服务"):
            await self.voice.close()
            await self.speech.close()
        with shutdown_step("模型连接"):
            await self.llm.close()
            await self.memory_llm.close()
            for client in self._scene_models.values():
                await client.close()
            self._scene_models.clear()
        with shutdown_step("记忆存储"):
            self.memory.close()

    # ---------- 对外 ----------
    async def tick(self, now: Optional[datetime] = None, force: bool = False,
                   session=None) -> Dict[str, Any]:
        now = now or datetime.now().astimezone()
        self._roll_day(now)

        if not force and self.sleep_phase(now) == "sleep":
            self.memory.log("sleep", "睡着了", dt=now)
            return {"spoke": 0, "tools": 0, "note": "sleeping"}

        self.trace.event("整点 tick（没人说话）")
        self.memory.expire_tasks()
        self.state.decay(now, sleeping=self.sleep_phase(now) == "sleep")
        self.state.bump("ticks_today")
        self.room.begin_tick(self.cfg.room_tick_bytes)

        messages = build_messages(
            self.cfg, self.persona, self.state, self.relations,
            self.memory, self.room, now, scene="c2c", context_scene="tick",
            groups=self.groups, ids=self.ids,
            mod_status=self.mod_status_lines(),
        )
        result, toolbox, spoke = await self._run(
            messages, ctx={"scene": "tick"}, managed_context=True,
            session=session)

        counters = self.state.data.setdefault("counters", {})
        if spoke:
            if counters.get("proactive_today", 0) >= self.cfg.proactive_daily_max:
                log.info("今天的主动额度用完了，这一拍的话不发了")
            else:
                self.state.bump("proactive_today")
                counters["last_proactive_at"] = now.isoformat()

        self._record(now, "tick", result, toolbox, spoke)
        self.state.data.setdefault("clock", {})["last_tick_at"] = now.isoformat()
        self.state.save()
        return {"spoke": spoke, "tools": len(toolbox.log), "usage": result.get("usage")}

    def create_session(self, job, scheduler, job_id="", round_id="", conv=""):
        """由 mod 提供 SessionFactory；没有则使用通用 Session。"""
        factory = self.mods.session_factory(job.kind)
        if factory is None:
            module = (getattr(self.mods, "mods", {}) or {}).get(job.kind)
            factory = getattr(module, "create_session", None) if module is not None else None
        if callable(factory):
            return factory(self, job, scheduler,
                           job_id=job_id, round_id=round_id, conv=conv)
        from .stack import Session
        return Session(job=job, scheduler=scheduler, job_id=job_id,
                       round_id=round_id, scene=job.kind, conv=conv)

    async def run_scene_job(self, scene: str, payload: Any, session=None) -> Dict[str, Any]:
        """执行 mod 注册的通用场景 job。"""
        builder = self.mods.job_spec(scene)
        if builder is None:
            raise RuntimeError("没有注册场景 job：%s" % scene)
        spec = builder(self, payload) or {}
        messages = spec.get("messages") or []
        now = spec.get("now") or datetime.now().astimezone()
        result, toolbox, spoke = await self._run(
            messages,
            managed_context=True,
            execution_overrides=spec.get("execution_overrides", {
                **({"generation_max_tokens": int(spec["max_tokens"])} if "max_tokens" in spec else {}),
                **({"max_rounds": int(spec["rounds"])} if "rounds" in spec else {})}),
            effort=spec.get("effort"),
            max_tokens=int(spec.get("max_tokens", 2000)),
            ctx=spec.get("ctx") or {"scene": scene},
            rounds=int(spec.get("rounds", MAX_ROUNDS)),
            allow_tools_last=bool(spec.get("allow_tools_last", False)),
            conversation=spec.get("conversation", ""),
            session=session,
            prompt_factory=(lambda: messages.refresh(self)) if hasattr(messages, "refresh") else
                           lambda: (builder(self, payload) or {}).get("messages", []),
        )
        self._record(now, scene, result, toolbox, spoke)
        self.state.save()
        return {"spoke": spoke, "tools": len(toolbox.log),
                "usage": result.get("usage")}

    async def on_message(self, user_id: str, text: str, nickname: str = "",
                         scene: str = "c2c", now: Optional[datetime] = None,
                         reply_to: str = "", session=None) -> Dict[str, Any]:
        from .scheduler import IncomingMessage

        return await self.on_batch(
            [IncomingMessage(user_id, text, nickname, scene, reply_to or user_id)],
            now=now, session=session)

    def observe_group_member(self, group_id: str, user_id: str, name: str) -> None:
        """群成员和关系属于 World，渠道只提供观察到的身份。"""
        item = self.groups.ensure(group_id)
        item.setdefault("members", {})[user_id] = name
        self.groups.save()
        try:
            row = self.relations.touch_member(group_id, user_id, name)
            if int(row.get("msg_count") or 0) % 20 == 0:
                self.relations.save()
        except Exception:
            log.exception("记录群成员关系失败")

    async def on_batch(self, batch: List[Any], drain: Optional[Drain] = None,
                       now: Optional[datetime] = None, session=None) -> Dict[str, Any]:
        # 排队后才被屏蔽的用户同样丢弃，避免旧队列在恢复时继续触发模型或写流水。
        batch = [item for item in batch if not is_user_blocked(self, item.user_id)]
        now = now or datetime.now().astimezone()
        self._roll_day(now)
        if not batch:
            return {"spoke": 0, "tools": 0}

        first = batch[0]
        user_id = first.user_id
        scene = first.scene
        history_conversation = getattr(first, "history_conversation", "") or first.conv
        conversation = conversation_key(user_id, history_conversation, scene)
        nickname = first.nickname
        gid = conversation.removeprefix("group:") if scene == "group" else ""
        reply_to = first.reply_to or user_id
        # 会话键与发送地址分开保存，供主动回复查找已知目标。
        if first.reply_to:
            try:
                if self.validate_target is not None:
                    self.validate_target(first.reply_to)
            except AddressError:
                pass
            else:
                self.state.data.setdefault("reply_routes", {})[conversation] = first.reply_to

        if self.mods.scene_flags(scene).get("skip_relationship"):
            rel = {}
        else:
            self.ids.person_no(user_id)
            rel = self.relations.touch(user_id, nickname, scene, gid=gid)
            self.relations.save()
        # 已知的人用她记得的名字（群里 QQ 昵称可能是 Fenger）
        nickname = rel.get("nickname") or nickname
        try:
            self.mods.notify("on_job_start", {
                "world": self, "user_id": user_id, "nickname": nickname,
                "scene": scene, "conversation": conversation,
                "text": "\n".join(getattr(i, "text", "") for i in batch),
            })
        except Exception:
            log.exception("job_start 钩子失败")
        relation_view = RelationshipView(self.relations)
        for item in batch:
            records = relation_view.records(getattr(item, "user_id", ""), gid)
            known = records[0] if len(records) == 1 else None
            if known and known.get("nickname"):
                item.nickname = known["nickname"]

        incoming, count, noisy = format_batch(batch)
        self.trace.event("%s %s：%s%s" % (
            "群" if scene == "group" else "私聊",
            nickname or (rel.get("nickname") or user_id[:8]),
            incoming.replace("\n", " / ")[:60],
            "（%d 条）" % count if count > 1 else ""))

        self.state.decay(now, sleeping=self.sleep_phase(now) == "sleep")
        self.room.begin_tick(self.cfg.room_tick_bytes)

        now_phase = self.sleep_phase(now)
        wake_count = 0
        if now_phase == "sleep":
            counters = self.state.data.setdefault("counters", {})
            night_key = (now - timedelta(days=1) if now.hour < self.cfg.sleep_end
                         else now).strftime("%Y-%m-%d")
            if counters.get("sleep_night") != night_key:
                counters["sleep_night"] = night_key
                counters["sleep_wakes"] = 0
            counters["sleep_wakes"] = int(counters.get("sleep_wakes", 0)) + 1
            wake_count = counters["sleep_wakes"]

        # 补充历史只认渠道的真实 @；批次边界固定在最早输入之前，恢复时不把后续消息当旧历史。
        group_trigger = None
        if scene == "group" and any(getattr(item, "mention", False) for item in batch):
            group_trigger = {
                "users": list(dict.fromkeys(item.user_id for item in reversed(batch) if getattr(item, "mention", False)))[:3],
                "before": datetime.fromtimestamp(min(item.ts for item in batch)).astimezone().isoformat(),
                "message_ids": [str(item.message_id) for item in batch if getattr(item, "message_id", "")],
            }
        messages = build_messages(
            self.cfg, self.persona, self.state, self.relations,
            self.memory, self.room, now, scene=scene,
            contact_id=user_id, nickname=nickname,
            contact_ids=list(dict.fromkeys(item.user_id for item in batch)),
            group_trigger=group_trigger,
            incoming=incoming, incoming_count=count, noisy=noisy,
            conversation=conversation,
            groups=self.groups,
            ids=self.ids,
            extra_sections=lambda: self.mod_prompt_sections(scene),
            phase=now_phase, wake_count=wake_count,
            mod_status=self.mod_status_lines(),
        )
        ctx = {"user_id": user_id, "scene": scene, "reply_to": reply_to,
               "contact_ids": list(dict.fromkeys(item.user_id for item in batch)),
               "group_trigger": group_trigger,
               "conversation": conversation}
        result, toolbox, spoke = await self._run(
            messages, ctx=ctx, managed_context=True,
            drain=drain, conversation=conversation, now=now, session=session)

        counters = self.state.data.setdefault("counters", {})
        counters["last_message_at"] = now.isoformat()
        counters["last_user_id"] = user_id
        counters["last_user_name"] = nickname

        for item in batch:
            self.memory.log("msg", (item.text or "")[:300],
                            {"user_id": item.user_id, "who": item.nickname or "有人",
                             "scene": scene, "conversation": conversation,
                             "message_id": str(getattr(item, "message_id", "") or ""),
                             "mention": bool(getattr(item, "mention", False))},
                            dt=datetime.fromtimestamp(item.ts).astimezone())
        self._record(now, "chat", result, toolbox, spoke,
                     extra={"user_id": user_id, "scene": scene, "count": count})
        self.state.save()

        if gid and spoke:
            self.groups.mark_reply(gid)
            self.groups.mark_read(gid)
            if self.scheduler is not None:
                self.group_followup.schedule(self.scheduler, gid, conversation=conversation, reply_to=reply_to)

        return {"spoke": spoke, "tools": len(toolbox.log), "usage": result.get("usage"),
                "failed": result.get("failed", False), "failure_reason": result.get("failure_reason", ""),
                "fallback_status": result.get("fallback_status", ""),
                "resume_note": dated(
                    "插入会话结束；身份：%s [%s]；会话：%s。\n原始输入：\n%s\n实际发出的回复：\n%s%s" %
                    (nickname, user_id, conversation, incoming,
                     "\n".join(toolbox.reply_receipts()) or "没有发送回复",
                     "\n原任务失败或部分完成；失败收尾不表示已解决。原因：" + result.get("failure_reason", "")
                     if result.get("failed") else ""), "会话结束")}

    async def run_hourly(self, now=None):
        try:
            async with self.maintenance.lock:
                # 复用跨进程整理锁，避免 CLI 夜间整理与后台小时整理同时执行。
                with self.consolidator.lock():
                    return await self.hourly.run(now=now)
        except Exception:
            log.exception("小时整理失败")
            return []

    async def on_group_followup(self, gid: str, count: int, waits: int, *,
                                conversation: str, reply_to: str) -> dict:
        """群里说完话之后的跟进判断：继续 / 再等 / 中止。"""
        followup_settings = self.execution_settings("group_followup")
        rows = [row for row in self.groups.since_reply(gid, limit=max(1, followup_settings["prompt"]["group_chat"]["limit"]))
                if not is_user_blocked(self, row.get("member") or "")]
        if not rows:
            return {"action": "stop", "empty": True, "count": count, "waits": waits}
        if count >= 10:
            self.trace.event("（群里这个话题聊太久了，先停一下）")
            return {"action": "stop", "count": count, "waits": waits}

        def name_of(row):
            rel = self.relations.get(row.get("member") or "")
            return (rel or {}).get("nickname") or row.get("name") or "有人"

        data = {}
        result = {}
        failure = ""
        try:
            messages = build_group_followup_messages(self, gid, rows, conversation)
            # 只读判断也检查提示词、上下文与输出预留，固定人设过大时明确失败。
            from .session_context import slide_context
            prompt = [message for message in messages if message["role"] == "system"]
            history = [message for message in messages if message["role"] != "system"]
            retained, _ = slide_context(history, prompt, [], followup_settings["generation_max_tokens"], followup_settings)
            messages = prompt + retained
            from .session_context import estimate_tokens
            self.context_effective["group_followup"] = dict(followup_settings,
                estimated_input=estimate_tokens(messages), request_at=timestamp())
            self._dump_prompt({"scene": "group_followup", "conversation": conversation}, messages)
            try:
                model = self.model_for("group_followup")
                callbacks = {}
                if isinstance(model, LLM):
                    callbacks = dict(on_content=getattr(self.trace, "content", None),
                                     on_output_end=getattr(self.trace, "end_output", None))
                result = await model.turn(messages, max_tokens=followup_settings["generation_max_tokens"],
                                          on_reasoning=self.trace.reasoning, **callbacks)
            finally:
                # 流式思考先收尾再打印结果，避免状态日志接在半行思考后面。
                self.trace.end_reasoning()
            for key in ("profile", "protocol", "budget_scope"):
                if key in result:
                    self.context_effective["group_followup"][key] = result[key]
            log.info("群跟进 LLM 返回：conv=%s finish=%s usage=%s content_chars=%d request=%s",
                     conversation, result.get("finish"), result.get("usage") or {},
                     len(result.get("content") or ""), result.get("request_id", ""))
            if result.get("finish") in ("length", "interrupted"):
                failure = "生成额度耗尽" if result["finish"] == "length" else "生成被中断"
                raise ValueError(failure)
            raw = (result.get("content") or "").strip()
            s, e = raw.find("{"), raw.rfind("}")
            if s < 0 or e < s:
                failure = "未返回完整决策 JSON"
                raise ValueError(failure)
            data = json.loads(raw[s:e + 1])
            if not isinstance(data, dict) or data.get("action") not in ("continue", "wait", "stop"):
                failure = "决策 action 无效"
                raise ValueError(failure)
        except Exception as exc:
            # 失败与模型主动停止分开；不把失败正文或群消息写进错误日志。
            from .session_context import ContextBudgetError
            failure = failure or ("上下文预算失败：" + str(exc) if isinstance(exc, ContextBudgetError)
                                  else "请求或解析失败（%s）" % type(exc).__name__)
            log.warning("群跟进判断失败：conv=%s reason=%s", conversation, failure)
            return {"action": "failed", "reason": failure, "count": count, "waits": waits + 1}
        action = data["action"]
        log.info("群跟进判断完成：conv=%s action=%s", conversation, action)


        if action == "continue":
            from .scheduler import IncomingMessage
            text = "\n".join("%s：%s" % (name_of(r), r.get("text") or "")
                              for r in rows[-8:])
            last = rows[-1]
            self.groups.mark_reply(gid)
            self.groups.mark_read(gid)
            if self.scheduler is not None:
                await self.scheduler.submit(IncomingMessage(
                    user_id=last.get("member") or "member",
                    text="（群里又说了几句）\n" + text,
                    nickname=name_of(last),
                    scene="group",
                    reply_to=reply_to,
                    conversation=conversation))
            return {"action": "continue", "count": count + 1, "waits": 0}
        return {"action": action, "count": count, "waits": waits + 1}

    def effect_prompt(self, text: str, item_name: str = "",
                      item_path: str = "") -> str:
        """物品效果的系统提示（也供 prompt 预览页使用）。"""
        folder = ""
        if item_path and "/" in item_path:
            folder = item_path.rsplit("/", 1)[0]
        return get_store(self.cfg).render(
            "item_effect.md", item_name=item_name or "某个物品",
            folder=folder or "房间", effect=text)

    async def _run_effect_body(self, messages, folder, item_name, item_path, session=None):
        result, toolbox, spoke = await self._run(
            messages, managed_context=True,
            ctx={"scene": "effect", "effect_folder": folder,
                 "effect_item": item_name, "effect_item_path": item_path},
            session=session)
        parts = []
        if spoke:
            parts.append("实际发言 %d 句" % spoke)
        receipts = getattr(toolbox, "effect_results", [])
        omitted = getattr(toolbox, "effect_results_total", len(receipts)) - len(receipts)
        if omitted:
            parts.append("另有 %d 项工具回执未展开，不能据此推定所有步骤成功。" % omitted)
        if receipts:
            parts.append("效果执行回执（以各项结果为准）：\n" + "\n".join(receipts))
        if result.get("finish") in ("length", "interrupted", "turn_interrupted"):
            parts.append("效果执行被截断或中断，未确认的步骤不能当作已经发生。")
        text = "\n".join(parts) or "未产生可确认的效果：没有实际工具执行记录。"
        return text[:4000] + ("\n…（执行回执已节选）" if len(text) > 4000 else "")

    async def run_effect(self, text: str, item_name: str = "",
                         item_path: str = "", session=None) -> str:
        folder = item_path.rsplit("/", 1)[0] if item_path and "/" in item_path else ""
        messages = build_messages(
            self.cfg, self.persona, self.state, self.relations,
            self.memory, self.room, datetime.now().astimezone(),
            scene="effect", incoming="执行这个效果。",
            groups=self.groups, ids=self.ids,
            extra_sections=lambda: self.mod_prompt_sections("effect") + [
                self.effect_prompt(text, item_name, item_path)],
            mod_status=self.mod_status_lines())
        parent = session
        scheduler = getattr(self, "scheduler", None)
        if parent is None or scheduler is None:
            return await self._run_effect_body(messages, folder, item_name, item_path)
        if parent.depth >= MAX_SESSION_DEPTH:
            return "效果无法执行：Session 深度超过 %d" % MAX_SESSION_DEPTH
        from types import SimpleNamespace
        child = Session(job=SimpleNamespace(kind="effect"))
        return await parent.run_child(child, lambda s: self._run_effect_body(
            messages, folder, item_name, item_path, session=s))

    async def on_resume(self, conv: str, reason: str = "", session=None) -> Dict[str, Any]:
        """之前挂起等的事，现在有人说话了：接着办。"""
        self.trace.event("挂起的事继续了：%s" % (reason or "有人说话"))
        messages = build_messages(
            self.cfg, self.persona, self.state, self.relations,
            self.memory, self.room, datetime.now().astimezone(),
            scene="resume", conversation=conv, incoming="挂起的事可以继续了：" + reason,
            groups=self.groups, ids=self.ids,
            extra_sections=lambda: self.mod_prompt_sections("resume") + [
                get_store(self.cfg).render("scenes/resume.md", name=self.display_name())],
            mod_status=self.mod_status_lines())
        result, toolbox, spoke = await self._run(
            messages, managed_context=True,
            ctx={"scene": "resume", "conversation": conv,
                 "reply_to": (self.state.data.get("reply_routes") or {}).get(conv, conv)},
            session=session)
        self._record(datetime.now().astimezone(), "resume", result, toolbox, spoke,
                     extra={"conversation": conv})
        self.state.save()
        return {"spoke": spoke, "tools": len(toolbox.log)}

    async def on_defer(self, user_id: str, note: str = "",
                       now: Optional[datetime] = None, session=None, *,
                       reply_to: str = "", conversation: str = "") -> Dict[str, Any]:
        target = reply_to or user_id or ""
        try:
            if self.validate_target is not None:
                self.validate_target(target)
        except AddressError as exc:
            log.warning("跳过不可送达的延迟回复：%s", exc)
            return {"spoke": 0, "tools": 0, "error": str(exc)}
        conversation = conversation or user_id
        is_group = conversation.startswith("group:")
        now = now or datetime.now().astimezone()
        self._roll_day(now)
        self.trace.event("约定的时间到了")
        self.state.decay(now, sleeping=self.sleep_phase(now) == "sleep")
        self.room.begin_tick(self.cfg.room_tick_bytes)

        messages = build_messages(
            self.cfg, self.persona, self.state, self.relations,
            self.memory, self.room, now, scene="group" if is_group else "c2c",
            contact_id=user_id, conversation=conversation,
            defer=note or "（没什么特别的）", context_scene="defer",
            groups=self.groups, ids=self.ids,
            mod_status=self.mod_status_lines(),
        )
        result, toolbox, spoke = await self._run(
            messages, managed_context=True,
            ctx={"user_id": user_id, "_context_scene": "defer", "scene": "group" if is_group else "defer",
                 "reply_to": target, "conversation": conversation}, session=session)
        self._record(now, "defer", result, toolbox, spoke, extra={"user_id": user_id})
        self.state.save()
        return {"spoke": spoke, "tools": len(toolbox.log), "usage": result.get("usage")}

    async def night(self, day: Optional[datetime] = None) -> Dict[str, Any]:
        """整理 day 那一天的记忆（默认今天）。"""
        day = day or datetime.now().astimezone()
        async with self.maintenance.lock:
            result = await self.consolidator.run(day)
        if not result.get("skipped"):
            if self.sleep_enabled():
                self.state.set_mood(valence=50, energy=15, irritation=0,
                                    label="困了", reason="该睡了")
            self.state.data.setdefault("clock", {})["last_night"] = day.strftime("%Y-%m-%d")
            self.state.save()
        return result

    def consolidation_needed(self, day: datetime) -> bool:
        return self.consolidator.needs(day)

    # ---------- 内部 ----------
    async def _run(self, messages, session=None, **kwargs):
        from .fallback import FallbackState, failure_reason, interrupted, run_fallback, packet, compact_packet
        policy = self.fallback_settings
        ctx = kwargs.get("ctx") or {}
        enabled = policy["enabled"] and ctx.get("scene") in policy["scenes"]
        recovery = FallbackState() if enabled else None
        if session is not None:
            # 语音 Session 可以有多轮讲话；每轮独立拥有一次收尾机会。
            session.fallback_state = recovery
        self.scene.emit("thinking", on=True)
        answer = None
        error = None
        try:
            try:
                answer = await self._run_inner(messages, session=session, _fallback_state=recovery, **kwargs)
                result = answer[0]
                reason = failure_reason(result=result)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                # 仅准备完正常提示词与工具环境后才能收尾；初始化错误仍按原错误路径报告。
                if recovery is None or recovery.toolbox is None or not recovery.raw_prompt or interrupted(session):
                    raise
                reason = failure_reason(error=exc)
                error = exc
                result = {}
                log.warning("Session 执行失败：job=%s reason=%s error_type=%s stage=%s",
                            getattr(session, "job_id", ""), reason, type(exc).__name__, recovery.stage)
            if recovery is None or not reason or interrupted(session) or recovery.toolbox.control.signal:
                if answer is not None:
                    return answer
                raise error
            recovery.reason = reason
            try:
                result = await run_fallback(self, recovery, session, ctx, policy)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                recovery.status = "failed"
                # 报错正文不进入下次提示词；不递归收尾，也不再发送第二条固定道歉。
                log.warning("失败收尾终止：job=%s reason=%s error_type=%s",
                            getattr(session, "job_id", ""), reason, type(exc).__name__)
                result = {"finish": "fallback", "failed": True, "failure_reason": reason, "fallback_status": "failed"}
            finally:
                # 后续语音回复轮只继承有上限的失败事实及实际发言，不恢复超大工具组/密文。
                text = compact_packet(packet(recovery, recovery.toolbox, policy), policy["max_packet_chars"])
                recovery.history[:] = [context_start(getattr(session, "context_started_at", recovery.failed_at)),
                    {"role": "user", "content": dated("【上一轮失败收尾记录】\n" + text +
                        "\n收尾状态：" + recovery.status, "失败收尾结束")}]
            log.info("失败收尾结束：job=%s reason=%s status=%s", getattr(session, "job_id", ""), reason, recovery.status)
            return result, recovery.toolbox, recovery.spoke + getattr(recovery.toolbox, "spoken_count", 0)
        finally:
            if recovery is not None:
                recovery.release()
            self.scene.emit("thinking", on=False)

    async def _run_inner(self, messages, effort=None, max_tokens=2500,
                   ctx: Optional[Dict[str, Any]] = None,
                   rounds: int = MAX_ROUNDS,
                   allow_tools_last: bool = False,
                   drain: Optional[Drain] = None,
                   conversation: str = "",
                   now: Optional[datetime] = None,
                   session: Any = None, prompt_factory=None,
                   continue_context=False, managed_context=False, execution_overrides=None,
                   _fallback_state=None) -> Tuple[Dict[str, Any], Toolbox, int]:
        control = session.control if session is not None else Control()
        toolbox = Toolbox(self.state, self.room, self.memory, self.relations, ctx=ctx)
        toolbox.side_runner = lambda *a, **kw: self.run_effect(*a, session=session, **kw)
        toolbox.groups = self.groups
        toolbox.mods = self.mods
        toolbox.control = control
        toolbox.ids = self.ids
        toolbox.images = self.images
        toolbox.scene = self.scene
        toolbox.trace = self.trace
        toolbox.tts = self.tts
        toolbox.item_path = (ctx or {}).get("effect_item_path", "")
        toolbox.world = self
        toolbox.validate_target = self.validate_target
        ctx = ctx or {}
        fixed_max_tokens, fixed_rounds = max_tokens, rounds
        policy_snapshot = self.context_settings
        settings = self.execution_settings(ctx.get("_context_scene") or ctx.get("scene", ""), execution_overrides)
        if managed_context:
            max_tokens, rounds = settings["generation_max_tokens"], settings["max_rounds"]
        if session is None:
            session = getattr(control, "session", None)
        model = self.model_for(ctx.get("_model_scene") or ctx.get("scene", ""), session=session)
        initial_system = [dict(m) for m in messages if m.get("role") == "system"]
        initial_prompt_at = getattr(messages, "updated_at", timestamp())
        refresh = getattr(messages, "refresh", None)
        if prompt_factory is None and callable(refresh):
            prompt_factory = lambda: refresh(self)
        if prompt_factory is None:
            # 兼容自定义消息列表：固定任务指令保留，动态世界快照每次重新获取。
            def prompt_factory():
                fresh = build_messages(
                    self.cfg, self.persona, self.state, self.relations,
                    self.memory, self.room, datetime.now().astimezone(),
                    scene=ctx.get("scene", ""), contact_id=ctx.get("user_id", ""),
                    contact_ids=ctx.get("contact_ids"),
                    group_trigger=ctx.get("group_trigger"),
                    conversation=conversation or ctx.get("conversation", ""),
                    groups=self.groups, ids=self.ids, preview=True, rounds=rounds,
                    extra_sections=self.mod_prompt_sections(ctx.get("scene", "")),
                    mod_status=self.mod_status_lines())
                return initial_system + [m for m in fresh if m["role"] == "system"]
        context_at = session.context_started_at if session is not None else timestamp()
        incoming_messages = [dict(m, content=dated(m.get("content", ""), "输入"))
                             for m in messages if m.get("role") != "system"]
        if continue_context and session is not None and session.messages:
            conv = session.messages
            conv.extend(incoming_messages)
        else:
            conv = [context_start(context_at)] + incoming_messages
        toolbox.context_messages = conv
        if _fallback_state is not None:
            _fallback_state.toolbox = toolbox
            _fallback_state.history = conv
            _fallback_state.model = model
            _fallback_state.question = str(incoming_messages[-1].get("content", ""))[:1600] if incoming_messages else ""
        from .session_memory import SessionMemory
        memory_context = session.memory_context if session is not None else SessionMemory()
        memory_ctx = dict(ctx, conversation=conversation or ctx.get("conversation", ""))
        if session is not None:
            session.scene = ctx.get("scene") or session.scene
            session.messages = conv
            session.prompt_factory = prompt_factory
        tools = []
        prompt_messages = initial_system
        raw_prompt_messages = initial_system
        seen_resume = (session.context_resume_version if continue_context else session.resume_version) if session is not None else 0
        pending_tools = False
        deferred_context = []

        def append_context(rows):
            # assistant.tool_calls 必须先获得全部 tool 结果，才能插入恢复/外部消息。
            (deferred_context if pending_tools else conv).extend(rows)

        toolbox.on_delivery = append_context

        def dynamic_prompt_messages():
            from .buffs import prompt_messages as buff_prompt_messages
            return buff_prompt_messages(self.cfg, self.state) + speech_output_messages(self.cfg, self.speech)

        def rebuild_prompt(raw=None, updated_at=None):
            nonlocal prompt_messages, raw_prompt_messages, tools
            if raw is None:
                raw = prompt_factory()
            updated_at = updated_at or getattr(raw, "updated_at", timestamp())
            scene = ctx.get("scene") or (session.scene if session is not None else "")
            raw_prompt_messages = self.mod_prompt_prefixes(scene)
            raw_prompt_messages.extend(dict(m) for m in raw if m.get("role") == "system" and
                                       m.get("_prompt_section") not in ("buffs", "speech_output", "mod_prefix"))
            # 与工具使用同一个默认目标；所有场景和恢复路径都说明实际的文字发送条件。
            raw_prompt_messages.append({"role": "system", "content": message_delivery_prompt(
                self.cfg, toolbox.reply_to, toolbox.validate_target)})
            raw_prompt_messages.extend(dynamic_prompt_messages())
            prompt_messages = prompt_snapshot(raw_prompt_messages, updated_at,
                                              session.name if session is not None else "")
            if session is not None:
                session.prompt_updated_at = updated_at
                session.prompt_messages = prompt_messages
            tools = self._schemas(ctx.get("scene", ""))
            toolbox.prompt_messages = prompt_messages

        def refresh_dynamic_prompt():
            nonlocal raw_prompt_messages, prompt_messages
            sections = ("buffs", "speech_output")
            current = dynamic_prompt_messages()
            previous = [row for row in raw_prompt_messages if row.get("_prompt_section") in sections]
            if current == previous:
                return
            # 只替换动态状态分区；效果及音频接收器的变化在下一次 LLM 请求前可见。
            raw_prompt_messages = [row for row in raw_prompt_messages if row.get("_prompt_section") not in sections] + current
            updated_at = timestamp()
            prompt_messages = prompt_snapshot(raw_prompt_messages, updated_at,
                                              session.name if session is not None else "")
            if session is not None:
                session.prompt_updated_at = updated_at
                session.prompt_messages = prompt_messages
            toolbox.prompt_messages = prompt_messages

        async def refresh_related_memory():
            nonlocal raw_prompt_messages, prompt_messages
            # 通用构建器标记可替换区块；自定义列表由 mod 显式配置后参与，避免改写其固定指令。
            if not memory_context.configured and not any(m.get("_long_memory_block") for m in raw_prompt_messages):
                return
            snapshot = await memory_context.prepare(session, self, conv, memory_ctx, settings)
            fresh = apply_related_memory(raw_prompt_messages, self.cfg, self.memory, settings, snapshot, memory_ctx,
                                         allow_append=memory_context.configured and memory_context.mode != "off")
            if fresh == raw_prompt_messages:
                return
            raw_prompt_messages = fresh
            updated_at = timestamp()
            prompt_messages = prompt_snapshot(raw_prompt_messages, updated_at,
                                              session.name if session is not None else "")
            if session is not None:
                session.prompt_updated_at = updated_at
                session.prompt_messages = prompt_messages
            toolbox.prompt_messages = prompt_messages

        async def checkpoint():
            nonlocal seen_resume
            if session is None:
                return False
            paused = await session.checkpoint()
            changed = paused or seen_resume != session.resume_version
            if changed:
                seen_resume = session.resume_version
                session.context_resume_version = seen_resume
                rebuild_prompt()
                append_context([{"role": "user", "content": dated(
                    "Session 恢复；中断/挂起时间：%s；恢复时间：%s。"
                    "请根据最新提示词、事件及工具结果重新决策，未执行的旧计划已作废。" %
                    (session.interrupted_at, session.resumed_at), "恢复", session.resumed_at)}])
            session.collect_inputs()
            incoming = session.drain_inbox()
            if incoming:
                append_context(incoming)
                changed = True
            return changed

        def capture_recovery():
            if _fallback_state is not None:
                _fallback_state.raw_prompt = list(raw_prompt_messages)
                _fallback_state.settings = settings

        async def refresh_recovery():
            nonlocal pending_tools
            pending_tools = False
            conv.extend(deferred_context)
            deferred_context.clear()
            changed = await checkpoint()
            refresh_dynamic_prompt()
            capture_recovery()
            return changed

        rebuild_prompt(initial_system, initial_prompt_at)
        capture_recovery()
        if _fallback_state is not None:
            _fallback_state.refresh = refresh_recovery
        self._dump_prompt(ctx, prompt_messages + conv)
        log.info("LLM job 开始：job=%s round=%s scene=%s rounds=%d tools=%d",
                 getattr(session, "job_id", ""), getattr(session, "round_id", ""),
                 (ctx or {}).get("scene") or "", rounds, len(tools))
        result: Dict[str, Any] = {}
        spoke = 0
        abort = False
        started = time.time()
        initial_paused = session.paused_seconds if session is not None else 0
        now = now or datetime.now().astimezone()

        index = 0
        while True:
            await checkpoint()
            settings = self.execution_settings(ctx.get("_context_scene") or ctx.get("scene", ""), execution_overrides if managed_context else {
                "generation_max_tokens": fixed_max_tokens, "max_rounds": fixed_rounds})
            if managed_context:
                max_tokens, rounds = settings["generation_max_tokens"], settings["max_rounds"]
            if index >= rounds:
                result = dict(result, finish="round_limit")
                break
            if policy_snapshot is not self.context_settings:
                policy_snapshot = self.context_settings
                rebuild_prompt()
            if session is not None and session.root().turn_interrupt_event.is_set():
                result = dict(result, finish="turn_interrupted")
                break
            if session is not None and session.phase == "finished":
                break
            parked = session.paused_seconds - initial_paused if session is not None else 0
            if time.time() - started - parked > settings["max_seconds"]:
                log.info("超过 %.0fs，提前收工", settings["max_seconds"])
                result = dict(result, finish="time_limit")
                break
            if drain and index > 0:
                extra = [item for item in (drain() or []) if not is_user_blocked(self, item.user_id)]
                if extra:
                    text, count, noisy = format_batch(extra)
                    conv.append({"role": "user", "content": dated(text, "接收")})
                    for item in extra:
                        self.memory.log("msg", (item.text or "")[:300],
                                        {"user_id": item.user_id, "who": item.nickname,
                                         "scene": item.scene, "conversation": conversation},
                                        dt=datetime.fromtimestamp(item.ts).astimezone())
            await refresh_related_memory()
            if session is not None:
                # 检索的最多一秒等待期间也可能收到抢占/结束请求，先回检查点再生成。
                if session.phase == "finished" or session.root().phase == "finished":
                    break
                if session.generation_interrupt().is_set():
                    continue
            refresh_dynamic_prompt()
            capture_recovery()
            if _fallback_state is not None:
                _fallback_state.stage = "context_budget"
            no_tools_last = index == rounds - 1 and not allow_tools_last
            if no_tools_last:
                # 最后一轮说明仍属于提示词，不能越过分隔位置混入历史上下文。
                updated_at = timestamp()
                prompt_messages = prompt_snapshot(
                    raw_prompt_messages, updated_at, session.name if session is not None else "",
                    get_store(self.cfg).render("scenes/last_round.md"))
                if session is not None:
                    session.prompt_updated_at = updated_at
                    session.prompt_messages = prompt_messages
            # 工具结果全部落入上下文后才滑动；同时计入提示词、工具 schema 和输出预留。
            request_tools = None if no_tools_last else tools
            if session is not None:
                dropped = session.slide_context(prompt_messages, request_tools, max_tokens, settings)
            else:
                from .session_context import slide_context
                retained, dropped = slide_context(conv, prompt_messages, request_tools, max_tokens, settings)
                if dropped:
                    conv[:] = retained
            if dropped:
                log.info("Session 上下文滑动：job=%s dropped=%s retained=%s", getattr(session, "job_id", ""), dropped, len(conv))
            request = prompt_messages + conv
            from .session_context import estimate_tokens
            self.context_effective[ctx.get("_context_scene") or ctx.get("scene", "")] = dict(settings,
                estimated_input=estimate_tokens(request, request_tools or []), request_at=timestamp())
            kwargs = dict(tools=None if no_tools_last else tools,
                          effort=effort, max_tokens=max_tokens,
                          on_reasoning=self.trace.reasoning)
            if isinstance(model, LLM):
                kwargs.update(on_content=getattr(self.trace, "content", None),
                              on_output_end=getattr(self.trace, "end_output", None))
            if session is not None and isinstance(model, LLM):
                kwargs["interrupt_event"] = session.generation_interrupt()
            generated_at = timestamp()
            toolbox.prompt_messages = prompt_messages
            self._dump_prompt(ctx, request)
            if _fallback_state is not None:
                _fallback_state.stage = "model_request"
            result = await model.turn(request, **kwargs)
            for key in ("profile", "protocol", "budget_scope"):
                if key in result:
                    self.context_effective[ctx.get("_context_scene") or ctx.get("scene", "")][key] = result[key]
            self.trace.end_reasoning()
            log.info("Session LLM 返回：job=%s round=%d finish=%s tools=%d request=%s",
                     getattr(session, "job_id", ""), index + 1, result.get("finish"),
                     len(result.get("tool_calls") or []), result.get("request_id", ""))
            if result.get("finish") == "length":
                # 截断的工具参数即使看似完整也不能执行；交给有界失败收尾。
                break
            if result.get("finish") == "interrupted":
                if session is not None:
                    session.interrupted_generations.append(dict(result, started_at=generated_at,
                                                                 interrupted_at=timestamp()))
                # 工具参数可能只有半截，只作为历史片段保存，绝不作为工具调用重放。
                conv.append({"role": "user", "content": dated(
                    "生成被中断，以下是未完成、未执行的生成片段：\n" +
                    json.dumps(result, ensure_ascii=False), "流式中断")})
                if session is not None and session.root().turn_interrupt_event.is_set():
                    result["finish"] = "turn_interrupted"
                    break
                await checkpoint()
                continue
            calls = result.get("tool_calls") or []
            assistant = {"role": "assistant", "content": dated(
                "开始生成：%s\n%s" % (generated_at, result.get("content") or ""), "生成完成")}
            if result.get("provider_context"):
                # 原生历史随对应轮次归 Session 所有；恢复和滑动都沿用同一条消息。
                from copy import deepcopy
                assistant["_model_context"] = dict(deepcopy(result["provider_context"]), recorded_at=timestamp())
            if calls:
                assistant["tool_calls"] = calls
            conv.append(assistant)
            pending_tools = bool(calls)
            replan = await checkpoint()
            if not calls:
                if replan:
                    continue
                break
            abort = False
            for call in calls:
                if await checkpoint():
                    replan = True
                name = (call.get("function") or {}).get("name", "")
                began = timestamp()
                if replan or (session is not None and (session.phase == "finished" or
                                                       session.root().turn_interrupt_event.is_set())):
                    output = "未执行：Session 已恢复/收到新信息或已结束，旧计划作废。"
                else:
                    raw = (call.get("function") or {}).get("arguments") or "{}"
                    try:
                        args = json.loads(raw)
                    except ValueError:
                        args = {}
                    if name in ("say", "say_to", "send_message", "speak_out") and args.get("text"):
                        args["text"] = strip_paren(args["text"])
                    if _fallback_state is not None:
                        _fallback_state.stage = "tool:" + name[:60]
                    output = await toolbox.execute(name, args)
                    if _fallback_state is not None:
                        _fallback_state.record(name, output, began, args)
                    self.trace.tool(name, _fmt_args(args), output)
                conv.append({"role": "tool", "tool_call_id": call.get("id") or name,
                             "content": dated("开始时间：%s\n%s" % (began, output), "工具完成")})
                # 发送工具的出站队列也属于本次动作；实际发送完成后才进入抢占检查点。
                spoke += await self._flush_outbox(toolbox)
                if _fallback_state is not None:
                    _fallback_state.spoke = spoke
                if control.signal:
                    signal_context = []
                    abort = await self._handle_signal(signal_context, control)
                    append_context(signal_context)
                    if await checkpoint():
                        replan = True
                    if abort:
                        replan = True
                if await checkpoint():
                    replan = True
            pending_tools = False
            conv.extend(deferred_context)
            deferred_context.clear()
            spoke += await self._flush_outbox(toolbox)
            if _fallback_state is not None:
                _fallback_state.spoke = spoke
            if abort or (session is not None and session.phase == "finished"):
                break
            if session is not None and session.root().turn_interrupt_event.is_set():
                result["finish"] = "turn_interrupted"
                break
            if not replan:
                index += 1
        spoke += await self._flush_outbox(toolbox)
        if _fallback_state is not None:
            _fallback_state.spoke = spoke
        spoke += getattr(toolbox, "spoken_count", 0)
        return result, toolbox, spoke

    async def _handle_signal(self, conv=None, control=None) -> bool:
        """处理 wait / event_wait / hang / return。返回 True 表示本轮结束。"""
        control = control or Control()
        waiting_for_event = control.signal == EVENT_WAIT
        stop = await control.consume()
        if waiting_for_event and control.session is not None:
            note, at = control.session.take_wait_result()
            if note:
                log.info("Session 从事件等待恢复，附带 %d 字符", len(note))
                self.trace.note("【事件恢复】\n" + note)
                if conv is not None:
                    conv.append({"role": "user", "content": dated(note, "事件接收", at)})
        return stop

    async def _flush_outbox(self, toolbox: Toolbox) -> int:
        sent = 0
        while toolbox.outbox:
            message = toolbox.outbox.pop(0)
            target, text = message
            metadata = getattr(message, "meta", {})
            text = strip_ids(strip_paren(text))
            if not text:
                continue
            if self.sleep_phase() == "sleep" and len(text) > 40:
                text = text[:40].rstrip("，,。. ") + "…"
            try:
                await self.emitter(target, text)
            except Exception:
                log.exception("发送失败")
                continue
            sent += 1
            if not hasattr(toolbox, "sent_messages"):
                toolbox.sent_messages = []
            receipt = dated("消息已发送至 %s：%s" % (target, text), "发送")
            toolbox.sent_messages.append(receipt)
            callback = getattr(toolbox, "on_delivery", None)
            if callback is not None:
                callback([{"role": "user", "content": receipt}])
            self.trace.say(target, text)
            ctx = toolbox.ctx or {}
            reply_to = ctx.get("reply_to") or ctx.get("user_id") or ""
            if metadata.get("conversation"):
                conv = metadata["conversation"]
            elif target == reply_to:
                conv = ctx.get("conversation") or ""
            else:
                routes = self.state.data.get("reply_routes") or {}
                conv = next((key for key, address in routes.items() if address == target), "")
            # 未知地址仍写流水，但不另造一份会话历史。
            label_target = conv or target
            if label_target.startswith("group:"):
                target_name = (self.groups.name_of(label_target[6:])
                               if self.groups is not None else "群")
            else:
                rel = (self.relations.get(label_target) if self.relations is not None else None) or {}
                target_name = rel.get("nickname") or "对方"
            self.memory.log("say", text[:300],
                            {"target": target, "conversation": conv,
                             "target_name": target_name,
                             "meaning": metadata.get("meaning") or "",
                             "audience": metadata.get("audience") or [],
                             "via": "send_message"})
        return sent

    async def _console_emit(self, target: str, text: str) -> None:
        if self.trace.level == "off":
            print("[%s] → %s：%s" % (
                datetime.now().strftime("%H:%M:%S"), target or "?", text))

    def _dump_prompt(self, ctx: Dict[str, Any], messages: List[Dict[str, str]]) -> None:
        """把每次模型收到的 prompt 原样存下来（默认关闭，SAVE_PROMPTS=true 才写）。"""
        if not self.cfg.save_prompts:
            return
        try:
            now = datetime.now().astimezone()
            path = self.cfg.brain_dir / "prompts" / (now.strftime("%Y-%m-%d") + ".jsonl")
            path.parent.mkdir(parents=True, exist_ok=True)
            entry = {
                "ts": now.isoformat(),
                "scene": ctx.get("scene", ""),
                "conversation": ctx.get("conversation", ""),
                "user_id": ctx.get("user_id", ""),
                "messages": messages,
            }
            with path.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps(entry, ensure_ascii=False) + "\n")
        except Exception:
            log.exception("保存 prompt 失败")

    def _parse_entries(self, text: str) -> List[Dict[str, Any]]:
        raw = (text or "").strip()
        if raw.startswith("```"):
            raw = re.sub(r"^```[a-zA-Z]*\n?", "", raw)
            raw = re.sub(r"\n?```$", "", raw)
        try:
            data = json.loads(raw)
        except ValueError:
            return []
        if isinstance(data, dict):
            data = data.get("items") or data.get("memories") or []
        out = []
        for item in data if isinstance(data, list) else []:
            if isinstance(item, str):
                out.append({"text": item, "weight": 3})
            elif isinstance(item, dict) and item.get("text"):
                out.append(item)
        return out

    def _record(self, now, kind, result, toolbox, spoke, extra=None) -> None:
        usage = result.get("usage") or {}
        entry = {
            "ts": now.isoformat(),
            "completed_at": timestamp(),
            "kind": kind,
            "spoke": spoke,
            "content_leak": (result.get("content") or "")[:200],
            "reasoning": (result.get("reasoning") or "")[:2000],
            "tools": toolbox.log,
            "usage": usage,
            "request_id": result.get("request_id", ""),
            "response_diagnostics": result.get("response_diagnostics") or {},
            "failed": result.get("failed", False),
            "failure_reason": result.get("failure_reason", ""),
            "fallback_status": result.get("fallback_status", ""),
        }
        if extra:
            entry.update(extra)
        path = self.cfg.brain_dir / "audit" / (now.strftime("%Y-%m-%d") + ".jsonl")
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(entry, ensure_ascii=False) + "\n")

        for index, line in enumerate(toolbox.log):
            if line.startswith("think("):
                continue          # 已经作为 kind=think 存过了
            times = getattr(toolbox, "log_times", [])
            at = datetime.fromisoformat(times[index][1]) if index < len(times) else now
            self.memory.log("tool", line[:200], dt=at)

    def _roll_day(self, now: datetime) -> None:
        counters = self.state.data.setdefault("counters", {})
        day = now.strftime("%Y-%m-%d")
        if counters.get("day") != day:
            counters["day"] = day
            counters["ticks_today"] = 0
            counters["proactive_today"] = 0
            self.relations.daily_drift()
            self.relations.save()
