# -*- coding: utf-8 -*-
"""游戏机 mod：单例连接外部游戏，把操作和画面转给模型。"""
from __future__ import annotations

from world.prompt_store import mod_text

import asyncio
import hashlib
import json
import logging
import math
import re
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Dict, Optional

from config import load_secrets
from mod.game.debug import relay
from mod.game.state import GameState
from mod.game.frame import render_frame
from mod.game.logs import GameLogBuffer, received_now, timestamp as parse_timestamp
from world.web_routes import WebRoute
from world.session_context import timestamp

import aiohttp
from aiohttp import web

log = logging.getLogger("world.mod.game")

NAME = "game"
ACTIONS = {}
MAX_RECOVERY = 3
RECOVERY_DELAY = 3.0
DEFAULT_INPUT_TIMEOUT = 20
START_TIMEOUT = 3.0
END_TAIL = ("<|模型本轮会话不再需要操作游戏机，"
            "游戏机会在新画面到来时自动发起新一轮回话，"
            "模型请自行决定是否结束本轮会话|>")
END_RESULT = "操作提交成功 " + END_TAIL
END_BLOCK_RESULT = "操作提交失败，请不要再输入input " + END_TAIL
PROMPT_SECTIONS = [{"scene": "game", "file": "scene.md"}]

FALLBACK_STATE = GameState()
DEBUG_GAMES = set()


STATE: Dict[str, Any] = {
    "ws": None,
    "session": None,
    "game": None,
    "waiting": None,
    "inbox": None,
    "processor_task": None,
    "recv_task": None,
    "seq": 0,
    "start_task": None,
    "startup": None,
    "start_lock": None,
    "world": None,
    "session_obj": None,
    "pending_notify": None,
    "recovery_task": None,
    "logs": GameLogBuffer(),
    "connection_id": 0,
}


class StartupAttempt:
    """一次连接只给调用方回执；连接成功不要求游戏已到模型决策点。"""
    def __init__(self, caller):
        self.caller = caller
        self.connection_id = None
        self.ready = asyncio.get_running_loop().create_future()


def _startup(connection_id):
    attempt = STATE.get("startup")
    return attempt if (attempt is not None and attempt.connection_id == connection_id
                       and not attempt.ready.done()) else None


def _job_state():
    session = dict.get(STATE, "session_obj")
    if session is not None:
        state = getattr(session, "mod_state", {}).get("game")
        if isinstance(state, GameState):
            return state
    return FALLBACK_STATE


def _set_status(value, state=None):
    """连接状态的变化时间由游戏机维护，创建新决策 Session 不冒充开关变化。"""
    if STATE.get("last_status") != value:
        STATE["last_status"] = value
        STATE["status_changed_at"] = timestamp()
    (state if state is not None else _job_state())["status"] = value


def _cfg_path() -> Path:
    return Path(__file__).resolve().parents[2] / "config" / "mods" / "game.json"


