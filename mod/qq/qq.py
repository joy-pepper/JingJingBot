# -*- coding: utf-8 -*-
"""QQ 开放平台消息发送层：分片、错误码处理、正在输入状态。

官方文档：
  单聊  POST /v2/users/{user_openid}/messages
  群聊  POST /v2/groups/{group_openid}/messages
  被动回复有效期 60 分钟，同一条消息最多回复 4 次（msg_seq 递增）。
"""
from __future__ import annotations

import json
import logging
import re
from typing import Any, Dict, List, Optional
from urllib.parse import quote

import aiohttp

from .config import QQConfig

log = logging.getLogger("world.qq.send")

API_HOST = "api.sgroup.qq.com"
SANDBOX_HOST = "sandbox.api.sgroup.qq.com"

# 常见业务错误码
CODE_DEDUP = 40054005       # 相同 msg_id + msg_seq 重复发送
CODE_TOO_LONG = {40054007, 40054018}   # 消息长度超限
CODE_EXPIRED = {304103, 40034005, 40034024}  # msg_id 过期 / 无效
CODE_NO_QUOTA = {40034128, 40034100}   # 被动回复次数或主动消息配额用尽
CODE_NO_FRIEND = 40054004   # 无好友关系（主动私信）

_SENTENCE_SPLIT = re.compile(r"(?<=[。！？!?；;])")
_MENTION = re.compile(r"<@!?\w+>")


class QQApiError(RuntimeError):
    def __init__(self, code: Optional[int], message: str, status: Optional[int] = None):
        super().__init__("QQ API [%s] %s" % (code, message))
        self.code = code
        self.message = message
        self.status = status


def strip_mentions(text: str) -> str:
    return _MENTION.sub("", text or "").strip()


def split_text(text: str, limit: int) -> List[str]:
    """把长文本切成不超过 limit 的若干段，尽量在段落/句子处断开。"""
    text = (text or "").replace("\r\n", "\n").replace("\r", "\n").strip()
    if not text:
        return []
    if len(text) <= limit:
        return [text]

    atoms: List[str] = []
    for para in text.split("\n"):
        if not para.strip():
            atoms.append("")
            continue
        if len(para) <= limit:
            atoms.append(para)
            continue
        for sentence in _SENTENCE_SPLIT.split(para):
            if not sentence:
                continue
            while len(sentence) > limit:
                atoms.append(sentence[:limit])
                sentence = sentence[limit:]
            if sentence:
                atoms.append(sentence)

    chunks: List[str] = []
    buf = ""
    for atom in atoms:
        if atom == "":
            if buf:
                buf += "\n"
            continue

        joiner = "" if (not buf or buf.endswith("\n")) else "\n"
        candidate = buf + joiner + atom
        if len(candidate) <= limit:
            buf = candidate
        else:
            if buf.strip():
                chunks.append(buf.strip())
            buf = atom
    if buf.strip():
        chunks.append(buf.strip())
    return chunks


def compose(text: str, limit: int, max_chunks: int) -> List[str]:
    """分片并保证不超过 QQ 允许的回复次数。"""
    chunks = split_text(text, limit)
    if len(chunks) <= max_chunks:
        return chunks

    kept = chunks[:max_chunks]
    dropped = len(chunks) - max_chunks
    suffix = "\n\n……（内容较长，已省略后面 %d 段）" % dropped
    room = limit - len(suffix)
    if room < 50:
        kept = chunks[:max_chunks]
        suffix = "……"
        room = limit - len(suffix)
    kept[-1] = kept[-1][: max(0, room)] + suffix
    return kept


