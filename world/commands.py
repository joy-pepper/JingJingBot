# -*- coding: utf-8 -*-
"""聊天命令：% 开头、只给人看、不触发模型、不进聊天记录。

    %whisper 你不见我说话呀~

权限挂在 relationships[].permissions 里，"all" 代表全部。
"""
from __future__ import annotations

import json
import logging
import re
from copy import deepcopy
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

from .config import WorldConfig

log = logging.getLogger("world.cmd")

PREFIX = "%"
ALL = "all"


class Command:
    def __init__(self, name: str, permission: str, description: str,
                 handler: Callable[["CommandRouter", Dict[str, Any]], Optional[str]],
                 silent: bool = False):
        self.name = name
        self.permission = permission
        self.description = description
        self.handler = handler
        self.silent = silent


class CommandRouter:
    def __init__(self, cfg: WorldConfig, world):
        self.cfg = cfg
        self.world = world
        self.commands: Dict[str, Command] = {}

    # ---------- 注册 ----------
    def register(self, name: str, permission: str, description: str,
                 silent: bool = False):
        if not isinstance(name, str) or not re.fullmatch(r"[\w-]+", name):
            raise ValueError("命令名只能包含字母、数字、下划线和连字符")
        key = name.lower()

        def wrapper(fn):
            # 内置命令先注册，mod 不可覆盖同名命令及其权限。
            if key in self.commands:
                raise ValueError(f"命令已注册：%{key}")
            if not isinstance(permission, str) or not permission.strip():
                raise ValueError("必须声明命令权限")
            if not isinstance(description, str) or not description.strip():
                raise ValueError("必须提供命令说明")
            if not callable(fn) or not isinstance(silent, bool):
                raise ValueError("命令处理函数或 silent 选项无效")
            self.commands[key] = Command(key, permission, description, fn, silent=silent)
            return fn
        return wrapper

    # ---------- 解析 ----------
    @staticmethod
    def parse(text: str):
        raw = (text or "").strip(" \t\r\n\u3000")
        if not raw.startswith(PREFIX):
            return None
        body = raw[len(PREFIX):].strip(" \t\r\n\u3000")
        if not body:
            return None
        parts = re.split(r"[ \t\u3000]+", body, 1)
        name = parts[0].strip().lower()
        rest = parts[1].strip() if len(parts) > 1 else ""
        return name, rest

    # ---------- 权限 ----------
    def can(self, user_id: str, permission: str) -> bool:
        rel = self.world.relations.get(user_id)
        if not rel:
            return False
        perms = rel.get("permissions")
        # 权限必须显式配置为文本列表；错误类型不能通过字符串包含判断意外获得 all。
        if not isinstance(perms, list) or any(not isinstance(item, str) for item in perms):
            return False
        if ALL in perms:
            return True
        # all 只代表用户拥有全部权限，命令声明 all 不意味着向所有用户开放。
        return permission in perms

    # ---------- 执行 ----------
    async def handle(self, user_id: str, nickname: str, text: str,
                     channel: str = "web", reply=None) -> bool:
        """返回 True 表示这条消息被命令吃掉了。"""
        from .message_policy import is_user_blocked
        if is_user_blocked(self.world, user_id):
            return True
        parsed = self.parse(text)
        if not parsed:
            return False
        name, args = parsed
        command = self.commands.get(name)
        if command is None:
            return False              # 未注册 → 当普通聊天

        if not self.can(user_id, command.permission):
            self._log(user_id, nickname, channel, name, args, "denied")
            log.info("命令被拒：%s（%s）", name, user_id[:12])
            return True               # 静默吞掉

        try:
            result = command.handler(self, {
                "user_id": user_id, "nickname": nickname,
                "args": args, "channel": channel,
            })
            if hasattr(result, "__await__"):
                result = await result
        except Exception as exc:
            log.exception("命令执行失败：%s", name)
            self._log(user_id, nickname, channel, name, args, "error:%s" % type(exc).__name__)
            return True

        self._log(user_id, nickname, channel, name, args, "ok", result)
        if reply and result and not command.silent:
            out = str(result)
            if hasattr(reply, "__call__"):
                sent = reply(out)
                if hasattr(sent, "__await__"):
                    await sent
        return True

    # ---------- 日志 ----------
    def _log(self, user_id: str, nickname: str, channel: str,
             name: str, args: str, status: str, result: Any = None) -> None:
        try:
            path = self.cfg.brain_dir / "commands.log"
            entry = {
                "ts": datetime.now().astimezone().isoformat(),
                "user_id": user_id,
                "nickname": nickname,
                "channel": channel,
                "command": name,
                "args": (args or "")[:300],
                "status": status,
                "result": str(result)[:200] if result is not None else "",
            }
            path.parent.mkdir(parents=True, exist_ok=True)
            with path.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps(entry, ensure_ascii=False) + "\n")
        except Exception:
            log.exception("写命令日志失败")


