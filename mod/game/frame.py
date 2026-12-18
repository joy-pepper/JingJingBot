# -*- coding: utf-8 -*-
"""画面与独立日志的统一展示；一次展示生成后不随缓存变化。"""
from __future__ import annotations

from mod.game.logs import MAX_LOG_COUNT, display_time, timestamp

DEFAULT_RECENT_LOG_COUNT = 20
MAX_LOG_SECTION = 2000


def render_logs(records: list, count=DEFAULT_RECENT_LOG_COUNT) -> str:
    try:
        count = int(count) if not isinstance(count, bool) else DEFAULT_RECENT_LOG_COUNT
    except (TypeError, ValueError, OverflowError):
        count = DEFAULT_RECENT_LOG_COUNT
    count = max(0, min(count, MAX_LOG_COUNT))
    if not count or not records:
        return ""
    omitted = len(records) > count
    lines = []
    length = 0
    # 优先保留最新事件，输出仍按发生顺序；日志不能挤掉画面和 controls。
    for row in reversed(records[-count:]):
        label = "（接收时间）" if row.received_time else ""
        line = "- [%s] %s%s %s" % (row.seq, display_time(row.time), label, row.text)
        if length + len(line) + 1 > MAX_LOG_SECTION - 80:
            omitted = True
            break
        lines.append(line)
        length += len(line) + 1
    if not lines:
        return ""
    heading = "【最近游戏日志】" + ("（较早日志已省略）" if omitted else "")
    return "\n".join([heading] + list(reversed(lines)))


def render_frame(frame: dict, recent_log_count=DEFAULT_RECENT_LOG_COUNT,
                 text_limit: int = 1600, logs=None) -> str:
    source = timestamp(frame.get("timestamp"))
    received = timestamp(frame.get("_received_at"))
    lines = ["【画面时间】" + display_time(source or received)
             + ("（接收时间）" if source is None and received is not None else "")]
    text = str(frame.get("text") or "").strip()
    if text:
        lines.append("画面：\n" + text[:text_limit])
    controls = frame.get("controls") or []
    if controls:
        lines.append("操作方式：" + "；".join(str(c) for c in controls[:20]))
    recent = render_logs(logs or [], recent_log_count)
    if recent:
        lines.append(recent)
    return "\n".join(lines)
