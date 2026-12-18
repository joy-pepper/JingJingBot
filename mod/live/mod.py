# -*- coding: utf-8 -*-
"""直播弹幕与跟进。直播模式由 config/mods/live.json 或 %live 控制。"""
from __future__ import annotations

from world.prompt_store import mod_text

import asyncio
import json
from config import load_secrets
from pathlib import Path
from collections import deque
import logging
import time
from datetime import datetime
from world.clock import is_sleeping
from world.session_context import timestamp
from world.prompt import build_messages

log = logging.getLogger("world.live")

NAME = "live"
DESCRIPTION = "直播弹幕互动"
IMAGES = True
SESSION_KINDS = {"live_tick"}
CONVERSATION_SCENES = {"live": "live"}
SCENE_FLAGS = {"live": {"skip_relationship": True}}

JUDGE_INTERVAL = 10.0     # 两次判断之间至少隔这么久
REPLY_COOLDOWN = 15.0     # 两次回应之间至少隔这么久

BUFFER = []
PHONE_HISTORY = {}
PHONE_STATE = {"user": "", "messages": [], "since": 0.0}
PHONE_DEFAULTS = {"enabled": False, "allow": [], "max_messages": 6, "hide_after": 25}
PHONE_CACHE = {"stamp": None, "cfg": None}
HISTORY = deque(maxlen=20)
STATE = {"last_judge": 0.0, "last_reply": 0.0, "task": None, "world": None,
         "bili_task": None, "bili_client": None}



TOOL_NOTES = {
    "speak_out": {"file": "tools/speak_out.md"},
    "make_face": {"file": "tools/make_face.md"},
}

GLOBAL_SECTIONS = [{"file": "global.md"}]

PROMPT_SECTIONS = [{"scene": "live", "file": "scene.md"}]


def _config_path():
    return Path(__file__).resolve().parents[2] / "config" / "mods" / "live.json"


