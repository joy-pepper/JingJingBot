"""NapCat 入站图片入库与单层引用展开；不添加内核状态或出站协议操作。"""
import asyncio
import base64
from collections import OrderedDict
from datetime import datetime
import json
import logging
import math
import time
from urllib.parse import urlsplit

from mod.napcat.config import qq_number
from mod.napcat.identity import safe_name, quoted_name
from world.imagestore import MAX_BYTES, ImageError
from world.message_policy import is_user_blocked

log = logging.getLogger("world.napcat")


def message_id(value):
    """OneBot 消息号可为负整数；不把任意正文或结构符号当作编号。"""
    text = str(value) if type(value) in (str, int) else ""
    number = text[1:] if text.startswith("-") else text
    return text if number.isascii() and number.isdecimal() and len(number) <= 20 else ""


def display_time(value):
    try:
        if type(value) in (int, float) and math.isfinite(value) and value > 0:
            return datetime.fromtimestamp(value).astimezone().strftime("%Y-%m-%d %H:%M:%S")
    except (ValueError, OverflowError, OSError):
        pass
    return "时间未知"


class MessageMedia:
    def __init__(self, transport, segments, render):
        self.transport, self.segments, self.render_text = transport, segments, render
        # 只缓存已接收消息的有界展示文本，键包含会话；不保存原图、凭据或跨会话历史。
        self.cache = OrderedDict()

    def clear(self):
        self.cache.clear()

    def _scope(self, event):
        return ("group", qq_number(event.get("group_id"))) if event.get("message_type") == "group" else ("private", qq_number(event.get("user_id")))

    def _prune(self):
        now = time.monotonic()
        while self.cache and (len(self.cache) >= 1024 or now - next(iter(self.cache.values()))[0] > 3600):
            self.cache.popitem(last=False)

    async def render(self, event, conv, gid, user, name):
        t = self.transport
        self._prune()
        # 所有图片和引用共用一次入站预算，故障时保留正文，不拖住后续消息。
        budget = {"deadline": time.monotonic() + t.settings.media_timeout_seconds, "images": 0}
        rows = self.segments(event.get("message"))
        source = {"scene": "group" if gid else "c2c", "conversation": conv,
                  "user_id": user, "nickname": name, "short_id": t.world.ids.person_code(user),
                  "msg_id": str(event["message_id"])}
        images = await self._images(rows, source, budget)
        at = lambda target: t._mention_label(target, gid)
        # 当前消息的图片优先入库；缓存正文不含已展开的引用，避免引用链逐次膨胀。
        plain, _ = self.render_text(rows, t.settings.self_id, at, format_image=lambda d: images[id(d)])
        scope = self._scope(event)
        replies = {}
        for row in rows:
            if row.get("type") != "reply":
                continue
            data = row["data"]
            if replies:
                replies[id(data)] = "[引用消息（仅展开第一条）] "
            else:
                replies[id(data)] = await self._quote(data.get("id"), event, conv, gid, budget)
        text, _ = self.render_text(rows, t.settings.self_id, at,
                                  format_image=lambda d: images[id(d)],
                                  format_reply=lambda d: replies[id(d)])
        self.cache[scope + (str(event["message_id"]),)] = (time.monotonic(), {
            "sender": qq_number(event.get("user_id")), "name": name, "time": event.get("time"), "text": plain,
        })
        return text

    async def _wait(self, action, budget):
        remaining = budget["deadline"] - time.monotonic()
        if remaining <= 0:
            raise asyncio.TimeoutError()
        return await asyncio.wait_for(action(), min(8.0, remaining))

    async def _images(self, rows, source, budget):
        result = {}
        for row in rows:
            if row.get("type") != "image":
                continue
            data = row["data"]
            if budget["images"] >= self.transport.settings.max_images_per_message:
                result[id(data)] = "[图片（超出本条下载数量上限）]"
                continue
            budget["images"] += 1
            try:
                meta = await self._wait(lambda: self._image(data, source), budget)
                result[id(data)] = "[图片 #%s]" % meta["id"]
            except Exception as exc:
                # 下载地址可能带签名，不把 URL、远端路径或任意错误正文写进日志/上下文。
                timeout = isinstance(exc, asyncio.TimeoutError)
                log.warning("NapCat 图片入库失败：msg=%s kind=%s", source["msg_id"], type(exc).__name__)
                result[id(data)] = "[图片（下载超时）]" if timeout else "[图片（下载失败，暂不可查看）]"
        return result

    @staticmethod
    def _url(value):
        if not isinstance(value, str):
            return ""
        try:
            url = urlsplit(value)
            if url.scheme in ("http", "https") and url.hostname and not url.username and not url.password:
                return value
        except ValueError:
            pass
        return ""

    async def _image(self, data, source):
        store = getattr(self.transport.world, "images", None)
        if store is None:
            raise ImageError("图片仓库不可用")
        url = self._url(data.get("url")) or self._url(data.get("file"))
        if url:
            try:
                return await store.from_url(url, source=source)
            except Exception:
                pass
        file = data.get("file")
        if not isinstance(file, str) or not file or len(file) > 2048:
            raise ImageError("没有可获取的图片标识")
        # file 仅交给 NapCat 解析，绝不按收到的路径读取内核机器文件。
        resolved = await self.transport.rpc("get_image", {"file": file})
        if not isinstance(resolved, dict):
            raise ImageError("图片信息无效")
        url = self._url(resolved.get("url")) or self._url(resolved.get("file"))
        if url:
            return await store.from_url(url, source=source)
        encoded = resolved.get("base64")
        if isinstance(encoded, str) and 0 < len(encoded) <= ((MAX_BYTES + 2) // 3) * 4:
            data_bytes = base64.b64decode(encoded, validate=True)
            ext = store._sniff(data_bytes)
            if ext:
                return store.save_bytes(data_bytes, ext, kind="qq", source=source)
        raise ImageError("NapCat 未提供可下载的图片或有效图片数据")

    def _same_scope(self, row, event):
        if row.get("message_type") != event.get("message_type"):
            return False
        if event.get("message_type") == "group":
            return bool(qq_number(row.get("group_id"))) and qq_number(row.get("group_id")) == qq_number(event.get("group_id"))
        author = qq_number((row.get("sender") or {}).get("user_id"))
        peer = qq_number(event.get("user_id"))
        return author == peer or (author == self.transport.settings.self_id and qq_number(row.get("target_id")) == peer)

    async def _quote(self, value, event, conv, gid, budget):
        mid = message_id(value)
        if not mid:
            return "[引用消息（编号无效）] "
        t = self.transport
        try:
            cached = self.cache.get(self._scope(event) + (mid,))
            if cached:
                row = cached[1]
            else:
                row = await self._wait(lambda: t.rpc("get_msg", {"message_id": int(mid)}), budget)
                if not isinstance(row, dict) or message_id(row.get("message_id")) != mid:
                    return "[引用消息 %s（返回内容无效）] " % mid
                # 无法核实会话归属时不展示；不从别的群或私聊补入历史。
                if not self._same_scope(row, event):
                    return "[引用消息 %s（无法确认属于当前会话）] " % mid
                info = row.get("sender") if isinstance(row.get("sender"), dict) else {}
                sender = qq_number(info.get("user_id"))
                if not sender:
                    return "[引用消息 %s（作者未知）] " % mid
                if self._blocked(sender):
                    return "[引用消息 %s（作者已屏蔽，内容不展示）] " % mid
                user = t.world.aliases.resolve("napcat:%s:user:%s" % (t.settings.self_id, sender))
                name = safe_name(info.get("card") or info.get("nickname") or sender)
                source = {"scene": "group" if gid else "c2c", "conversation": conv,
                          "user_id": user, "nickname": name, "short_id": t.world.ids.person_code(user), "msg_id": mid}
                segments = self.segments(row.get("message"))
                images = await self._images(segments, source, budget)
                body, _ = self.render_text(segments, t.settings.self_id, lambda target: t._mention_label(target, gid),
                                           format_image=lambda d: images[id(d)])
                row = {"sender": sender, "name": name, "time": row.get("time"), "text": body}
            if self._blocked(row["sender"]):
                return "[引用消息 %s（作者已屏蔽，内容不展示）] " % mid
            user = t.world.aliases.resolve("napcat:%s:user:%s" % (t.settings.self_id, row["sender"]))
            code = t.world.ids.person_code(user)
            limit = t.settings.quote_max_chars
            body = row["text"][:limit] + ("…（引用已截断）" if len(row["text"]) > limit else "")
            # 将原文作为带引号的数据展示，不能靠换行伪造当前发言者或系统字段。
            return ("[引用消息 %s；原作者QQ：%s %s；%s：%s；原消息时间：%s；原文：%s] "
                    % (mid, row["sender"], code, "群备注" if gid else "QQ昵称", quoted_name(row["name"]),
                       display_time(row["time"]), json.dumps(body, ensure_ascii=False)))
        except Exception as exc:
            log.warning("NapCat 引用读取失败：msg=%s kind=%s", mid, type(exc).__name__)
            reason = "读取超时" if isinstance(exc, asyncio.TimeoutError) else "读取失败或原消息已不可用"
            return "[引用消息 %s（%s）] " % (mid, reason)

    def _blocked(self, sender):
        return is_user_blocked(self.transport.world, "napcat:%s:user:%s" % (self.transport.settings.self_id, sender))
