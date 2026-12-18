# -*- coding: utf-8 -*-
"""时间与时段判断。角色只知道真实时间，不做虚拟时钟。"""
from __future__ import annotations

from datetime import datetime, timedelta
from typing import Optional

WEEKDAYS = ["周一", "周二", "周三", "周四", "周五", "周六", "周日"]

SLOTS = [
    (0, 5, "深夜"),
    (5, 8, "清晨"),
    (8, 11, "上午"),
    (11, 13, "中午"),
    (13, 17, "下午"),
    (17, 19, "傍晚"),
    (19, 23, "晚上"),
    (23, 24, "深夜"),
]


def now() -> datetime:
    return datetime.now().astimezone()


def is_sleeping(dt: datetime, start: int = 23, end: int = 8,
                enabled: bool = True, mode: str = "auto") -> bool:
    if mode == "on":
        return True
    if mode == "off":
        return False
    if not enabled:
        return False
    hour = dt.hour
    if start <= end:
        return start <= hour < end
    return hour >= start or hour < end


def slot_name(dt: datetime) -> str:
    for begin, finish, name in SLOTS:
        if begin <= dt.hour < finish:
            return name
    return "夜里"


def format_time(value) -> str:
    """给模型显示完整日期与记录的时区，旧记录缺少时间时明确标注。"""
    if isinstance(value, datetime):
        dt = value
    elif isinstance(value, str) and value.strip():
        raw = value.strip()
        try:
            # Python 3.9 的 fromisoformat 尚不接受末尾 Z。
            dt = datetime.fromisoformat(raw[:-1] + "+00:00" if raw.endswith("Z") else raw)
        except ValueError:
            return "（时间未知）"
        if len(raw) == 10:
            return dt.strftime("%Y-%m-%d") + "（时刻未知）"
    else:
        return "（时间未知）"
    offset = dt.strftime("%z")
    zone = "UTC" + offset[:3] + ":" + offset[3:] if offset else "时区未记录"
    return dt.strftime("%Y-%m-%d %H:%M") + "（" + zone + "）"


def local_time(value) -> str:
    """记忆展示统一换成本机当地时间；存储与时间比较仍使用原始带时区时间。"""
    if isinstance(value, datetime):
        dt = value
    elif isinstance(value, str) and value.strip():
        raw = value.strip()
        try:
            dt = datetime.fromisoformat(raw[:-1] + "+00:00" if raw.endswith("Z") else raw)
        except ValueError:
            return "时间未知"
        if len(raw) == 10:
            return dt.strftime("%Y-%m-%d") + "（时刻未知）"
    else:
        return "时间未知"
    return dt.astimezone().strftime("%Y-%m-%d %H:%M:%S")


def human(dt: datetime) -> str:
    # 当前时间使用运行环境的本地时区，历史时间保留原记录的偏移。
    if dt.tzinfo is None:
        dt = dt.astimezone()
    return "%s %s（%s）" % (format_time(dt), WEEKDAYS[dt.weekday()], slot_name(dt))


def next_slot(dt: datetime, minutes: int) -> datetime:
    return dt.replace(second=0, microsecond=0) + timedelta(minutes=minutes)

def phase(dt: datetime, start: int = 23, end: int = 8,
          enabled: bool = True, mode: str = "auto") -> str:
    """手动开启立即睡眠，自动才按时段判断。"""
    if mode == "off" or (mode != "on" and not enabled):
        return "awake"
    if is_sleeping(dt, start, end, enabled, mode):
        return "sleep"
    if is_sleeping(dt + timedelta(hours=1), start, end):
        return "presleep"
    return "awake"


def sleep_mode(cfg, state):
    """兼容旧的空字符串 auto；明确的运行时 auto 可覆盖配置中的禁用。"""
    override = (state.data.get("settings") or {}).get("sleep")
    if override in ("on", "off", "auto"):
        return override
    return "auto" if getattr(cfg, "sleep_enabled", True) else "off"