def _safe_name(name: str) -> str:
    cleaned = re.sub(r'[\\/:*?"<>|]', "", name or "").strip()
    return cleaned[:40] or "无名物品"


def _unique_path(box: Path, name: str) -> Path:
    """同名物品不覆盖，自动加 _2/_3…"""
    stem = _safe_name(name)
    path = box / (stem + ".item")
    index = 2
    while path.exists():
        path = box / ("%s_%d.item" % (stem, index))
        index += 1
    return path


def _mailbox(router: CommandRouter) -> Path:
    return router.world.room.root / "邮箱"


def _send_item(router: CommandRouter, data: dict, sender: str = "",
               sender_id: str = "", item_id: str = "") -> str:
    from . import items as item_mod

    payload = dict(data or {})
    if sender and not payload.get("from"):
        payload["from"] = sender
    payload.setdefault("created_at", datetime.now().astimezone().isoformat())
    item = item_mod.normalize(payload)
    box = _mailbox(router)
    box.mkdir(parents=True, exist_ok=True)
    # 每次投递是新实例，不能继承模板或用户 JSON 的旧实例身份。
    item["id"] = item_mod.new_id(router.world.room.root)
    path = _unique_path(box, item["name"])
    item_mod.save(path, item)

    # 邮箱台账：谁寄的、寄了什么
    try:
        box = _mailbox(router)
        box.mkdir(parents=True, exist_ok=True)
        ledger = box / "物品记录（自动）.md"
        stamp = datetime.now().astimezone().strftime("%Y-%m-%d %H:%M")
        from . import items as item_mod
        line = "- %s  %s 寄来了「%s」（%s）→ %s" % (
            stamp, sender or "有人", item_mod.label(item), item_mod.describe(item), path.name)
        if item_id:
            line += "（预设 %s）" % item_id
        left = ("无限次" if item["uses"] < 0 else
                ("不可使用" if item["uses"] == 0 else "%d 次" % item["uses"]))
        line += "\n"
        with ledger.open("a", encoding="utf-8") as fh:
            fh.write(line)
    except Exception:
        log.exception("写邮箱台账失败")

    router.world.trace.event("（收到物品）%s" % item_mod.label(item))
    return "mailed:%s %s" % (item["name"], item_mod.short_id(item))


