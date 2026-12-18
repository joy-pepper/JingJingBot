# -*- coding: utf-8 -*-
"""把 QQ 平台事件与 World 消息相互转换。"""
from __future__ import annotations

import asyncio
import re
import logging

from world.faces import render as render_faces
from world.scheduler import IncomingMessage
from world.message_policy import is_user_blocked
import time
from typing import Dict, Optional, Tuple

import botpy

from mod.qq.qq import QQ, QQApiError, strip_mentions


log = logging.getLogger("world.qq")

PASSIVE_WINDOW = 59 * 60
GROUP_PASSIVE_WINDOW = 4.5 * 60


class QQBot(botpy.Client):
    def __init__(self, world, submit, settings, **kwargs):
        super().__init__(**kwargs)
        self.world = world
        self.submit = submit
        self.settings = settings
        self.qq: Optional[QQ] = None
        self.me_id = ""
        self._msg_ids: Dict[str, Tuple[str, float]] = {}
        self._seq: Dict[str, int] = {}
        self._seen: Dict[str, float] = {}
        self.sent = 0
        self._connections = set()
        self._events = set()

    def next_connection(self):
        # botpy 的分片池在断线时重排可恢复的会话。
        pool = self._connection
        if not self.is_closed() and pool._session_list:
            interval = round(5 / self._ws_ap["session_start_limit"]["max_concurrency"])
            return pool.multi_run(interval)
        return None

    async def bot_connect(self, session):
        # SDK 的连接任务由分片池创建，关闭渠道时也要结束这些子任务。
        task = asyncio.current_task()
        self._connections.add(task)
        try:
            await super().bot_connect(session)
        finally:
            self._connections.discard(task)

    def _schedule_event(self, coro, event_name, *args, **kwargs):
        task = super()._schedule_event(coro, event_name, *args, **kwargs)
        self._events.add(task)
        task.add_done_callback(self._events.discard)
        return task

    async def close(self):
        tasks = (self._connections | self._events) - {asyncio.current_task()}
        for task in tasks:
            task.cancel()
        try:
            await asyncio.gather(*tasks, return_exceptions=True)
        finally:
            await super().close()

    async def on_ready(self) -> None:
        self.qq = QQ(self, self.settings)
        try:
            me = await self.api.me()
            self.me_id = (getattr(me, "id", "") or "").strip()
        except Exception:
            self.me_id = ""
    async def send_message(self, target: str, text: str) -> None:
        if not target:
            log.info("没有发送目标，跳过：%s", text)
            return
        try:
            if target.startswith("group:"):
                msg_id = self._fresh(target, GROUP_PASSIVE_WINDOW)
                seq = 1
                key = ""
                if msg_id:
                    key = target + "|" + msg_id
                    seq = self._seq.get(key, 0) + 1
                if not msg_id:
                    log.warning("群回复窗口已过期（>5 分钟），这条发不出去：%s", text[:30])
                    return
                delivered = await self.qq.send_text(
                    target[6:], text, msg_id=msg_id, start_seq=seq, kind="group")
                if key:
                    self._seq[key] = self.qq.last_seq
                    if len(self._seq) > 60:
                        self._seq.clear()
            else:
                msg_id = self._fresh(target)
                seq = 1
                key = ""
                if msg_id:
                    key = target + "|" + msg_id
                    seq = self._seq.get(key, 0) + 1
                delivered = await self.qq.send_text(
                    target, text, msg_id=msg_id, start_seq=seq, kind="c2c")
                if key:
                    self._seq[key] = self.qq.last_seq
                    if len(self._seq) > 60:
                        self._seq.clear()
            if delivered:
                self.sent += 1
                log.info("已发送 → %s：%s", target[:14], text[:40])
            else:
                log.warning("没发出去（可能被平台去重或额度用尽）→ %s：%s", target[:14], text[:30])
        except QQApiError as exc:
            if exc.code in (40034005, 40034004):
                log.warning("回复窗口已过期，这条没发出去：%s", text[:30])
            else:
                log.error("发送失败：%s", exc)
        except Exception:
            log.exception("发送异常")

    def _fresh(self, user_id: str, window: float = PASSIVE_WINDOW) -> Optional[str]:
        item = self._msg_ids.get(user_id)
        if not item:
            return None
        msg_id, stamp = item
        return msg_id if time.time() - stamp < window else None

    def _dupe(self, msg_id: str) -> bool:
        now = time.time()
        if msg_id in self._seen and now - self._seen[msg_id] < 600:
            return True
        self._seen[msg_id] = now
        for key, val in list(self._seen.items()):
            if now - val > 600:
                self._seen.pop(key, None)
        return False

    def _nickname(self, openid: str) -> str:
        rel = self.world.relations.get(openid)
        return (rel or {}).get("nickname", "")

    # ---------- 入站 ----------
    async def _image_marks(self, message, scene: str, conversation: str,
                           user_id: str, nickname: str) -> str:
        """收到的图立刻下载，返回 " [图片 #id]" 这样的标记。"""
        rows = getattr(message, "attachments", None) or []
        if not rows:
            return ""
        marks = []
        for att in rows:
            url = att.get("url") if isinstance(att, dict) else getattr(att, "url", "")
            if not url:
                continue
            try:
                short = self.world.ids.person_code(user_id)
            except Exception:
                short = ""
            source = {"scene": scene, "conversation": conversation,
                      "user_id": user_id, "nickname": nickname,
                      "short_id": short,
                      "msg_id": getattr(message, "id", "") or ""}
            try:
                meta = await self.world.images.from_url(url, source=source)
                label = ("来自 %s%s" % (nickname, short)) if nickname else ("来自 %s" % short)
                marks.append("[图片 #%s %s]" % (meta.get("id", "?"), label))
            except Exception as exc:
                log.warning("图片下载失败：%s", str(exc)[:80])
                marks.append("[图片（没下下来）]")
        return (" " + " ".join(marks)) if marks else ""

    async def on_c2c_message_create(self, message) -> None:
        openid = getattr(getattr(message, "author", None), "user_openid", "")
        if not openid:
            return
        if is_user_blocked(self.world, openid):
            return
        if self._dupe(getattr(message, "id", "")):
            return
        if not self.settings.allowed(openid):
            log.info("忽略非白名单私聊：%s", openid[:12])
            return
        text = render_faces((getattr(message, "content", "") or "").strip())
        marks = await self._image_marks(message, "c2c", openid, openid,
                                        self._nickname(openid) or "")
        text = (text + marks).strip()
        if not text:
            return
        self._msg_ids[openid] = (message.id, time.time())
        if await self.world.commands.handle(openid, self._nickname(openid) or "", text,
                                            channel="qq",
                                            reply=lambda out: self.send_message(openid, out)):
            return
        uid = self.world.aliases.resolve(openid)
        await self.submit(
            IncomingMessage(uid, text, self._nickname(uid), "c2c",
                            reply_to="qq:" + openid, conversation=uid))

    async def on_group_at_message_create(self, message) -> None:
        await self._handle_group_message(message, force_mention=True)

    async def on_group_message_create(self, message) -> None:
        await self._handle_group_message(message, force_mention=False)

    async def _handle_group_message(self, message, force_mention: bool = False) -> None:
        """统一群消息处理：文本、图片、@ 都走这里。"""
        # 关闭群聊时，群消息在任何下载、归档或命令处理之前退出。
        if not self.settings.enable_group:
            return
        gid = getattr(message, "group_openid", "") or ""
        author = getattr(message, "author", None)
        if isinstance(author, dict):
            member = author.get("member_openid") or ""
            name = author.get("username") or (member[:6] if member else "有人")
        else:
            member = getattr(author, "member_openid", "") or ""
            name = getattr(author, "username", "") or (member[:6] if member else "有人")
        if not gid or not member:
            return
        if is_user_blocked(self.world, member):
            return
        if self._dupe(getattr(message, "id", "") or ""):
            return

        box = self.world.groups
        item = box.ensure(gid)
        mentions = getattr(message, "mentions", []) or []
        text = render_faces(re.sub(r"<@!?[^>]+>", "",
                                   getattr(message, "content", "") or "").strip())
        marks = await self._image_marks(message, "group", "group:" + gid,
                                        self.world.aliases.resolve(member),
                                        self._nickname(member) or name)
        text = (text + marks).strip()
        try:
            self.world.ids.person_no(member)
        except Exception:
            pass

        mentioned = force_mention
        bot_openid = item.get("bot_member_openid") or ""
        for men in mentions:
            if not men.get("bot"):
                continue
            if self.me_id and men.get("id") == self.me_id:
                mentioned = True
                if men.get("member_openid") and men["member_openid"] != bot_openid:
                    item["bot_member_openid"] = men["member_openid"]
                    bot_openid = men["member_openid"]
                    box.save()
            elif bot_openid and men.get("member_openid") == bot_openid:
                mentioned = True
        if not mentioned and not bot_openid:
            bots = [m for m in mentions if m.get("bot")]
            if len(bots) == 1:                      # 先学着，之后有 me_id 再校准
                item["bot_member_openid"] = bots[0].get("member_openid") or ""
                bot_openid = item["bot_member_openid"]
                box.save()
                mentioned = bool(bot_openid)

        self.world.observe_group_member(gid, self.world.aliases.resolve(member), name)

        # 群里的命令：必须先 @ 她，再看是不是 %
        if mentioned and text.lstrip(" \t\u3000").startswith("%"):
            self._msg_ids["group:" + gid] = (getattr(message, "id", "") or "", time.time())
            uid_cmd = self.world.aliases.resolve(member)
            if await self.world.commands.handle(
                    uid_cmd, name, text, channel="group",
                    reply=lambda out: self.send_message("group:" + gid, out)):
                return
        box.log(gid, self.world.aliases.resolve(member), name, text, mention=mentioned,
                msg_id=getattr(message, "id", "") or "")

        if box.muted(gid):
            return
        if not mentioned:
            return

        self._msg_ids["group:" + gid] = (getattr(message, "id", "") or "", time.time())
        uid = self.world.aliases.resolve(member)
        await self.submit(IncomingMessage(
            uid, text or "（@了你）", name, "group",
            reply_to="qq:group:" + gid, conversation="group:" + gid,
            mention=True, message_id=str(getattr(message, "id", "") or "")))

    async def on_error(self, event_method: str, *args, **kwargs) -> None:
        log.exception("事件 %s 处理异常", event_method)