class QQ:
    """对 botpy 的 http 会话做一层薄封装，直接拿到业务错误码。"""

    def __init__(self, bot: Any, settings: QQConfig):
        self._bot = bot
        self._s = settings
        self.last_seq = 0

    # ---------- 底层 ----------
    async def _post(self, path: str, payload: Dict[str, Any]) -> Dict[str, Any]:
        http = getattr(self._bot, "http", None)
        if http is None:
            raise QQApiError(None, "botpy 的 http 客户端还没初始化")

        await http.check_session()
        host = SANDBOX_HOST if getattr(http, "is_sandbox", False) else API_HOST
        session = getattr(http, "_session", None)
        headers = getattr(http, "_headers", None)
        if session is None or headers is None:
            raise QQApiError(None, "botpy 的 HTTP 会话不可用（可能尚未登录成功）")

        url = "https://%s%s" % (host, path)
        timeout = aiohttp.ClientTimeout(total=25)
        try:
            async with session.post(url, json=payload, headers=headers, timeout=timeout) as resp:
                body = await resp.text()
                try:
                    data = json.loads(body) if body else {}
                except ValueError:
                    data = {"message": body[:300]}
                if resp.status >= 300:
                    code = data.get("code") if isinstance(data, dict) else None
                    msg = (data.get("message") if isinstance(data, dict) else None) or body[:300]
                    log.warning("QQ API %s -> HTTP %s, code=%s, %s", path, resp.status, code, body[:300])
                    raise QQApiError(code, msg, resp.status)
                return data if isinstance(data, dict) else {}
        except aiohttp.ClientError as exc:
            raise QQApiError(None, "网络错误：%s" % type(exc).__name__) from exc

    def _payload(self, text: str, msg_id: Optional[str], seq: int) -> Dict[str, Any]:
        if self._s.markdown:
            payload: Dict[str, Any] = {"msg_type": 2, "markdown": {"content": text}, "msg_seq": seq}
        else:
            payload = {"msg_type": 0, "content": text, "msg_seq": seq}
        if msg_id:
            payload["msg_id"] = msg_id
        return payload

    # ---------- 对外 ----------
    async def send_typing(self, openid: str, msg_id: Optional[str], seq: int = 1) -> None:
        """发一个"正在输入"状态，失败不影响主流程。"""
        if not msg_id:
            return
        payload: Dict[str, Any] = {
            "msg_type": 6,
            "input_notify": {"input_type": 1, "input_second": 60},
            "msg_id": msg_id,
            "msg_seq": seq,
        }
        try:
            await self._post("/v2/users/%s/messages" % quote(openid, safe=""), payload)
        except QQApiError as exc:
            log.info("发送输入状态失败（忽略）：%s", exc)

    async def send_text(
        self,
        openid: str,
        text: str,
        msg_id: Optional[str] = None,
        start_seq: int = 1,
        kind: str = "c2c",
    ) -> int:
        """发送文本，自动分片；返回实际发出的段数。"""
        chunks = compose(text, self._s.chunk_chars, self._s.max_chunks)
        self.last_seq = max(0, start_seq - 1)
        if not chunks:
            return 0

        path = "/v2/%s/%s/messages" % (
            "users" if kind == "c2c" else "groups",
            quote(openid, safe=""),
        )

        seq = start_seq
        sent = 0
        for chunk in chunks:
            delivered, slots = await self._send_chunk(path, chunk, msg_id, seq)
            if delivered:
                sent += 1
            seq += slots
            self.last_seq = seq - 1
        return sent

    async def _send_chunk(self, path: str, chunk: str, msg_id: Optional[str],
                          seq: int) -> "tuple[bool, int]":
        """返回 (是否真的送达, 消耗了几个 msg_seq)。"""
        try:
            await self._post(path, self._payload(chunk, msg_id, seq))
            return True, 1
        except QQApiError as exc:
            if exc.code == CODE_DEDUP:
                # 平台去重 = 这个 msg_id+msg_seq 已经用掉了，这条没发出去
                log.warning("这一条没发出去（msg_id+msg_seq 已被占用）：%s", chunk[:24])
                return False, 1
            if exc.code in CODE_TOO_LONG and len(chunk) > 200:
                half = len(chunk) // 2
                log.info("消息过长，拆成两段重发")
                await self._post(path, self._payload(chunk[:half], msg_id, seq))
                await self._post(path, self._payload(chunk[half:], msg_id, seq + 1))
                return True, 2
            raise