def install_defaults(router: CommandRouter) -> None:
    """注册内置命令。"""

    @router.register("context", "context", "上下文配置：%context reload；%context show [场景]")
    def _context(r, ctx):
        args = ctx["args"].split()
        if args == ["reload"]:
            from config import ConfigError
            try:
                r.world.reload_context()
            except ConfigError as exc:
                return "上下文配置重载失败，保留原配置：%s" % exc
            return "上下文配置已重载，下一次模型请求使用新配置"
        if not args or args[0] == "show" and len(args) <= 2:
            scene = args[1] if len(args) == 2 else ""
            return json.dumps(r.world.execution_settings(scene), ensure_ascii=False, indent=2)
        return "用法：%context reload / %context show [场景]"

    @router.register("set_user_blocked", "set_user_blocked", "设置用户屏蔽：%set_user_blocked 昵称|#编号|内部ID on|off（开启|取消）")
    def _set_user_blocked(r, ctx):
        from .message_policy import resolve_user
        parts = ctx["args"].rsplit(None, 1)
        states = {"on": True, "off": False, "true": True, "false": False}
        if len(parts) != 2 or parts[1].lower() not in states:
            return "用法：%set_user_blocked 昵称|#编号|内部ID on|off；on 开启屏蔽，off 取消屏蔽"
        uid = resolve_user(r.world.relations, r.world.ids, r.world.aliases, parts[0])
        if not uid:
            return "无法唯一确定该用户，请使用 #编号或完整内部用户ID"
        return r.world.relations.set_blocked(uid, states[parts[1].lower()])

    @router.register("help", "help", "查看可用命令：%help；查看单条用法：%help 命令名")
    def _help(r: CommandRouter, ctx: Dict[str, Any]):
        # 使用与执行相同的权限判断，避免帮助页暴露未授权命令。
        allowed = {name: cmd for name, cmd in r.commands.items()
                   if r.can(ctx["user_id"], cmd.permission)}
        name = ctx["args"].lower().removeprefix(PREFIX)
        if name:
            command = allowed.get(name)
            if command is None:
                return "没有可查看的这条命令。发送 %help 查看当前可用命令。"
            return f"%{command.name}：{command.description}"
        commands = "、".join(PREFIX + name for name in sorted(allowed))
        return f"可用命令：{commands}\n发送 %help 命令名查看用法，例如 %help help。"

    @router.register("mail_item", "mail_item", "把一件物品寄到房间邮箱（参数是完整 JSON）")
    async def _mail_item(r: CommandRouter, ctx: Dict[str, Any]):
        payload = (ctx["args"] or "").strip()
        if not payload:
            return None
        try:
            data = json.loads(payload)
        except ValueError:
            return "bad-json"
        if not isinstance(data, dict):
            return "bad-json"
        return _send_item(r, data, ctx.get("nickname") or "",
                          ctx.get("user_id") or "")

    @router.register("mail_item_by_id", "mail_item",
                     "不带参数列出物品模板；寄送：%mail_item_by_id 模板ID [数量]")
    async def _mail_item_by_id(r: CommandRouter, ctx: Dict[str, Any]):
        from . import items as item_mod
        from .item_templates import load_catalog

        presets = load_catalog(r.cfg, r.world.mods, r.world.images)
        parts = (ctx["args"] or "").split()
        if not parts:
            lines = ["可用物品模板"]
            lines.extend(f"{key} — {template.data['name']}（{template.source}）"
                         for key, template in sorted(presets.items()) if not template.error)
            if len(lines) == 1:
                lines.append("暂无可用模板")
            lines.extend(f"不可用 {key}（{template.source}），{template.error}"
                         for key, template in sorted(presets.items()) if template.error)
            lines.append("寄送用法 %mail_item_by_id 模板ID [数量]")
            return "\n".join(lines)
        if len(parts) > 2:
            return "用法 %mail_item_by_id 模板ID [数量]"
        key = parts[0]
        template = presets.get(key)
        if template is None:
            namespace, separator, _ = key.partition(":")
            if separator and namespace in r.world.mods.disabled:
                return f"模板不可用，模组 {namespace} 已禁用"
            if separator and namespace not in r.world.mods.mods:
                return f"模板不可用，模组 {namespace} 未加载"
            file_error = presets.get(namespace + ":*") if separator else None
            file_error = file_error or presets.get("*")
            if file_error is not None:
                return f"无法查找模板 {key}，{file_error.source}，{file_error.error}"
            return f"未知物品模板 {key}，发送 %mail_item_by_id 查看可用模板"
        if template.error:
            return f"模板 {key} 不可用，{template.error}"
        count = 1
        note = ""
        if len(parts) > 1:
            try:
                count = int(parts[1])
            except ValueError:
                return "数量要写数字"
            count = max(1, count)

        # 模板和实例分开，嵌套状态及寄件信息都按本次创建生成。
        base = deepcopy(template.data)
        for field in ("id", "created_at", "seen", "from"):
            base.pop(field, None)
        item = item_mod.normalize(base)
        if item.get("stackable"):
            cap = int(item.get("max_stack") or 99)
            amount = item["amount"] + count - 1
            if amount > cap:
                return "这个最多叠 %d 个" % cap
            payload = deepcopy(base)
            payload["amount"] = amount
            result = _send_item(r, payload, ctx.get("nickname") or "",
                                ctx.get("user_id") or "", item_id=key)
            return "%s x%d" % (result, count)
        if count > 3:
            note = "（不可堆叠，最多 3 个，已按 3 个寄出）"
            count = 3
        results = [_send_item(r, deepcopy(base), ctx.get("nickname") or "",
                       ctx.get("user_id") or "", item_id=key) for _ in range(count)]
        return "mailed:%s x%d%s\n%s" % (item["name"], count, note, "\n".join(results))

    def _target(router: CommandRouter, token: str):
        """返回 ("group", gid) 或 ("user", user_id) 或 (None, None)."""
        gid = router.world.groups.find(token)
        if gid:
            return "group", gid
        for rel in router.world.relations.items:
            name = (rel.get("nickname") or "").strip()
            if name and (name == token or token in name):
                return "user", rel.get("user_id")
        return None, None

    @router.register("speak_speed", "speak_speed",
                     "调整语速：%speak_speed、%speak_speed 1.1（0.6–1.6）")
    async def _speed(r: CommandRouter, ctx: Dict[str, Any]):
        tts = getattr(r.world, "tts", None)
        if tts is None:
            return "现在没有语音"
        arg = (ctx["args"] or "").strip()
        if not arg:
            return "当前语速：%s（speech_rate=%d）" % (
                tts.speed, int(round((tts.speed - 1) * 100)))
        try:
            value = float(arg)
        except ValueError:
            return "用法：%speak_speed 1.1"
        value = max(0.6, min(1.6, value))
        tts.data["speed"] = value
        from .tts import save_config
        save_config(tts.data)
        tts.reload()
        return "语速已设为 %s" % tts.speed

    @router.register("voice", "voice",
                     "切换音色：%voice、%voice 萌丫头、%voice zh_female_...")
    async def _voice(r: CommandRouter, ctx: Dict[str, Any]):
        from .tts import VOICE_CHOICES, voice_name
        tts = getattr(r.world, "tts", None)
        if tts is None:
            return "现在没有语音"
        arg = (ctx["args"] or "").strip()
        if not arg or arg.lower() in ("list", "列表"):
            names = "、".join(VOICE_CHOICES.keys())
            return "当前：%s（%s）\n可选：%s" % (
                voice_name(tts.voice), tts.voice, names)
        voice = VOICE_CHOICES.get(arg) or arg
        if voice not in VOICE_CHOICES.values() and not voice.startswith(("zh_", "ICL_", "S_")):
            return "没这个音色：%s" % arg
        tts.set_voice(voice)
        return "音色已切换：%s（%s）" % (voice_name(voice), voice)

    @router.register("group_privacy", "group_privacy",
                     "改群隐私：%group_privacy 群名 private|normal|open")
    async def _group_privacy(r: CommandRouter, ctx: Dict[str, Any]):
        parts = [p for p in (ctx["args"] or "").split() if p]
        if len(parts) < 2:
            return "用法：%group_privacy 群名 private|normal|open"
        level = parts[-1].lower()
        if level not in ("private", "normal", "open"):
            return "级别只能是 private / normal / open"
        who = " ".join(parts[:-1])
        gid = r.world.groups.find(who)
        if not gid:
            return "找不到这个群"
        item = r.world.groups.ensure(gid)
        item["privacy"] = level
        r.world.groups.save()
        return "%s 的 privacy 已设为 %s" % (r.world.groups.name_of(gid), level)

    @router.register("privacy", "privacy",
                     "改隐私级别：%privacy 编号|昵称 private|normal|open")
    async def _privacy(r: CommandRouter, ctx: Dict[str, Any]):
        parts = [p for p in re.split(r"[ \t\u3000]+", (ctx["args"] or "").strip()) if p]
        if len(parts) < 2:
            return "用法：%privacy 编号或昵称 private|normal|open"
        level = parts[-1].lower()
        if level not in ("private", "normal", "open"):
            return "级别只能是 private / normal / open"
        who = " ".join(parts[:-1])
        uid = r.world.ids.user_of(who) if (who.startswith("#") and r.world.ids) else None
        if not uid:
            for rel in r.world.relations.items:
                if who == (rel.get("nickname") or "") or who == rel.get("user_id"):
                    uid = rel["user_id"]
                    break
        rel = r.world.relations.get(uid) if uid else None
        if not rel:
            return "找不到这个人"
        rel["privacy"] = level
        r.world.relations.save()
        return "%s 的 privacy 已设为 %s" % (rel.get("nickname") or uid, level)

    @router.register("mood", "mood", "调情绪：%mood energy 100 [lock]、%mood energy unlock、%mood 查看")
    async def _mood(r: CommandRouter, ctx: Dict[str, Any]):
        parts = [p for p in re.split(r"[ \t\u3000]+", (ctx["args"] or "").strip()) if p]
        settings = r.world.state.data.setdefault("settings", {})
        locks = settings.setdefault("mood_lock", [])
        state = r.world.state

        if not parts:
            bits = ["%s=%d" % (k, state.mood.get(k, 0)) for k in
                    ("valence", "energy", "irritation", "curiosity")]
            if locks:
                bits.append("锁定：" + "、".join(locks))
            return "；".join(bits)

        key = parts[0].strip().lower()
        if key not in ("valence", "energy", "irritation", "curiosity"):
            return "只能调 valence / energy / irritation / curiosity"

        if len(parts) >= 2 and parts[1].lower() in ("unlock", "解除"):
            if key in locks:
                locks.remove(key)
            state.save()
            return "已解除 %s 的锁定" % key

        if len(parts) < 2:
            return "用法：%mood energy 100 [lock]"
        try:
            value = float(parts[1])
        except ValueError:
            return "数值不对"

        state.set_mood(force=True, **{key: value})
        if key == "energy":
            if value >= 60:
                state.mood["label"] = "精神了"
            elif value >= 40:
                state.mood["label"] = "还好"
            else:
                state.mood["label"] = "有点困"
            state.mood["reason"] = "手动调整精力"
            state.mood["updated_at"] = datetime.now().astimezone().isoformat()
        if len(parts) >= 3 and parts[2].lower() == "lock":
            if key not in locks:
                locks.append(key)
            state.save()
            return "mood.%s=%d（已锁定）" % (key, state.mood.get(key, 0))
        if key in locks:
            locks.remove(key)
        state.save()
        return "mood.%s=%d（已解锁）" % (key, state.mood.get(key, 0))

    @router.register("reload", "reload",
                     "从磁盘重读数据：%reload groups | relationships | all")
    async def _reload(r: CommandRouter, ctx: Dict[str, Any]):
        arg = (ctx["args"] or "").strip().lower()
        if arg in ("group", "groups", "群", "群聊"):
            r.world.groups.load()
            names = [g.get("name") or gid[:8] for gid, g in (r.world.groups.data or {}).items()]
            return "群已重载：%d 个（%s）" % (len(names), "、".join(names[:8]) or "空")
        if arg in ("relationship", "relationships", "rel", "关系", "通讯录"):
            r.world.relations.load()
            members = sum(len(rows) for rows in r.world.relations.members.values())
            return "通讯录已重载：%d 人，群成员 %d（%d 群）" % (
                len(r.world.relations.items), members, len(r.world.relations.members))
        if arg in ("all", "全部", ""):
            r.world.groups.load()
            r.world.relations.load()
            members = sum(len(rows) for rows in r.world.relations.members.values())
            return "已重载：%d 个群、%d 人、群成员 %d" % (
                len(r.world.groups.data or {}), len(r.world.relations.items), members)
        return "用法：%reload groups | relationships | all"

    @router.register("persona", "persona", "当前角色：%persona reload，整套重载提示词与人物策略")
    async def _persona_reload(r: CommandRouter, ctx: Dict[str, Any]):
        from config import ConfigError
        parts = (ctx["args"] or "").split()
        if parts:
            if len(parts) != 1 or parts[0].lower() not in ("reload", "重载"):
                return "用法：%persona reload；不再支持切换人物卡，角色由独立的 brain 和 room 决定"
            try:
                r.world.reload_persona()
            except ConfigError as exc:
                return f"重载失败，继续使用当前人物卡和提示词。{exc}"
            r.world.trace.event("人物卡和提示词已整套重载")
        p = r.world.persona
        from .prompt import format_persona_traits
        return "\n".join(filter(None, ("人格：%s" % r.world.display_name(), format_persona_traits(p))))

    @router.register("sleep", "sleep", "睡眠模式：%sleep off 不需睡眠 / on 立即睡眠 / auto 按时段")
    async def _sleep(r: CommandRouter, ctx: Dict[str, Any]):
        arg = (ctx["args"] or "").strip().lower()
        if arg not in ("on", "off", "auto"):
            return "用法：%sleep off / on / auto"
        settings = r.world.state.data.setdefault("settings", {})
        from .session_context import timestamp
        if r.world.sleep_mode() != arg:
            settings["sleep_changed_at"] = timestamp()
        settings["sleep"] = arg
        r.world.state.save()
        r.world.trace.event("睡眠开关：%s" % arg)
        return "sleep=%s" % arg

    @router.register("bind", "bind", "把当前账号绑到通讯录里的某个人：%bind 爸爸")
    async def _bind(r: CommandRouter, ctx: Dict[str, Any]):
        name = (ctx["args"] or "").strip()
        if not name:
            return None
        target = None
        for rel in r.world.relations.items:
            if (rel.get("nickname") or "") == name:
                target = rel.get("user_id")
                break
        if not target:
            return "unknown-person"
        r.world.aliases.bind(ctx["user_id"], target)
        return "bound:%s" % name

    @router.register("unbind", "bind", "解除当前账号的绑定")
    async def _unbind(r: CommandRouter, ctx: Dict[str, Any]):
        r.world.aliases.unbind(ctx["user_id"])
        return "unbound"

    @router.register("whoami", "bind", "看看我现在是谁")
    async def _whoami(r: CommandRouter, ctx: Dict[str, Any]):
        uid = ctx["user_id"]
        target = r.world.aliases.resolve(uid)
        rel = r.world.relations.get(target) or {}
        return "id=%s -> %s" % (uid[:14], rel.get("nickname") or "（没绑定）")

    @router.register("mute", "mute", "静音某人或某个群：%mute 名字 [小时]")
    async def _mute(r: CommandRouter, ctx: Dict[str, Any]):
        parts = (ctx["args"] or "").split()
        if not parts:
            return None
        kind, key = _target(r, parts[0])
        if not kind:
            return "unknown-target"
        hours = 0.0
        if len(parts) > 1:
            try:
                hours = float(parts[1])
            except ValueError:
                hours = 0.0
        if kind == "group":
            return r.world.groups.mute(key, hours)
        return r.world.relations.mute(key, hours)

    @router.register("unmute", "mute", "取消静音：%unmute 名字")
    async def _unmute(r: CommandRouter, ctx: Dict[str, Any]):
        parts = (ctx["args"] or "").split()
        if not parts:
            return None
        kind, key = _target(r, parts[0])
        if not kind:
            return "unknown-target"
        if kind == "group":
            return r.world.groups.unmute(key)
        return r.world.relations.unmute(key)

    @router.register("whisper", "whisper", "小声说话：只有人看得到，模型完全收不到",
                     silent=True)
    async def _whisper(r: CommandRouter, ctx: Dict[str, Any]):
        text = ctx["args"]
        if not text:
            return None
        # 只记给人看的地方：网页轨迹 + 审计日志
        r.world.trace.event("（小声）%s" % text[:60])
        log.info("whisper：%s", text[:60])
        return "whispered"
