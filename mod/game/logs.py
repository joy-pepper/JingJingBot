# -*- coding: utf-8 -*-
"""连接级游戏短日志；只缓存事件，不参与 Session 的调度和等待。"""
from __future__ import annotations

from collections import deque
from dataclasses import dataclass
from datetime import datetime, timezone
import re
from typing import Optional

MAX_LOG_COUNT = 100
MAX_LOG_TEXT = 200


def timestamp(value) -> Optional[datetime]:
    if not isinstance(value, str) or len(value) > 64:
        return None
    try:
        # .NET 默认输出七位小数，Python 3.9 只接受三位或六位；统一到微秒精度。
        value = re.sub(r"(\d{2}:\d{2}:\d{2})\.(\d+)",
                       lambda m: m[1] + "." + m[2][:6].ljust(6, "0"), value, count=1)
        dt = datetime.fromisoformat(value[:-1] + "+00:00" if value.endswith("Z") else value)
        # 无时区的时间无法跨机器比较，按未提供游戏时间处理。
        return dt if dt.tzinfo is not None and dt.utcoffset() is not None else None
    except (ValueError, OverflowError):
        return None


def received_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


def display_time(dt: Optional[datetime]) -> str:
    return dt.isoformat(sep=" ", timespec="milliseconds") if dt is not None else "未知"


@dataclass(frozen=True)
class GameLog:
    seq: int
    text: str
    time: datetime
    received_time: bool


class GameLogBuffer:
    def __init__(self):
        self.run_id = ""
        self.records = []
        self._seq = 0
        self._retired_runs = deque(maxlen=32)

    def observe_run(self, value) -> bool:
        if not isinstance(value, str) or not value:
            return True
        if value == self.run_id:
            return True
        # 新局可先发送日志再发送画面；旧局迟到的消息不能把缓存切回去。
        if value in self._retired_runs:
            return False
        if self.run_id:
            self._retired_runs.append(self.run_id)
        self.run_id = value
        self.records.clear()
        self._seq = 0
        return True

    def add(self, message: dict) -> None:
        text = message.get("text")
        if not isinstance(text, str) or not text.strip():
            return
        if not self.observe_run(message.get("run_id")):
            return
        text = " ".join(text.split())
        if len(text) > MAX_LOG_TEXT:
            text = text[:MAX_LOG_TEXT - 1] + "…"
        source = timestamp(message.get("timestamp"))
        received = timestamp(message.get("_received_at")) or timestamp(received_now())
        self._seq += 1
        self.records.append(GameLog(self._seq, text, source or received, source is None))
        # 游戏时间优先，同一时刻按本连接接收编号排序；仅保留时间上最新的有限窗口。
        self.records.sort(key=lambda row: (row.time, row.seq))
        del self.records[:-MAX_LOG_COUNT]

    def prepare_frame(self, frame: dict) -> Optional[dict]:
        if not self.observe_run(frame.get("run_id")):
            return None
        frame = dict(frame)
        frame.setdefault("_received_at", received_now())
        frame.setdefault("_log_run_id", frame.get("run_id") or self.run_id)
        return frame

    def for_frame(self, frame: dict) -> list:
        run_id = frame.get("_log_run_id", frame.get("run_id") or "")
        # 排队中的旧局画面不能配上新局的日志。
        return list(self.records) if run_id == self.run_id else []