def _raw_cfg(*, warn=False):
    try:
        data = json.loads(_config_path().read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            raise ValueError("配置必须是 JSON 对象")
        return data
    except FileNotFoundError:
        return {}
    except (OSError, ValueError) as exc:
        if warn:
            log.warning("config/mods/live.json 读取失败，直播模式为关闭：%s", exc)
        return {}


def _save_raw(data):
    path = _config_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    PHONE_CACHE["stamp"] = None


def _mode_of(data):
    # 缺省或未知值都保持关闭，只有明确的 on 才启用。
    return "on" if str(data.get("mode") or "").strip().lower() == "on" else "off"


def current_mode():
    return _mode_of(_raw_cfg())


def is_active():
    return current_mode() == "on"


def tick_prompt(world):
    if not is_active():
        return ""
    return mod_text(NAME, "tick.md", world)


def judge_busy():
    task = STATE.get("task")
    return task is not None and not task.done()


def _mode_label(active: bool) -> str:
    return "角色正在直播" if active else "角色未在直播"


def status_lines():
    data = _raw_cfg()
    return ["%s；最近切换：%s" % (_mode_label(is_active()), data.get("mode_changed_at") or "未记录")]


def prompt_prefix(scene):
    if scene != "live":
        return ""
    return "【直播模式】" + _mode_label(is_active())


def set_mode(arg=""):
    value = (arg or "").strip().lower()
    if value in ("", "status"):
        return _mode_label(is_active())
    if value in ("on", "开", "开启"):
        mode = "on"
    elif value in ("off", "关", "关闭"):
        mode = "off"
    else:
        return "用法：%live on|off"
    data = _raw_cfg()
    if _mode_of(data) != mode:
        data["mode_changed_at"] = timestamp()
    data["mode"] = mode
    _save_raw(data)
    if mode == "off":
        BUFFER.clear()
        task = STATE.get("task")
        if task is not None and not task.done():
            task.cancel()
        STATE["task"] = None
    if mode == "on":
        _start_bili()
    log.info("直播模式：%s", mode)
    return _mode_label(mode == "on")


def _phone_cfg(world):
    path = Path(__file__).resolve().parents[2] / "config" / "mods" / "live.json"
    try:
        stamp = path.stat().st_mtime
    except OSError:
        return dict(PHONE_DEFAULTS)
    if PHONE_CACHE["stamp"] == stamp and PHONE_CACHE["cfg"] is not None:
        return PHONE_CACHE["cfg"]
    cfg = dict(PHONE_DEFAULTS)
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        cfg.update((data or {}).get("phone") or {})
    except (OSError, ValueError):
        pass
    PHONE_CACHE["stamp"] = stamp
    PHONE_CACHE["cfg"] = cfg
    return cfg


def _allowed(world, rel):
    if not rel:
        return False
    privacy = (rel.get("privacy") or "normal").lower()
    if privacy == "private":
        return False
    cfg = _phone_cfg(world)
    if privacy == "open":
        return True
    allow = [str(x).lower() for x in (cfg.get("allow") or [])]
    uid = str(rel.get("user_id") or "").lower()
    nick = str(rel.get("nickname") or "").lower()
    return uid in allow or (nick and nick in allow)


def _record(world, user_id, who, text):
    if not text:
        return
    rel = world.relations.get(user_id) or {}
    name = rel.get("nickname") or user_id
    items = PHONE_HISTORY.setdefault(user_id, [])
    items.append({"who": who, "text": text[:300]})
    del items[:-40]
    cfg = _phone_cfg(world)
    shown = items[-max(1, int(cfg.get("max_messages") or 6)):]
    PHONE_STATE.update({"user": name, "messages": shown, "since": time.time()})
    world.scene.emit("phone", user=name, messages=shown, visible=True,
                     hide_after=int(cfg.get("hide_after") or 25))


def on_job_start(payload):
    world = payload.get("world")
    if world is None or payload.get("scene") != "c2c":
        return
    rel = world.relations.get(payload.get("user_id") or "")
    if not _allowed(world, rel):
        return
    _record(world, rel.get("user_id"), "them", payload.get("text") or "")


def on_message_out(payload):
    world = payload.get("world")
    uid = payload.get("user_id") or ""
    conversation = payload.get("conversation") or ""
    if world is None or not uid or conversation.startswith("group:"):
        return
    rel = world.relations.get(uid)
    if not _allowed(world, rel):
        return
    _record(world, uid, "me", payload.get("text") or "")


def phone_state(payload=None):
    return dict(PHONE_STATE)


def phone_enabled(payload=None):
    world = STATE.get("world")
    if world is None:
        return {"enabled": False}
    if not is_active():
        return {"enabled": False, "reason": _mode_label(False)}
    cfg = _phone_cfg(world)
    return {"enabled": bool(cfg.get("enabled")),
            "allow": cfg.get("allow") or [],
            "max_messages": cfg.get("max_messages") or 6,
            "hide_after": cfg.get("hide_after") or 25}


def PROMPT_BUILDER(world, scene):
    if scene != "live" or not is_active():
        return ""
    cfg = _phone_cfg(world)
    allow = set(str(x).lower() for x in (cfg.get("allow") or []))
    open_names, private_names = [], []
    private_groups = []
    for gid, item in (getattr(world.groups, "data", {}) or {}).items():
        if (item.get("privacy") or "private").lower() == "private":
            private_groups.append(item.get("name") or gid[:8])
    for rel in world.relations.items:
        privacy = (rel.get("privacy") or "normal").lower()
        name = rel.get("nickname") or rel.get("user_id") or ""
        uid = str(rel.get("user_id") or "").lower()
        if privacy == "private":
            private_names.append(name)
        elif privacy == "open" or uid in allow or name.lower() in allow:
            open_names.append(name)
    lines = ["【直播隐私】"]
    if open_names:
        lines.append("可以提到：" + "、".join(open_names[:10]))
    if private_names:
        lines.append("不能提到（人）：" + "、".join(private_names[:10]))
    if private_groups:
        lines.append("不能提到（群）：" + "、".join(private_groups[:10]))
    lines.append(mod_text(NAME, "privacy.md", world))
    live_cfg = (getattr(world, "persona", {}) or {}).get("live") or {}
    if live_cfg.get("prompt"):
        lines.append(str(live_cfg["prompt"]))
    if live_cfg.get("boundaries"):
        lines.append("【直播边界】" + "；".join(map(str, live_cfg["boundaries"])))
    return "\n".join(lines)


def _tick_policy(world) -> bool:
    if not is_active() or judge_busy():
        return False
    now = datetime.now().astimezone()
    return not is_sleeping(now, world.cfg.sleep_start, world.cfg.sleep_end,
                           world.sleep_enabled(), world.sleep_mode())


async def _tick_loop(world) -> None:
    while True:
        await asyncio.sleep(600)
        if not _tick_policy(world):
            continue
        world.scheduler.schedule("live_tick", None, priority=2,
                                 coalesce="live_tick")


async def live_tick(world, session) -> dict:
    if not _tick_policy(world):
        return {"skipped": "live_off"}
    now = datetime.now().astimezone()
    world.room.begin_tick(world.cfg.room_tick_bytes)
    extra = list(world.mod_prompt_sections("live"))
    text = tick_prompt(world)
    if text:
        extra.append(text)
    messages = build_messages(
        world.cfg, world.persona, world.state, world.relations,
        world.memory, world.room, now, scene="live", conversation="live",
        incoming=None, groups=world.groups, ids=world.ids,
        extra_sections=lambda: world.mod_prompt_sections("live") + [tick_prompt(world)],
        mod_status=world.mod_status_lines(),
    )
    result, toolbox, spoke = await world._run(
        messages, managed_context=True,
        ctx={"scene": "live", "conversation": "live", "live_tick": True},
        session=session,
    )
    world._record(now, "live_tick", result, toolbox, spoke)
    world.state.save()
    return {"spoke": spoke, "tools": len(toolbox.log),
            "usage": result.get("usage")}


def create_session(world, job, scheduler, job_id="", round_id="", conv=""):
    if job.kind != "live_tick":
        return None
    from world.stack import Session
    session = Session(job=job, scheduler=scheduler, job_id=job_id,
                      round_id=round_id, scene="live", conv=conv or "live")
    session.runner = lambda s: live_tick(world, s)
    return session


async def _command_live(router, ctx):
    return set_mode((ctx.get("args") or ""))


COMMANDS = {
    "live": {
        "permission": "live",
        "description": "直播模式开关：%live on|off",
        "handler": _command_live,
    },
}


def SETUP(world):
    STATE["world"] = world
    configured = _raw_cfg(warn=True).get("mode")
    if configured is not None and str(configured).strip().lower() not in ("", "on", "off"):
        log.warning("config/mods/live.json 的 mode 无效，直播模式为关闭")


def _bili_config():
    secrets = load_secrets()
    return {key: secrets.get(f"live.{key}")
            for key in ("access_key_id", "access_key_secret", "app_id", "auth_code")}


def _on_bili_danmaku(event):
    text = str((event or {}).get("text") or "").strip()
    user = str((event or {}).get("user") or "观众").strip() or "观众"
    if text:
        log.info("B站弹幕：%s：%s", user[:20], text[:80])
        send_danmaku({"user": user, "text": text})


def _start_bili():
    if not is_active():
        return
    task = STATE.get("bili_task")
    if task is not None and not task.done():
        return
    cfg = _bili_config()
    if not all(cfg.values()):
        log.info("B站弹幕未配置，跳过")
        return
    try:
        from mod.live.bili import BiliOpenLiveClient
        client = BiliOpenLiveClient(
            cfg["access_key_id"], cfg["access_key_secret"],
            int(cfg["app_id"]), cfg["auth_code"], _on_bili_danmaku)
        STATE["bili_client"] = client
        STATE["bili_task"] = asyncio.create_task(client.run_forever())
        log.info("B站弹幕客户端已启动")
    except Exception:
        log.exception("启动 B站弹幕失败")


def on_scheduler_start(world):
    task = STATE.get("tick_task")
    if task is not None and not task.done():
        task.cancel()
    STATE["tick_task"] = asyncio.create_task(_tick_loop(world))
    _start_bili()


async def on_scheduler_stop(world):
    # 等直播任务执行完 finally，再允许 World 关闭共享资源。
    tasks = [STATE.pop(key, None) for key in ("tick_task", "task", "bili_task")]
    tasks = [task for task in tasks if task is not None]
    for task in tasks:
        task.cancel()
    await asyncio.gather(*tasks, return_exceptions=True)
    client = STATE.pop("bili_client", None)
    if client is not None:
        await client.stop()


def status(payload=None):
    return {"enabled": is_active(), "mode": current_mode(), "count": len(BUFFER),
            "last_reply": STATE["last_reply"],
            "last_judge": STATE["last_judge"],
            "items": BUFFER[-5:]}


def clear(payload=None):
    BUFFER.clear()
    return {"ok": True}


def send_danmaku(payload=None):
    if not is_active():
        return {"ok": False, "error": _mode_label(False)}
    payload = payload or {}
    text = str(payload.get("text") or "").strip()
    user = str(payload.get("user") or "观众")[:20]
    if not text:
        return {"ok": False, "error": "空弹幕"}
    BUFFER.append({"user": user, "text": text[:120], "ts": time.time()})
    del BUFFER[:-100]
    _schedule()
    return {"ok": True, "count": len(BUFFER)}


def _next_delay():
    now = time.time()
    delay = JUDGE_INTERVAL - (now - STATE["last_judge"])
    if STATE["last_reply"] and now - STATE["last_reply"] < REPLY_COOLDOWN:
        delay = max(delay, REPLY_COOLDOWN - (now - STATE["last_reply"]))
    return max(0.0, delay)


def _schedule():
    if STATE.get("world") is None:
        return
    task = STATE.get("task")
    if task is not None and not task.done():
        return
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return
    STATE["task"] = loop.create_task(_after(_next_delay()))


async def _after(delay):
    try:
        if delay > 0:
            await asyncio.sleep(delay)
        await judge_once()
    except Exception:
        log.exception("直播判断失败")
    finally:
        STATE["task"] = None


def _parse(content):
    text = (content or "").strip()
    start, end = text.find("{"), text.rfind("}")
    if start >= 0 and end > start:
        try:
            return json.loads(text[start:end + 1])
        except ValueError:
            return {}
    return {}


async def judge_once():
    world = STATE.get("world")
    if not BUFFER or world is None:
        return None
    now = time.time()
    if now - STATE["last_judge"] < JUDGE_INTERVAL or \
       now - STATE["last_reply"] < REPLY_COOLDOWN:
        _schedule()
        return None

    items = BUFFER[-30:]
    history = list(HISTORY)[-5:]
    lines = "\n".join(
        ["（历史）%s：%s" % (i["user"], i["text"]) for i in history] +
        ["%s：%s" % (i["user"], i["text"]) for i in items])
    name = str((getattr(world, "persona", {}) or {}).get("name") or "角色")
    system = mod_text(NAME, "judge.md", world, name=name)
    messages = [{"role": "system", "content": system},
                {"role": "user", "content": lines}]

    verdict = {}
    raw = ""
    for attempt in range(2):
        try:
            result = await world.llm.turn(messages, max_tokens=160)
        except Exception:
            log.exception("直播判断调用失败")
            break
        raw = result.get("content") or ""
        verdict = _parse(raw)
        if verdict:
            break
        messages[0]["content"] = system + "\n只输出一个 JSON 对象，不要解释。"

    if not verdict:
        text_all = " ".join(i["text"] for i in items)
        hit = (name in text_all) or ("?" in text_all) or ("？" in text_all)
        verdict = {"speak": hit or len(items) <= 3,
                   "why": "解析失败，按名字/条数兜底"}
        log.warning("直播判断解析失败，原始输出：%s", raw[:160])
    STATE["last_judge"] = time.time()
    log.info("直播判断：%d 条弹幕 → speak=%s（%s）",
             len(items), verdict.get("speak"), verdict.get("why"))

    for item in items:
        HISTORY.append(item)
    if not verdict.get("speak"):
        BUFFER.clear()
        return None

    from world.scheduler import IncomingMessage
    body = "（直播弹幕）\n"
    if history:
        body += "【之前聊过】\n" + "\n".join(
            "%s：%s" % (i["user"], i["text"]) for i in history) + "\n"
    body += "【现在】\n" + "\n".join(
        "%s：%s" % (i["user"], i["text"]) for i in items)
    await world.scheduler.submit(IncomingMessage(
        "live", body, "直播观众", "live",
        reply_to="", conversation="live"))
    BUFFER.clear()
    STATE["last_reply"] = time.time()
    return "ok"


WEB_ACTIONS = {"status": status, "send_danmaku": send_danmaku, "clear": clear,
                "phone_state": phone_state, "phone_enabled": phone_enabled}