def _cfg() -> Dict[str, Any]:
    try:
        data = json.loads(_cfg_path().read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _games() -> list:
    rows = _cfg().get("games") or []
    return [r for r in rows if isinstance(r, dict) and r.get("id")]


def _game(game_id: str = "") -> Dict[str, Any]:
    rows = _games()
    if not rows:
        return {}
    if not game_id:
        return {}
    for row in rows:
        if row.get("id") == game_id:
            return row
    return {}


def _input_timeout(game: Dict[str, Any]) -> float:
    try:
        seconds = float(game.get("input_timeout", DEFAULT_INPUT_TIMEOUT))
    except (TypeError, ValueError, OverflowError):
        return DEFAULT_INPUT_TIMEOUT
    return seconds if math.isfinite(seconds) and seconds > 0 else DEFAULT_INPUT_TIMEOUT


def _frame_view(frame: Dict[str, Any], text_limit: int = 1600) -> str:
    return render_frame(frame, _cfg().get("recent_log_count", 20), text_limit,
                        logs=STATE["logs"].for_frame(frame))


def _game_list() -> str:
    rows = _games()
    lines = ["【可连接的游戏】"]
    for row in rows:
        mark = " ← 当前" if row.get("id") == STATE.get("game") else ""
        lines.append("- %s（%s）%s" % (row.get("name") or row.get("id"), row.get("id"), mark))
    if rows:
        lines.append('选择列表中的游戏ID开机：item_use("游戏机", {"op":"start","game":"游戏ID"})')
    else:
        lines.append("（还没有配置游戏）")
    return "\n".join(lines)


def _summary() -> str:
    status = _job_state().get("status")
    if status == "connecting":
        return ("【游戏机】正在建立 WebSocket 连接。\n"
                "开机工具最多等待 3 秒，随后返回成功或失败；请等待本次结果，不要重复开机。")
    if status != "running" or not STATE.get("game"):
        return "【游戏机】没开机。\n" + _game_list()
    frame = _job_state().get("frame") or {}
    if not frame:
        return "【游戏机】%s（已连接，等待游戏画面）\n%s\n关机：item_use(\"游戏机\", {\"op\":\"stop\"})" % (STATE["game"], END_TAIL)
    out = ["【游戏机】%s（运行中）" % STATE["game"]]
    view = _frame_view(frame, text_limit=1200)
    if view:
        out.append(view)
    out.append("输入：item_use(\"游戏机\", {\"op\":\"input\",\"input\":{...}})")
    out.append("关机：item_use(\"游戏机\", {\"op\":\"stop\"})")
    if _job_state().get("awaiting") is False:
        out.append("当前操作已提交，等待新画面中<|模型当前会话不需要继续控制游戏机，新画面到来会拉起一个新会话|>")
    log = _job_state().get("input_log") or []
    if log:
        out.append("最近操作：")
        for row in log[-5:]:
            reason = row.get("reason") or ""
            out.append("- " + row.get("input") + (("　原因：" + reason) if reason else ""))
    return "\n".join(out)


def _mark_round_ended() -> None:
    """结束决策轮时，丢弃结束前缓存的旧画面。"""
    if _job_state().get("round_ended"):
        return
    _job_state()["round_ended"] = True
    if STATE.get("pending_notify") is not None:
        log.info("game round ended: discard stale pending")
        STATE["pending_notify"] = None


def _notify(text: str) -> None:
    world = STATE.get("world")
    if world is None or getattr(world, "scheduler", None) is None:
        return
    game = _game(STATE.get("game") or "")
    try:
        max_tokens = int(game.get("max_tokens") or 2000)
    except (TypeError, ValueError):
        max_tokens = 2000
    frame = _job_state().get("frame") or {}
    payload = {"text": text or "游戏机有新画面。",
               "max_tokens": max_tokens,
               "max_tokens_explicit": bool(game.get("max_tokens")),
               "round_id": str(frame.get("decision_round") or ""),
               "connection_id": STATE["connection_id"]}
    # 保留画面的采集时间；实际展示时再搭配同局已收到的最新日志。
    if _job_state().get("status") == "running":
        payload["frame"] = frame
    if not world.scheduler.schedule("game", payload, priority=2, coalesce="game"):
        # 当前 game Session 还没真正结束：只保留最新一帧，结束再补
        STATE["pending_notify"] = payload
        log.info("game notify stored pending: round=%s", payload.get("round_id"))


def on_session_finished(payload):
    session = (payload or {}).get("session")
    if session is None or getattr(session.job, "kind", "") != "game":
        return
    owner = STATE.get("session_obj")
    if owner is not None and owner is not session:
        # 旧 Session 的迟到完成回调不能清除或改写新 Session 的 pending/轮次状态。
        return
    world = STATE.get("world")
    if world is None or getattr(world, "scheduler", None) is None:
        log.warning("game session_finished: no world/scheduler")
        return
    state = _job_state()
    pending = STATE.get("pending_notify")
    scheduler = world.scheduler
    active = []
    try:
        active = [(getattr(s, "job_id", ""), getattr(getattr(s, "job", None), "kind", ""))
                  for s in getattr(scheduler, "_sessions", {}).values()]
    except Exception:
        pass
    log.info("game session_finished: job_id=%s pending=%s round_ended=%s "
             "status=%s frame=%s ws=%s attempts=%s pending_coalesce=%r active=%s phase=%s",
             getattr(session, "job_id", ""), bool(pending),
             state.get("round_ended"), state.get("status"), bool(state.get("frame")),
             STATE.get("ws") is not None, state.get("recovery_attempts"),
             getattr(scheduler, "_pending_coalesce", "?"), active,
             getattr(session, "phase", ""))
    pending = STATE.pop("pending_notify", None)
    if pending and pending.get("connection_id", STATE["connection_id"]) != STATE["connection_id"]:
        pending = None
    if pending:
        _job_state()["round_ended"] = False
        ok = world.scheduler.schedule("game", pending, priority=2, coalesce="game")
        log.info("game recovery pending schedule ok=%s round=%s",
                 ok, (pending or {}).get("round_id"))
        if not ok:
            STATE["pending_notify"] = pending
            log.warning("game recovery pending schedule failed; pending restored")
        return

    finished_state = getattr(session, "mod_state", {}).get("game") or {}
    if finished_state.get("connection_id", STATE["connection_id"]) != STATE["connection_id"]:
        return
    if state.get("round_ended"):
        log.info("game recovery skipped: round_ended; wait next frame")
        return
    if not state.get("frame"):
        log.info("game recovery skipped: no frame")
        return
    if state.get("status") != "running":
        log.info("game recovery skipped: status=%s", state.get("status"))
        return
    if STATE.get("ws") is None:
        log.info("game recovery skipped: no ws")
        return
    attempts = int(state.get("recovery_attempts") or 0)
    if attempts >= MAX_RECOVERY:
        log.warning("game recovery exhausted attempts=%s", attempts)
        return
    state["recovery_attempts"] = attempts + 1
    state["recovery_at"] = time.time()
    payload = {"text": "游戏机恢复：继续当前决策轮",
               "max_tokens_explicit": bool(_game(STATE.get("game") or "").get("max_tokens")),
               "max_tokens": int(_game(STATE.get("game") or "").get("max_tokens") or 2000),
               "round_id": str((state.get("frame") or {}).get("decision_round") or ""),
               "frame": state.get("frame"), "connection_id": STATE["connection_id"]}
    task = STATE.get("recovery_task")
    if task is not None and not task.done():
        log.info("game recovery already scheduled")
        return

    async def _recover_later():
        log.info("game recovery task wake")
        await asyncio.sleep(RECOVERY_DELAY)
        log.info("game recovery task fire: ws=%s frame=%s attempts=%s",
                 STATE.get("ws") is not None,
                 bool(_job_state().get("frame")), _job_state().get("recovery_attempts"))
        if payload["connection_id"] != STATE["connection_id"]:
            return
        if _job_state().get("status") != "running" or _job_state().get("round_ended"):
            return
        if STATE.get("ws") is None:
            log.info("game recovery task skipped: no ws")
            return
        if not _job_state().get("frame"):
            log.info("game recovery task skipped: no frame")
            return
        world2 = STATE.get("world")
        if world2 is not None and getattr(world2, "scheduler", None) is not None:
            ok = world2.scheduler.schedule("game", payload, priority=2, coalesce="game")
            log.info("game recovery task schedule ok=%s round=%s",
                     ok, payload.get("round_id"))
            if not ok:
                STATE["pending_notify"] = payload
                log.warning("game recovery task schedule failed; pending restored")

    try:
        STATE["recovery_task"] = asyncio.create_task(_recover_later())
    except RuntimeError:
        log.exception("game recovery task create failed")
        return
    log.info("game recovery scheduled attempt=%s round=%s",
             attempts + 1, payload.get("round_id"))


def _notify_frame() -> None:
    _notify(
        "游戏机有新画面，角色可以根据自己的意志自主选择：查看并操作游戏机、结束游戏、任意操作"
        " <|可以用 item_use(\"游戏机\") 查看当前画面|>"
    )


def PROMPT_BUILDER(world, scene):
    status = _job_state().get("status")
    if status == "running":
        game = _game(STATE.get("game") or "")
        name = game.get("name") or STATE.get("game") or "游戏"
        return mod_text(NAME, "running.md", world, game_name=name)
    if status == "connecting":
        return mod_text(NAME, "connecting.md", world)
    return mod_text(NAME, "idle.md", world)


def _set_waiting(fut) -> None:
    STATE["waiting"] = fut


def _resolve_waiting(data: Dict[str, Any]) -> None:
    fut = STATE.get("waiting")
    STATE["waiting"] = None
    if fut is not None and not fut.done():
        fut.set_result(data)


async def _send(payload: Dict[str, Any]) -> None:
    ws = STATE.get("ws")
    if ws is None:
        raise RuntimeError("游戏机没连接")
    STATE["seq"] = int(STATE.get("seq") or 0) + 1
    payload = dict(payload)
    payload.setdefault("seq", STATE["seq"])
    await ws.send_str(json.dumps(payload, ensure_ascii=False))


def _resume_note(frame: Dict[str, Any]) -> str:
    lines = ["<|新画面已到达，模型可以继续操作游戏机或者根据角色意志行动|>",
             "【游戏机】新画面：", _frame_view(frame)]
    return "\n".join(lines)


async def _deliver_hang_frame(frame: Dict[str, Any], token: str) -> None:
    world = STATE.get("world")
    note = _resume_note(frame)
    _job_state()["hang_token"] = None
    _job_state()["hang_frame"] = None
    _job_state()["awaiting_hang"] = False
    _job_state()["wait_registered"] = False
    log.info("game deliver hang frame token=%s preview=%s", token, note[:180].replace("\n", " | "))
    if world is not None and getattr(world, "scheduler", None) is not None:
        registry = getattr(world, "sessions", None)
        if registry is not None:
            registry.resume(token, note, job_id=str(frame.get("job_id") or _job_state().get("job_id") or ""))
        else:
            world.scheduler.resume_session(token, note, job_id=str(frame.get("job_id") or ""))


async def _recv_loop(ws=None, inbox=None, connection_id=None) -> None:
    ws = STATE.get("ws") if ws is None else ws
    inbox = STATE.get("inbox") if inbox is None else inbox
    connection_id = STATE["connection_id"] if connection_id is None else connection_id
    if ws is None:
        return
    try:
        async for msg in ws:
            if msg.type != aiohttp.WSMsgType.TEXT:
                continue
            try:
                data = json.loads(msg.data)
            except ValueError:
                continue
            if not isinstance(data, dict):
                continue
            # 在接收而非展示时打时间，避免排队等待被误当成游戏事件发生时间。
            received = received_now()
            data["_received_at"] = received
            data.pop("_log_run_id", None)
            if isinstance(data.get("frame"), dict):
                data["frame"]["_received_at"] = received
                data["frame"].pop("_log_run_id", None)
            if inbox is not None:
                await inbox.put(data)
    except asyncio.CancelledError:
        raise
    except Exception:
        log.exception("游戏连接断开")
    finally:
        if STATE.get("ws") is ws and STATE["connection_id"] == connection_id:
            STATE["ws"] = None
            # 先处理 WebSocket 关闭前已入队的 result，未收到结果才报告断开。
            if inbox is not None:
                inbox.put_nowait(None)
            else:
                _set_status("idle")


def _remember_outcome(data):
    """只记录游戏明确报告的整局胜负；操作结束、断线和关机都不是输赢。"""
    outcome = data.get("outcome")
    if outcome not in ("win", "loss"):
        return
    world = STATE.get("world")
    memory = getattr(world, "memory", None)
    if memory is None:
        return
    game_id = str(STATE.get("game") or "游戏")
    name = _game(game_id).get("name") or game_id
    at = (parse_timestamp(data.get("timestamp")) or parse_timestamp(data.get("_received_at"))
          or parse_timestamp(received_now())).astimezone()
    frame = _job_state().get("frame") or {}
    run_id = str(data.get("run_id") or frame.get("run_id") or STATE["logs"].run_id or "")
    # 同一局同一结果沿用稳定笔记 ID，收到重发时不会重复追加。
    key = json.dumps([game_id, run_id or at.isoformat(), outcome], ensure_ascii=False)
    ident = "game_result_" + hashlib.sha256(key.encode("utf-8")).hexdigest()[:24]
    text = "%s，%s本局%s。" % (at.strftime("%Y-%m-%d %H:%M:%S"), name, "赢了" if outcome == "win" else "输了")
    memory.remember(text, weight=70, kind="game_result", dt=at,
                    extra={"id": ident, "game": game_id, "run_id": run_id, "outcome": outcome,
                           "observed_at": at.isoformat(), "source": "game_protocol"})
    log.info("游戏胜负已记忆：game=%s outcome=%s time=%s", game_id, outcome, at.isoformat())


async def _processor_loop(inbox=None, connection_id=None) -> None:
    inbox = STATE.get("inbox") if inbox is None else inbox
    connection_id = STATE["connection_id"] if connection_id is None else connection_id
    if inbox is None:
        return
    try:
        while True:
            data = await inbox.get()
            if connection_id != STATE["connection_id"]:
                return
            if data is None:
                reason = "游戏连接已断开，操作结果未知。"
                starting = _startup(connection_id) is not None
                await _close(reason=reason, expected_id=connection_id)
                if not starting and STATE["connection_id"] == connection_id + 1:
                    _notify(reason)
                return
            kind = data.get("type")
            if kind == "log":
                # 日志没有 job_id 归属；只能更新连接缓存，不能完成 input 或恢复等待。
                STATE["logs"].add(data)
                continue
            if kind == "frame":
                incoming_job = str(data.get("job_id") or "")
                session_obj = STATE.get("session_obj")
                if session_obj is not None and not session_obj.accepts(incoming_job):
                    log.info("game stale frame dropped job=%s active=%s",
                             incoming_job, session_obj.job_id)
                    continue
                active_job = str(_job_state().get("job_id") or "")
                if incoming_job and active_job and incoming_job != active_job:
                    log.info("game stale frame dropped job=%s active=%s", incoming_job, active_job)
                    continue
                data = STATE["logs"].prepare_frame(data)
                if data is None:
                    continue
                if data.get("awaiting_input") is False:
                    log.info("game frame not ready: awaiting_input=False state=%r screen=%r",
                             data.get("status"), data.get("screen") or data.get("scene"))
                    continue
                if _job_state().get("round_ended"):
                    _job_state()["frame"] = data
                    log.info("game frame after round_ended -> pending notify")
                    _notify_frame()
                    continue
                _job_state()["frame"] = data
                _job_state()["round_ended"] = False
                _job_state()["recovery_attempts"] = 0
                if session_obj is not None:
                    session_obj.mod_state["game"]["frame"] = data
                    _set_status("running", session_obj.mod_state["game"])
                    session_obj.mod_state["game"]["recovery_attempts"] = 0
                _set_status("running")
                _job_state()["awaiting"] = bool(data.get("awaiting_input", True))
                token = _job_state().get("hang_token")
                log.info("game frame token=%s awaiting_hang=%s wait_registered=%s pending=%s "
                         "awaiting_input=%r status=%r screen=%r phase=%r key=%r",
                         bool(token), _job_state().get("awaiting_hang"),
                         _job_state().get("wait_registered"),
                         _job_state().get("hang_frame") is not None,
                         data.get("awaiting_input"), data.get("status"),
                         data.get("screen") or data.get("scene"),
                         data.get("phase"), data.get("key"))
                if token:
                    if _job_state().get("hang_frame") is None:
                        _job_state()["hang_frame"] = data
                    if _job_state().get("wait_registered"):
                        await _deliver_hang_frame(_job_state()["hang_frame"], str(token))
                    continue
                if _job_state().get("awaiting_hang"):
                    _job_state()["hang_frame"] = data
                    log.info("game frame held: awaiting_hang=True")
                    continue
                # round_ended=False 时，当前 game Session 仍然有效：
                # 这一帧视为本轮帧，覆盖帧缓冲，不创建新的 game job。
                if session_obj is not None and getattr(session_obj, "phase", "") != "finished":
                    log.info("game frame overwrites current round; no pending")
                    continue
                log.info("game frame notify: awaiting_input=%r", data.get("awaiting_input"))
                _notify_frame()
            elif kind == "result":
                incoming_job = str(data.get("job_id") or "")
                owner = STATE.get("session_obj")
                active_job = str(_job_state().get("job_id") or "")
                if ((owner is not None and not owner.accepts(incoming_job))
                        or (incoming_job and active_job and incoming_job != active_job)):
                    log.info("game stale result dropped before state update: job=%s", incoming_job)
                    continue
                # 在接收 result 的顺序点结束旧轮，紧随其后的 frame 属于下一轮。
                # console 稍后处理同一 result 时不能再次清除这张新画面。
                if data.get("status") == "end":
                    _mark_round_ended()
                if isinstance(data.get("frame"), dict):
                    data["frame"] = STATE["logs"].prepare_frame(data["frame"])
                    if data["frame"] is not None:
                        _job_state()["frame"] = data["frame"]
                status = str(data.get("status") or "")
                if status == "hang":
                    token = _job_state().get("hang_token") or ("%s:%s" % (STATE.get("session") or "game", STATE.get("seq")))
                    _job_state()["hang_token"] = token
                    _job_state()["awaiting_hang"] = True
                    _job_state()["wait_registered"] = False
                    log.info("game result hang token=%s pending=%s", token, _job_state().get("hang_frame") is not None)
                else:
                    _job_state()["hang_token"] = None
                    _job_state()["awaiting_hang"] = False
                    _job_state()["wait_registered"] = False
                    _job_state()["hang_frame"] = None
                _resolve_waiting(data)
            elif kind == "end":
                reason = str(data.get("reason") or "游戏结束")
                starting = _startup(connection_id) is not None
                try:
                    _remember_outcome(data)
                except Exception:
                    # 写记忆失败不能阻断游戏结束清理，也不能把真实终局改报成连接错误。
                    log.exception("记录游戏胜负失败")
                await _close(reason=reason, expected_id=connection_id)
                if not starting and not data.get("silent") and STATE["connection_id"] == connection_id + 1:
                    _notify("游戏结束：" + reason)
                return
            elif kind == "error":
                if _startup(connection_id) is not None:
                    await _close(reason=str(data.get("message") or "游戏启动失败"), expected_id=connection_id)
                    return
                reason = str(data.get("message") or "游戏出错")
                log.warning("游戏报告错误：game=%s reason=%s", STATE.get("game"), reason)
                waiting = STATE.get("waiting")
                has_waiter = waiting is not None and not waiting.done()
                _job_state().update({"hang_token": None, "awaiting_hang": False,
                                     "wait_registered": False, "hang_frame": None})
                _resolve_waiting({"type": "result", "status": "end",
                                  "error": reason})
                if not has_waiter:
                    # 连接已成功但初始化/等待期间可能主动报错，不能因没有 input 等待者而吞掉。
                    _notify("游戏报告错误：" + reason)
    except asyncio.CancelledError:
        raise
    except Exception:
        log.exception("游戏消息处理失败")
        if STATE["connection_id"] == connection_id:
            starting = _startup(connection_id) is not None
            await _close(reason="游戏消息处理失败，连接已关闭。", expected_id=connection_id)
            if not starting and STATE["connection_id"] == connection_id + 1:
                _notify("游戏消息处理失败，连接已关闭。")


async def _connect(game_id: str = "", *, startup=None) -> Dict[str, Any]:
    cfg = _cfg()
    game = _game(game_id)
    if not game:
        raise RuntimeError("没有配置这个游戏")
    if game["id"] in DEBUG_GAMES:
        raise RuntimeError("该游戏正在手动调试，请先断开调试连接。")
    # 先校验凭据，旧部署在尚未迁移时仍可使用原配置。
    token = load_secrets().get("game.token", str(cfg.get("token") or ""))
    await _close(send_stop=False, preserve_startup=startup,
                 keep_session=startup.caller if startup is not None else None)
    connection_id = STATE["connection_id"]
    if startup is not None:
        startup.connection_id = connection_id
    if game["id"] in DEBUG_GAMES:
        raise RuntimeError("该游戏正在手动调试，请先断开调试连接。")
    _set_status("connecting")
    STATE["game"] = game.get("id")
    url = str(game.get("url") or "")
    if not url:
        raise RuntimeError("这个游戏没有写连接地址")
    timeout = aiohttp.ClientTimeout(total=None, connect=float(cfg.get("connect_timeout") or 10), sock_read=None)
    session = aiohttp.ClientSession(trust_env=False, timeout=timeout)
    try:
        ws = await session.ws_connect(url)
    except BaseException:
        await session.close()
        raise
    if connection_id != STATE["connection_id"]:
        await ws.close()
        await session.close()
        raise RuntimeError("这次游戏连接请求已失效")
    STATE.update({"session": session, "ws": ws, "game": game.get("id"),
                  "inbox": asyncio.Queue(), "seq": 0,
                  "session_obj": None, "pending_notify": None})
    FALLBACK_STATE.reset()
    _job_state().update({"status": "connecting", "frame": None,
                         "input_log": [],
                         "hang_token": None, "awaiting_hang": False,
                         "hang_frame": None, "wait_registered": False,
                         "awaiting": False, "job_id": "",
                         "recovery_attempts": 0})
    await _send({"type": "hello", "protocol": 1, "token": token})
    await _send({"type": "start", "session": game.get("id"), "options": {}})
    _set_status("running")
    if startup is not None and not startup.ready.done():
        # WebSocket 已建立且启动消息已发出即回执成功；不能把等待玩家/下一帧算成连接失败。
        startup.ready.set_result({"result": "游戏机连接成功：%s。%s" %
                                 (game.get("name") or game.get("id"), END_TAIL), "consume": False})
    log.info("游戏机 WebSocket 已连接：game=%s connection=%s；后续决策由游戏画面触发", game.get("id"), connection_id)
    STATE["processor_task"] = asyncio.create_task(_processor_loop(STATE["inbox"], connection_id))
    STATE["recv_task"] = asyncio.create_task(_recv_loop(ws, STATE["inbox"], connection_id))
    return game


async def _start_bg(game_id: str, attempt: StartupAttempt) -> Dict[str, Any]:
    """三秒窗口只等待连接与启动消息发送，不等待游戏第一帧。"""
    task = asyncio.current_task()
    async def wait_ready():
        await _connect(game_id, startup=attempt)
        return await asyncio.shield(attempt.ready)
    error = ""
    try:
        if STATE.get("startup") is not attempt:
            return {"error": "游戏机启动已取消。"}
        result = await asyncio.wait_for(wait_ready(), timeout=START_TIMEOUT)
        return result
    except asyncio.TimeoutError:
        error = "游戏机连接超时：3 秒内未能建立连接，本次连接已取消。"
    except asyncio.CancelledError:
        error = "游戏机启动已取消。"
    except Exception as exc:
        error = "游戏机连接失败：%s" % exc
    finally:
        if error and STATE.get("startup") is attempt:
            # 只清理仍属于本次尝试的连接；旧任务的取消不能关闭后来的新连接。
            await _close(reason=error, expected_id=attempt.connection_id)
        if STATE.get("startup") is attempt:
            STATE["startup"] = None
        if STATE.get("start_task") is task:
            STATE["start_task"] = None
    log.warning("%s", error)
    return {"error": error}


async def _cancel_start():
    task = STATE.get("start_task")
    attempt = STATE.get("startup")
    if task is not None and not task.done():
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
    if task is not None and STATE.get("start_task") is task:
        # create_task 后、协程首次执行前也可能被关机；此时不能依赖协程的 finally。
        if attempt is not None and STATE.get("startup") is attempt:
            await _close(reason="游戏机启动已取消。", expected_id=attempt.connection_id)
        STATE["start_task"] = None


def _start_lock():
    if STATE.get("start_lock") is None:
        STATE["start_lock"] = asyncio.Lock()
    return STATE["start_lock"]


async def _start(game_id, caller):
    # 同一游戏的并发开机共用结果；切换游戏先结束旧尝试，锁内不等待网络连接。
    async with _start_lock():
        if _job_state().get("status") == "running" and STATE.get("game") == game_id:
            summary = _summary()
            return {"result": summary if END_TAIL in summary else summary + "\n" + END_TAIL, "consume": False}
        task = STATE.get("start_task")
        owner = False
        if task is None or task.done() or STATE.get("game") != game_id:
            await _cancel_start()
            attempt = STATE["startup"] = StartupAttempt(caller)
            _set_status("connecting")
            STATE["game"] = game_id
            task = STATE["start_task"] = asyncio.create_task(_start_bg(game_id, attempt))
            owner = True
    try:
        return await asyncio.shield(task)
    except asyncio.CancelledError:
        if task.cancelled():
            return {"error": "游戏机启动已取消。"}
        # 调用方被打断时撤销自己创建的启动；旁观等待者取消不影响原调用方。
        if owner and STATE.get("start_task") is task:
            await _cancel_start()
        raise


async def _close(send_stop: bool = False, *, reason: str = "游戏连接已关闭，操作结果未知。",
                 expected_id=None, preserve_startup=None, keep_session=None) -> None:
    if expected_id is not None and expected_id != STATE["connection_id"]:
        return
    old_session = STATE.get("session_obj")
    attempt = STATE.get("startup")
    if attempt is not None and attempt is not preserve_startup:
        STATE["startup"] = None
        keep_session = keep_session or attempt.caller
        if not attempt.ready.done():
            attempt.ready.set_result({"error": "游戏机启动失败：%s" % reason})
    old_state = _job_state()
    tasks = [STATE.get(key) for key in ("recv_task", "processor_task", "recovery_task")]
    ws, http = STATE.get("ws"), STATE.get("session")
    # 任何 await 之前先封存旧连接，迟到的帧、接收协程和取消回调不能污染重连。
    _resolve_waiting({"status": "end", "error": reason})
    _set_status("idle", old_state)
    old_state.update(status="idle", round_ended=True, awaiting=False,
                     hang_token=None, hang_frame=None, awaiting_hang=False, wait_registered=False)
    STATE.update({"connection_id": STATE["connection_id"] + 1,
                  "ws": None, "session": None, "session_obj": None,
                  "recv_task": None, "processor_task": None, "recovery_task": None,
                  "inbox": None, "pending_notify": None, "logs": GameLogBuffer()})
    FALLBACK_STATE.reset()
    world = STATE.get("world")
    if world is not None and getattr(world, "scheduler", None) is not None:
        cancel_queue = getattr(world.scheduler, "cancel", None)
        if cancel_queue is not None:
            cancel_queue("game")
    current = asyncio.current_task()
    cancelled = []
    for task in tasks:
        if task is not None and task is not current and not task.done():
            task.cancel()
            cancelled.append(task)
    # 工具也可能由子 Session 调用，保留其整条执行链才能把开机结果交还调用方。
    kept_root = keep_session.root() if hasattr(keep_session, "root") else keep_session
    if old_session is not None and old_session is not kept_root and hasattr(old_session, "cancel"):
        await old_session.cancel(reason)
    if cancelled:
        await asyncio.gather(*cancelled, return_exceptions=True)
    if ws is not None:
        try:
            if send_stop:
                await ws.send_str(json.dumps({"type": "stop"}))
            await ws.close()
        except Exception:
            log.exception("关闭旧游戏连接失败")
    if http is not None:
        try:
            await http.close()
        except Exception:
            log.exception("关闭旧游戏 HTTP 会话失败")


def _ops_text() -> str:
    status = _job_state().get("status")
    lines = ["当前可用操作："]
    if status == "running":
        lines += [
            "- status / list：查看当前画面和可连接游戏",
            "- input：提交操作，params={\"op\":\"input\",\"input\":{...}}",
            "- stop：关闭游戏机连接",
        ]
    elif status == "connecting":
        lines += [
            "- status / list：查看连接状态",
            "- stop：取消连接",
        ]
    else:
        lines += [
            "- status / list：查看当前状态和可连接游戏",
            '- start：填写 game 游戏ID开机；params={"op":"start"} 只列出可连接游戏',
        ]
    return "\n".join(lines)


def _input_help(frame=None) -> str:
    if not isinstance(frame, dict):
        frame = _job_state().get("frame")
    if not isinstance(frame, dict):
        return _ops_text()
    if frame.get("awaiting_input") is False:
        return "游戏还在等待下一帧。"
    examples = []
    hints = []
    # 能解析为 JSON 对象的 controls 可直接放入 input，旧游戏的文字提示照常给模型。
    controls = frame.get("controls")
    for control in controls[:20] if isinstance(controls, list) else []:
        if isinstance(control, str):
            try:
                data = json.loads(control)
            except ValueError:
                hints.append(control)
                continue
        else:
            data = control
        if isinstance(data, dict):
            params = json.dumps({"op": "input", "input": data}, ensure_ascii=False, separators=(",", ":"))
            examples.append(f'- item_use("游戏机", {params})')
    if examples:
        return "\n".join(["当前画面的输入格式示例（按画面选择动作和编号）", *examples])
    return "\n".join(hints) or _ops_text()


def _session_of(ctx):
    control = getattr(getattr(ctx, "toolbox", None), "control", None)
    return getattr(control, "session", None)


def _is_game_session(ctx) -> bool:
    session = _session_of(ctx)
    if session is None:
        return False
    if getattr(session, "scene", "") == "game":
        return True
    return getattr(getattr(session, "job", None), "kind", "") == "game"


_GAME_USAGE = "%game / %game status / %game on [游戏ID] / %game off"


async def _game_command(router, ctx):
    parts = re.split(r"[ \t\u3000]+", (ctx["args"] or "").strip())
    sub = parts[0].lower()
    if sub in ("on", "start", "open", "开", "开机"):
        params = {"op": "start", "game": parts[1] if len(parts) > 1 else ""}
    elif sub in ("off", "stop", "close", "关", "关机"):
        params = {"op": "stop"}
    elif sub in ("status", "状态", ""):
        params = {"op": "status"}
    else:
        return "用法：" + _GAME_USAGE
    # 人工命令与 Web 使用同一个入口，模型输入仍由 console 校验 Session。
    result = await console(_web_ctx(), {}, params)
    return result.get("result") or result.get("error") or "已执行"


COMMANDS = {
    "game": {"permission": "game", "description": "人工开关游戏机：" + _GAME_USAGE,
             "handler": _game_command},
}


async def console(ctx, item: Dict[str, Any], params: Dict[str, Any]):
    params = params if isinstance(params, dict) else {}
    op = str(params.get("op") or "").strip().lower()
    if op in ("close", "off", "shutdown", "quit"):
        op = "stop"
    elif op in ("open", "on", "launch"):
        op = "start"

    if op == "input":
        if not _is_game_session(ctx):
            return {"error": "只有当前 game 决策轮可以输入 input；其他 session 可以开机、关机、查看状态。\n" + _ops_text()}
        caller = _session_of(ctx)
        if (getattr(caller, "phase", "") == "finished"
                or (STATE.get("session_obj") is not None and caller is not STATE["session_obj"])):
            return {"error": "当前 game Session 已结束或已被替换，不能继续提交旧操作。"}
        caller_state = getattr(caller, "mod_state", {}).get("game") or {}
        if caller_state.get("connection_id", STATE["connection_id"]) != STATE["connection_id"]:
            # 重连时调用方会保留到开机回执，但旧决策上下文不能操作新连接。
            return {"error": "当前 game Session 属于旧连接，请等待新画面对应的游戏决策会话。"}
        if _job_state().get("round_ended"):
            return {"result": END_BLOCK_RESULT, "consume": False}

    if op == "status" or not params:
        return {"result": _summary(), "consume": False}

    if not op:
        help_text = _input_help() if _is_game_session(ctx) and _job_state().get("status") == "running" else _ops_text()
        return {"error": "缺少游戏机操作 op。游戏动作应放在 input 对象内。\n" + help_text}

    if op == "list":
        if _job_state().get("status") not in ("running", "connecting"):
            return {"result": _summary(), "consume": False}
        return {"result": _game_list() + "\n" + _summary(), "consume": False}

    if op == "start":
        game_id = str(params.get("game") or "").strip()
        # 未指定游戏时仅展示列表，不能启动、切换或取消已有连接。
        if not game_id:
            return {"result": "请在 game 中填写要启动的游戏ID。\n" + _game_list(), "consume": False}
        game = _game(game_id)
        if not game:
            return {"error": "没有配置这个游戏\n" + _game_list()}
        game_id = str(game.get("id") or game_id)
        if game_id in DEBUG_GAMES:
            return {"error": "该游戏正在手动调试，请先断开调试连接。"}
        return await _start(game_id, _session_of(ctx))

    if op == "stop":
        async with _start_lock():
            await _cancel_start()
            STATE["start_task"] = None
            await _close(send_stop=True)
        return {"result": "游戏机已关机（只断开外部连接）。", "consume": False}

    if op == "snapshot":
        if _job_state()["status"] != "running" or STATE.get("ws") is None:
            return {"error": "游戏机没开机\n" + _ops_text()}
        if STATE.get("waiting") is not None:
            return {"error": "游戏正在处理上一条请求，请等待结果。"}
        connection_id = STATE["connection_id"]
        loop = asyncio.get_running_loop()
        fut = loop.create_future()
        _set_waiting(fut)
        try:
            await _send({"type": "snapshot"})
            result = await asyncio.wait_for(fut, timeout=8)
        except asyncio.TimeoutError:
            if connection_id == STATE["connection_id"]:
                _resolve_waiting({})
            return {"error": "游戏没有返回画面"}
        except Exception as exc:
            if connection_id == STATE["connection_id"]:
                _resolve_waiting({})
            return {"error": str(exc)}
        if connection_id != STATE["connection_id"]:
            return {"error": str(result.get("error") or "游戏连接已更换，旧画面请求已结束。")}
        if result.get("error"):
            return {"error": str(result["error"])}
        frame = result.get("frame")
        if isinstance(frame, dict):
            frame = STATE["logs"].prepare_frame(frame)
        if frame is not None and isinstance(frame, dict):
            _job_state()["frame"] = frame
            _job_state()["awaiting"] = bool(frame.get("awaiting_input", True))
        return {"result": _summary(), "consume": False}
    if op == "input":
        if _job_state()["status"] == "connecting":
            return {"error": "游戏还没返回第一帧，先等画面，不能输入\n" + _ops_text()}
        if _job_state()["status"] != "running" or STATE.get("ws") is None:
            return {"error": "游戏机没开机\n" + _ops_text()}
        data = params.get("input")
        if not isinstance(data, dict):
            return {"error": "input 必须是对象。\n" + _input_help()}
        if STATE.get("waiting") is not None:
            return {"error": "游戏正在处理上一条请求，请等待结果。"}
        connection_id = STATE["connection_id"]
        timeout = _input_timeout(_game(STATE.get("game") or ""))
        reason = str(params.get("reason") or data.get("reason") or "").strip()
        if len(reason) > 200:
            reason = reason[:200]
        loop = asyncio.get_running_loop()
        fut = loop.create_future()
        _set_waiting(fut)
        try:
            payload = {"type": "input", "input": data}
            if reason:
                payload["reason"] = reason
            control = getattr(getattr(ctx, "toolbox", None), "control", None)
            session = getattr(control, "session", None)
            if session is not None:
                payload["job_id"] = getattr(session, "job_id", "")
                _job_state()["job_id"] = payload["job_id"]
            _job_state()["awaiting_hang"] = True
            _job_state()["hang_frame"] = None
            await _send(payload)
            input_log = _job_state().setdefault("input_log", [])
            input_log.append({"input": json.dumps(data, ensure_ascii=False), "reason": reason})
            del input_log[:-8]
            result = await asyncio.wait_for(fut, timeout=timeout)
        except asyncio.TimeoutError:
            if connection_id == STATE["connection_id"]:
                _resolve_waiting({})
                _job_state()["awaiting_hang"] = False
                _job_state()["hang_frame"] = None
            return {"result": "等待操作结果超时，本次输入是否生效未知。"
                              "<|以随后收到的画面为准。在状态未确认前，避免重复提交同一个输入。|>",
                    "consume": False}
        except Exception as exc:
            if connection_id == STATE["connection_id"]:
                _resolve_waiting({})
                _job_state()["awaiting_hang"] = False
                _job_state()["hang_frame"] = None
            return {"error": str(exc)}
        if connection_id != STATE["connection_id"]:
            return {"error": str(result.get("error") or "游戏连接已更换，旧操作不再继续。")}
        result_job = str(result.get("job_id") or "")
        session_obj = STATE.get("session_obj")
        if session_obj is not None and not session_obj.accepts(result_job):
            log.info("game stale result dropped job=%s active=%s",
                     result_job, session_obj.job_id)
            return {"error": "收到旧回合的游戏结果，已丢弃"}
        active_job = str(_job_state().get("job_id") or "")
        if result_job and active_job and result_job != active_job:
            log.info("game stale result dropped job=%s active=%s", result_job, active_job)
            return {"error": "收到旧回合的游戏结果，已丢弃"}
        # result 的画面保留采集时间，日志取展示时同局的最新窗口。
        result_frame = result.get("frame")
        if isinstance(result_frame, dict):
            result_frame = STATE["logs"].prepare_frame(result_frame)
        view = _frame_view(result_frame) if isinstance(result_frame, dict) else ""
        status = str(result.get("status") or "")
        if status == "hang":
            token = "%s:%s" % (STATE.get("session") or "game", STATE.get("seq"))
            _job_state()["hang_token"] = token
            control = getattr(ctx.toolbox, "control", None)
            if control is not None:
                control.wait_for_event(token, "等待游戏下一帧")
            # 这里只表示工具已设置 control；真正登记前的续帧由 Registry.pending 接住。
            _job_state()["wait_registered"] = True
            pending = _job_state().pop("hang_frame", None)
            log.info("game input hang token=%s pending_frame=%s", token, pending is not None)
            if pending is not None:
                await _deliver_hang_frame(pending, token)
            return {"result": "操作已提交。", "consume": False}
        if status == "end":
            _mark_round_ended()
            _job_state()["recovery_attempts"] = 0
            log.info("game end received: job=%s round_ended=True",
                     _job_state().get("job_id"))
            control = getattr(ctx.toolbox, "control", None)
            if control is not None:
                control.reset()
            if result.get("error"):
                return {"result": str(result["error"]) + " " + END_TAIL, "consume": False}
            return {"result": END_RESULT, "consume": False}
        if status in ("reject", "error"):
            reason = str(result.get("message") or result.get("reason") or "未知原因")
            return {"error": f"游戏返回操作失败，原因：{reason}\n"
                             "<|按当前画面重新选择动作；目标或选项已变化时，以最新画面为准。|>\n"
                             + ((view + "\n") if view else "") + _input_help(result_frame)}
        return {"result": "已输入。" + (("\n" + view) if view else ""), "consume": False}

    help_text = _input_help() if _is_game_session(ctx) and _job_state().get("status") == "running" else _ops_text()
    return {"error": "不认识的游戏机操作：%s\n%s" % (op, help_text)}


ACTIONS["console"] = console


def build_job(world, payload):
    """game job 的完整 spec；engine 不包含任何 game 专属规则。"""
    from datetime import datetime
    from world.prompt import build_messages

    now = datetime.now().astimezone()
    text = ""
    if isinstance(payload, dict):
        text = str(payload.get("text") or "")
    text = text or "游戏机有新画面。"
    frame = payload.get("frame") if isinstance(payload, dict) else None
    if isinstance(frame, dict):
        text += "\n" + _frame_view(frame)
    try:
        budget = int(payload.get("max_tokens") or 2000) if isinstance(payload, dict) else 2000
    except (TypeError, ValueError):
        budget = 2000
    messages = build_messages(
        world.cfg, world.persona, world.state, world.relations,
        world.memory, world.room, now, scene="game", conversation="game",
        incoming="【游戏机】" + text, groups=world.groups, ids=world.ids,
        extra_sections=lambda: world.mod_prompt_sections("game"),
        mod_status=world.mod_status_lines(),
    )
    return {
        "messages": messages,
        "execution_overrides": {"generation_max_tokens": budget} if isinstance(payload, dict) and "max_tokens" in payload and payload.get("max_tokens_explicit", True) else {},
        "scene": "game",
        "conversation": "game",
        "ctx": {"scene": "game", "conversation": "game"},
        "rounds": 15,
        "allow_tools_last": True,
        "max_tokens": budget,
        "now": now,
    }


async def _run_game_session(world, session):
    return await world.run_scene_job("game", session.job.payload, session=session)


JOB_SPECS = {"game": build_job}
SESSION_HANDLERS = {"game": _run_game_session}
SESSION_KINDS = {"game"}


def SETUP(world) -> None:
    STATE["world"] = world


def create_session(world, job, scheduler, job_id="", round_id="", conv=""):
    """game mod 的 SessionFactory；game 专属状态挂在 Session 上。"""
    from world.stack import Session
    session = Session(job=job, scheduler=scheduler, job_id=job_id,
                      round_id=round_id, scene="game", conv=conv)
    previous = _job_state()
    session.mod_state = {
        "game": GameState(
            game=STATE.get("game"),
            connection_id=STATE["connection_id"],
            status=previous.get("status"),
            frame=previous.get("frame"),
            job_id=job_id,
            round_id=round_id,
            recovery_attempts=previous.get("recovery_attempts", 0),
        ),
    }
    STATE["session_obj"] = session
    return session


def status_lines():
    status = _job_state().get("status")
    label = {"running": "%s 运行中" % (STATE.get("game") or ""),
             "connecting": "等待第一帧", "idle": "关闭"}.get(status, str(status))
    return ["游戏机：%s；最近状态变化：%s" % (label, STATE.get("status_changed_at") or "未记录")]


async def shutdown() -> None:
    async with _start_lock():
        await _cancel_start()
        await _close()

def _web_ctx():
    world = STATE.get("world")
    control = getattr(world, "control", None)
    return SimpleNamespace(toolbox=SimpleNamespace(control=control))


def web_log(payload):
    import os
    from pathlib import Path as _Path
    path = _Path(os.environ.get("APPDATA", "")) / "SlayTheSpire2" / "logs" / "whalebridge.log"
    try:
        lines = int(payload.get("lines") or 200)
    except (TypeError, ValueError):
        lines = 200
    lines = max(20, min(1000, lines))
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
        rows = text.splitlines()
        return {"path": str(path), "log": "\n".join(rows[-lines:])}
    except Exception as exc:
        return {"path": str(path), "log": "", "error": str(exc)}

def web_status(payload):
    return {
        "ok": True,
        "status": _job_state().get("status"),
        "game": STATE.get("game"),
        "awaiting": _job_state().get("awaiting"),
        "summary": _summary(),
        "frame": _job_state().get("frame"),
        "games": [{"id": str(g.get("id") or ""), "name": str(g.get("name") or g.get("id") or ""),
                   "input_timeout": _input_timeout(g)}
                  for g in _games()],
    }


async def web_command(payload):
    params = payload.get("params") if isinstance(payload, dict) else None
    if not isinstance(params, dict):
        params = {k: v for k, v in (payload or {}).items() if k != "token"}
    result = await console(_web_ctx(), {}, params)
    return {
        "ok": "error" not in result,
        "result": result,
        "status": _job_state().get("status"),
        "game": STATE.get("game"),
        "awaiting": _job_state().get("awaiting"),
        "summary": _summary(),
        "frame": _job_state().get("frame"),
    }


async def web_debug(request):
    game_id = request.query.get("game", "")
    game = _game(game_id) if game_id else None
    if not game or not game.get("url"):
        raise web.HTTPNotFound(text="没有配置这个游戏")
    start_task = STATE.get("start_task")
    occupied = STATE.get("game") == game_id and (
        _job_state().get("status") != "idle" or (start_task is not None and not start_task.done())
    )
    if occupied or game_id in DEBUG_GAMES:
        ws = web.WebSocketResponse()
        await ws.prepare(request)
        await ws.send_json({"type": "error", "message": "该游戏已有连接，请先断开调试或关闭模型的游戏机。"})
        await ws.close()
        return ws
    cfg = _cfg()
    token = load_secrets().get("game.token", str(cfg.get("token") or ""))
    # 连接前登记，防止调试客户端和游戏机同时抢占同一台游戏。
    DEBUG_GAMES.add(game_id)
    try:
        return await relay(request, game, token, float(cfg.get("connect_timeout") or 10))
    finally:
        DEBUG_GAMES.discard(game_id)


WEB_ACTIONS = {"status": web_status, "command": web_command, "log": web_log}
WEB_ROUTES = (WebRoute("/debug", web_debug),)
