"""正向 WebSocket：收包与业务处理分离，避免命令等待自己的 API 回执而死锁。"""
import asyncio
from collections import OrderedDict
import json
import logging
import math
import re
import time
from uuid import uuid4

import aiohttp

from mod.napcat.config import qq_number
from mod.napcat.identity import safe_name, quoted_name, sender_header
from mod.napcat.media import MessageMedia
from world.scheduler import IncomingMessage
from world.transport import AddressError, Transport
from world.message_policy import is_user_blocked

log = logging.getLogger("world.napcat")
_CQ = re.compile(r"\[CQ:([^,\]]+)((?:,[^\]]*)?)\]")


class NapCatError(ConnectionError):
    """仅包含模组自己生成的可展示错误，不包含网络凭据或服务端自由文本。"""


def _unescape(text):
    # 必须最后解码 &amp;，避免把转义过的普通文字再解释为控制段。
    return text.replace("&#91;", "[").replace("&#93;", "]").replace("&#44;", ",").replace("&amp;", "&")


def message_segments(message):
    """只解析协议层 CQ；text 段内的 CQ 字样不会再次执行。"""
    if isinstance(message, str):
        segments, offset = [], 0
        for match in _CQ.finditer(message):
            segments.append({"type": "text", "data": {"text": _unescape(message[offset:match.start()])}})
            data = dict(part.split("=", 1) for part in match[2].lstrip(",").split(",") if "=" in part)
            segments.append({"type": match[1], "data": {k: _unescape(v) for k, v in data.items()}})
            offset = match.end()
        segments.append({"type": "text", "data": {"text": _unescape(message[offset:])}})
    else:
        segments = message if isinstance(message, list) else []
    return [s for s in segments if isinstance(s, dict) and isinstance(s.get("data"), dict)]


def render_message(message, self_id, format_at=None, *, format_image=None, format_reply=None):
    """命令保留原解析方式；展示可替换图片和引用，始终不执行嵌套 CQ 文字。"""
    segments = message_segments(message)
    parts, mentioned = [], False
    for segment in segments:
        if not isinstance(segment, dict) or not isinstance(segment.get("data"), dict):
            continue
        kind, data = segment.get("type"), segment["data"]
        if kind == "text":
            parts.append(str(data.get("text") or ""))
        elif kind == "at":
            target = str(data.get("qq") or "")
            if target == self_id:
                mentioned = True
            if target == "all":
                parts.append("@全体成员 ")
            elif qq_number(target):
                # 只有协议解析出的真实 at 段能补充身份；普通文本里的 @号码不做替换。
                if format_at is not None:
                    parts.append(format_at(target) + " ")
                elif target != self_id:
                    parts.append("@%s " % target)
        elif kind == "face":
            parts.append("[表情 %s]" % data.get("id", ""))
        elif kind == "reply":
            parts.append(format_reply(data) if format_reply else "[引用消息 %s] " % data.get("id", ""))
        elif kind == "image" and format_image:
            parts.append(format_image(data))
        else:
            parts.append({"image": "[图片]", "record": "[语音]", "video": "[视频]",
                          "file": "[文件]", "forward": "[合并转发]"}.get(kind, "[非文字消息]"))
    return "".join(parts).strip()[:8000], mentioned