class RawGroupMessage:
    """botpy 的 GroupMessage 丢了昵称/mentions 细节，这里直接用原始字段。"""

    def __init__(self, payload: dict):
        data = payload.get("d", {}) or {}
        self.id = data.get("id", "")
        self.content = data.get("content", "") or ""
        self.group_openid = data.get("group_openid", "")
        self.timestamp = data.get("timestamp", "")
        self.author = data.get("author", {}) or {}
        self.mentions = data.get("mentions", []) or []
        self.attachments = data.get("attachments", []) or []


def patch_group_at_user() -> None:
    """botpy 的 GroupMessage._User 丢了 username，这里补回来。"""
    from botpy.message import GroupMessage
    user_cls = getattr(GroupMessage, "_User", None)
    if user_cls is None or hasattr(user_cls, "username"):
        return
    original = user_cls.__init__

    def _init(self, data):
        original(self, data)
        self.username = (data or {}).get("username") or ""

    user_cls.__init__ = _init
    log.info("已补全群 @ 消息的 username 解析")


def install_group_full_mode() -> None:
    """botpy 1.2.1 没有 GROUP_MESSAGE_CREATE 的解析，这里补一个。"""
    from botpy.connection import ConnectionState

    if hasattr(ConnectionState, "parse_group_message_create"):
        return

    def parse_group_message_create(self, payload):
        _message = RawGroupMessage(payload)
        self._dispatch("group_message_create", _message)

    ConnectionState.parse_group_message_create = parse_group_message_create
    log.info("已补全量群消息事件解析（GROUP_MESSAGE_CREATE）")
