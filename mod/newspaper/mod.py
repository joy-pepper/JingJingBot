# -*- coding: utf-8 -*-
"""按本机配置生成上一日的报纸。"""
from __future__ import annotations

import asyncio
from datetime import datetime, time, timedelta
import logging

from config import ConfigError
from mod.newspaper.config import load_config
from mod.newspaper.service import refresh
from world.jobs import P3

NAME = "newspaper"
JOB_DAILY = "newspaper.daily"
DESCRIPTION = "每天凌晨投递上一日的报纸"
log = logging.getLogger("world.mod.newspaper")
_timer_task = None


def _now():
    return datetime.now().astimezone()


def _delivery_day(now):
    return (now.date() - timedelta(days=1)).isoformat() if now.hour < 12 else None


async def _run_daily(world, session):
    now = _now()
    day = _delivery_day(now)
    # 低优先级任务可能排到午后或次日，执行时重新确认日期和补跑窗口。
    if day is None or day != session.job.payload:
        return None
    if world.state.data["clock"].get("last_paper") == day:
        return "already"

    try:
        result = await refresh(world, when=now)
    except ConfigError as exc:
        log.warning("报纸配置无效，跳过本次投递：%s", exc)
        return None
    if result is None:
        return None
    text = str(result.get("text") or "")[:24]
    world.trace.event("报纸更新：%s" % text)
    return text


async def _daily_loop(world):
    while True:
        now = _now()
        day = _delivery_day(now)
        if day is not None and world.state.data["clock"].get("last_paper") != day:
            world.scheduler.schedule(JOB_DAILY, day, priority=P3, coalesce=f"{JOB_DAILY}:{day}")

        # 按次日的本地午夜计算时间，定时触发独立于 World tick。
        midnight = datetime.combine(now.date() + timedelta(days=1), time.min)
        await asyncio.sleep(max(0.0, midnight.timestamp() - now.timestamp()))


def on_scheduler_start(world):
    global _timer_task
    if _timer_task is not None and not _timer_task.done():
        return
    try:
        settings = load_config()
    except ConfigError as exc:
        log.warning("报纸配置无效，本次不注册定时任务：%s", exc)
        return
    if settings.enabled:
        _timer_task = asyncio.create_task(_daily_loop(world), name="newspaper-timer")


async def on_scheduler_stop(_world):
    global _timer_task
    task, _timer_task = _timer_task, None
    if task is not None:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


SESSION_HANDLERS = {JOB_DAILY: _run_daily}