class NapCatTransport(Transport):
    def __init__(self, world, submit, settings):
        self.world, self.submit, self.settings = world, submit, settings
        self.ws = None
        self.ready = asyncio.Event()
        self._tasks = []
        self._pending = {}
        self._events = asyncio.Queue(maxsize=512)
        self._seen = OrderedDict()
        self._stopping = False
        self.last_error = "尚未连接"
        self.media = MessageMedia(self, message_segments, render_message)

    async def start(self):
        if not self.settings.enabled or self._tasks:
            return
        self._stopping = False
        self._tasks = [asyncio.create_task(self._connect(), name="channel:napcat"),
                       asyncio.create_task(self._consume(), name="napcat:messages")]

    async def close(self):
        self._stopping = True
        self.last_error = "已停止"
        self.ready.clear()
        for task in self._tasks:
            task.cancel()
        await asyncio.gather(*self._tasks, return_exceptions=True)
        self._tasks.clear()
        self._fail_pending()
        self.media.clear()
        while not self._events.empty():
            self._events.get_nowait()

    def _fail_pending(self):
        # 断线后结果可能未知；只唤醒等待者，绝不把发送请求放到重连队列里重发。
        for future in self._pending.values():
            if not future.done():
                future.set_exception(NapCatError("NapCat 连接中断，本次请求结果未知；未自动重发"))
        self._pending.clear()

    async def _connect(self):
        headers = {"Authorization": "Bearer " + self.settings.token} if self.settings.token else {}
        async with aiohttp.ClientSession(headers=headers, timeout=aiohttp.ClientTimeout(total=None, sock_connect=10)) as http:
            while not self._stopping:
                reader = None
                try:
                    async with http.ws_connect(self.settings.ws_url, heartbeat=30, max_msg_size=2 * 1024 * 1024) as ws:
                        self.ws = ws
                        reader = asyncio.create_task(self._read(ws), name="napcat:receive")
                        login = await self.rpc("get_login_info", require_ready=False)
                        if not isinstance(login, dict) or qq_number(login.get("user_id")) != self.settings.self_id:
                            raise NapCatError("登录账号与配置 self_id 不一致，拒绝接入")
                        self.ready.set()
                        self.last_error = ""
                        log.info("NapCat 已连接，账号 %s（OneBot 11）", self.settings.self_id)
                        await reader
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    # 只展示本模组生成的解释和 HTTP 状态，不记录凭据或服务端自由文本。
                    if isinstance(exc, NapCatError):
                        self.last_error = str(exc)
                    elif isinstance(exc, aiohttp.WSServerHandshakeError):
                        self.last_error = "WebSocket 握手失败（HTTP %s），请检查 OneBot 地址与 token" % exc.status
                    else:
                        self.last_error = "连接不可用（%s）" % type(exc).__name__
                    log.warning("NapCat %s，%s 秒后重连", self.last_error, self.settings.reconnect_seconds)
                finally:
                    if not self._stopping and not self.last_error:
                        self.last_error = "连接已断开，正在重连"
                    self.ready.clear()
                    self.ws = None
                    if reader is not None:
                        reader.cancel()
                        await asyncio.gather(reader, return_exceptions=True)
                    self._fail_pending()
                await asyncio.sleep(self.settings.reconnect_seconds)

    async def _read(self, ws):
        async for packet in ws:
            if packet.type == aiohttp.WSMsgType.ERROR:
                break
            if packet.type != aiohttp.WSMsgType.TEXT:
                continue
            try:
                data = json.loads(packet.data)
            except (ValueError, TypeError):
                continue
            if not isinstance(data, dict):
                continue
            echo = data.get("echo")
            future = self._pending.get(echo) if isinstance(echo, str) else None
            if future is not None and not future.done() and "post_type" not in data:
                future.set_result(data)
            elif data.get("post_type") == "message":
                try:
                    self._events.put_nowait(data)
                except asyncio.QueueFull:
                    log.warning("NapCat 消息处理队列已满，丢弃一条推送")
        # 握手期间也要及时结束 RPC，不能等到整个请求超时才发现已断线。
        self._fail_pending()

    async def rpc(self, action, params=None, *, require_ready=True):
        ws = self.ws
        if ws is None or ws.closed or (require_ready and not self.ready.is_set()):
            raise NapCatError("NapCat 尚未连接或账号尚未确认")
        echo = uuid4().hex
        future = asyncio.get_running_loop().create_future()
        self._pending[echo] = future

        async def request():
            await ws.send_json({"action": action, "params": params or {}, "echo": echo})
            return await future

        try:
            reply = await asyncio.wait_for(request(), self.settings.request_timeout)
            if reply.get("status") != "ok" or type(reply.get("retcode")) is not int or reply["retcode"] != 0:
                # 不接受异步提交回执作为发送成功，也不把服务器自由文本原样写到模型上下文。
                code = reply.get("retcode") if type(reply.get("retcode")) is int else "无有效错误码"
                raise NapCatError("NapCat 拒绝或未确认请求 %s（retcode=%s）" % (action, code))
            return reply.get("data")
        except asyncio.TimeoutError:
            raise NapCatError("NapCat 请求 %s 超时，结果未知；未自动重发" % action) from None
        finally:
            self._pending.pop(echo, None)
            if not future.done():
                future.cancel()

    def _target(self, target):
        parts = str(target).split(":")
        if len(parts) != 3 or parts[0] != self.settings.self_id or parts[1] not in ("user", "group") or not qq_number(parts[2]):
            raise AddressError("NapCat 地址应为 napcat:登录QQ:user:对方QQ 或 napcat:登录QQ:group:群号")
        kind, number = parts[1:]
        if kind == "user":
            allowed = self.settings.enable_private and (not self.settings.allowed_users or number in self.settings.allowed_users)
        else:
            allowed = self.settings.enable_group and (not self.settings.allowed_groups or number in self.settings.allowed_groups)
        if not self.settings.enabled or not allowed:
            raise AddressError("NapCat 目标未启用或不在模组白名单内")
        return kind, number

    async def send(self, target, text):
        kind, number = self._target(target)
        # 始终发送 text 段，模型生成的 CQ 文字不会变成 @、文件或其它协议操作。
        data = await self.rpc("send_private_msg" if kind == "user" else "send_group_msg", {
            "user_id" if kind == "user" else "group_id": int(number),
            "message": [{"type": "text", "data": {"text": str(text)}}],
        })
        if not isinstance(data, dict) or type(data.get("message_id")) not in (str, int) or str(data["message_id"]) == "":
            raise NapCatError("NapCat 发送回执缺少 message_id，结果未知；未自动重发")

    def _duplicate(self, event, group):
        key = (event.get("message_type"), group, str(event.get("message_id")))
        now = time.monotonic()
        while self._seen and (now - next(iter(self._seen.values())) > 3600 or len(self._seen) >= 8192):
            self._seen.popitem(last=False)
        if key in self._seen:
            return True
        self._seen[key] = now
        return False

    async def _consume(self):
        while True:
            event = await self._events.get()
            await self.ready.wait()
            try:
                await self.on_message(event)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                log.warning("NapCat 消息处理失败（%s）", type(exc).__name__)

    def _mention_label(self, target, gid):
        """保留 QQ 号，并复用人物绑定和持久化短 ID；不创建关系或授予权限。"""
        identity = "napcat:%s:user:%s" % (self.settings.self_id, target)
        is_self = target == self.settings.self_id
        if is_self:
            user = identity
            name = self.world.display_name()
        else:
            user = self.world.aliases.resolve(identity)
            rel = self.world.relations.get(user) or {}
            members = (self.world.groups.get(gid) or {}).get("members", {}) if gid else {}
            # 有全局人物昵称时优先使用；否则优先当前群缓存，再使用已有群成员档案。
            name = ((rel.get("nickname") if not rel.get("is_member") else "")
                    or members.get(user) or members.get(identity) or rel.get("nickname") or "昵称未知")
        name = safe_name(name)
        code = self.world.ids.person_code(user)
        # 编号、账号在备注之外；备注即使包含别人的 QQ 或伪造标题，也不能关闭显示字段。
        label = "角色本人" if is_self else "通讯录称呼" if rel.get("nickname") and not rel.get("is_member") else "群备注"
        return "@%s（%s，%s：%s）" % (target, code, label, quoted_name(name))

    async def on_message(self, event):
        if not self.settings.enabled or event.get("post_type") != "message":
            return
        self_id = qq_number(event.get("self_id"))
        sender = qq_number(event.get("user_id"))
        kind = event.get("message_type")
        if self_id != self.settings.self_id or not sender or sender == self_id or kind not in ("private", "group"):
            return
        # 屏蔽发生在去重、人物观察、命令、流水和 Session 之前，不保留被屏蔽消息。
        if is_user_blocked(self.world, "napcat:%s:user:%s" % (self_id, sender)):
            return
        group = qq_number(event.get("group_id")) if kind == "group" else ""
        if kind == "group" and not group:
            return
        try:
            self._target(":".join((self_id, "group" if group else "user", group or sender)))
        except AddressError:
            return
        # 匿名/系统群消息不冒充真实用户，也不能执行该用户的聊天命令。
        if group and (event.get("anonymous") or event.get("sub_type") in ("anonymous", "notice")):
            return
        message_id = event.get("message_id")
        if type(message_id) not in (int, str) or not str(message_id) or len(str(message_id)) > 64 or self._duplicate(event, group):
            return
        command_text, mentioned = render_message(event.get("message"), self_id)
        if not command_text and not mentioned:
            return
        identity = "napcat:%s:user:%s" % (self_id, sender)
        user = self.world.aliases.resolve(identity)
        info = event.get("sender") if isinstance(event.get("sender"), dict) else {}
        name = safe_name(info.get("card") or info.get("nickname") or sender) or sender
        reply_to = "napcat:%s:%s:%s" % (self_id, "group" if group else "user", group or sender)
        gid = "napcat_%s_%s" % (self_id, group) if group else ""
        conv = "group:" + gid if group else user
        if group:
            box = self.world.groups
            box.ensure(gid, "NapCat群 " + group)
            self.world.observe_group_member(gid, user, name)
        # 命令由内核统一授权，绑定后的身份决定权限；群命令始终要求真实 @。
        if not group or mentioned:
            if await self.world.commands.handle(user, name, command_text, channel="napcat",
                                                reply=lambda out: self.send(reply_to[len("napcat:"):], out)):
                return
        # 命令使用去掉自身 @ 的原解析文本；流水与模型输入使用带身份标注的展示文本。
        text = await self.media.render(event, conv, gid, user, name)
        if group:
            self.world.groups.log(gid, user, name, text or "（@了你）", mention=mentioned,
                                  msg_id=str(event["message_id"]))
            # 即使没有 @，也登记已知群地址，后续可用群名主动发送；免打扰仍由通用群档案管理。
            self.world.state.data.setdefault("reply_routes", {})[conv] = reply_to
            if self.world.groups.muted(gid) or (self.settings.group_requires_mention and not mentioned):
                return
        ts = event.get("time")
        ts = float(ts) if type(ts) in (int, float) and math.isfinite(ts) and ts > 0 else time.time()
        # 身份展示由渠道生成，正文保持原来的 @ 渲染；不修改内部身份、命令内容或授权规则。
        display = sender_header(self.world, sender, user, name, group=bool(group)) + (text or "（@了你）")
        await self.submit(IncomingMessage(user, display, name, "group" if group else "c2c",
                                          reply_to=reply_to, conversation=conv, ts=ts,
                                          mention=bool(group and mentioned), message_id=str(message_id or "")))

    async def contacts(self, kind, query="", offset=0, limit=20):
        group = kind == "group"
        if not (self.settings.enable_group if group else self.settings.enable_private):
            return "NapCat %s未启用" % ("群聊" if group else "私聊")
        data = await self.rpc("get_group_list" if group else "get_friend_list")
        if not isinstance(data, list):
            raise NapCatError("NapCat 联系人列表格式不正确")
        rows = []
        for item in data:
            if not isinstance(item, dict):
                continue
            number = qq_number(item.get("group_id" if group else "user_id"))
            if not number:
                continue
            try:
                self._target("%s:%s:%s" % (self.settings.self_id, kind, number))
            except AddressError:
                continue
            name = safe_name((item.get("group_name") if group else item.get("remark") or item.get("nickname")) or number)
            searchable = " ".join((name, number, str(item.get("nickname") or ""), str(item.get("remark") or "")))
            if query and query.casefold() not in searchable.casefold():
                continue
            row = {"name": name, "address": "napcat:%s:%s:%s" % (self.settings.self_id, kind, number)}
            row["conversation"] = ("group:napcat_%s_%s" % (self.settings.self_id, number) if group
                                   else self.world.aliases.resolve(row["address"]))
            rows.append(row)
        return json.dumps({"total": len(rows), "offset": offset, "next_offset": offset + limit if offset + limit < len(rows) else None,
                           "items": rows[offset:offset + limit]}, ensure_ascii=False)
