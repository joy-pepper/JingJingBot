# -*- coding: utf-8 -*-
"""出站通道：把"她说的话"送到某个地方。

真实 QQ、控制台、录制文件都实现同一个接口，方便我自己验证。
"""
from __future__ import annotations

import json
from datetime import datetime
from pathlib import Path
from typing import List, Optional


class Transport:
    async def start(self) -> None:
        return None

    async def send(self, target: str, text: str) -> None:  # pragma: no cover - 接口
        raise NotImplementedError

    async def close(self) -> None:
        return None


class AddressError(ConnectionError):
    """无法使用给定的出站地址。"""


class TransportRouter:
    """只发送到显式指定且已注册的渠道。"""

    def __init__(self):
        self._senders = {}

    def register(self, channel, send):
        if not channel or ":" in channel or channel == "group" or channel in self._senders:
            raise ValueError(f"无效或重复的渠道：{channel}")
        self._senders[channel] = send

    def validate_target(self, target: str) -> None:
        channel, sep, address = target.partition(":")
        if not sep or not channel:
            raise AddressError("缺少渠道，地址应为「渠道:目标」")
        if channel not in self._senders:
            raise AddressError(f"无效渠道「{channel}」")
        if not address:
            raise AddressError(f"渠道「{channel}」缺少发送目标")

    async def send(self, target: str, text: str) -> None:
        self.validate_target(target)
        channel, _, address = target.partition(":")
        await self._senders[channel](address, text)


class ConsoleTransport(Transport):
    """离线：直接打到终端。"""

    def __init__(self, prefix: str = "小满"):
        self.prefix = prefix
        self.sent: List[tuple] = []

    async def send(self, target: str, text: str) -> None:
        stamp = datetime.now().strftime("%H:%M:%S")
        who = "私聊" if target and not target.startswith("group:") else ("群" if target else "自言自语")
        print("%s[%s→%s] %s：%s" % (stamp, "主动" if not target else "回复", who, self.prefix, text))
        self.sent.append((target, text))


class RecordingTransport(Transport):
    """离线：写进 jsonl，给断言和回放用。"""

    def __init__(self, path: Optional[Path] = None):
        self.path = Path(path) if path else None
        self.sent: List[dict] = []
        if self.path:
            self.path.parent.mkdir(parents=True, exist_ok=True)

    async def send(self, target: str, text: str) -> None:
        item = {"ts": datetime.now().astimezone().isoformat(), "target": target, "text": text}
        self.sent.append(item)
        if self.path:
            with self.path.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps(item, ensure_ascii=False) + "\n")

    def texts(self) -> List[str]:
        return [item["text"] for item in self.sent]

    def last(self) -> Optional[dict]:
        return self.sent[-1] if self.sent else None