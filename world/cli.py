# -*- coding: utf-8 -*-
"""离线调试：不接 QQ，直接跑她的世界。

    python -m world.cli init
    python -m world.cli status
    python -m world.cli tick --hour 14
    python -m world.cli say "你在干嘛" --user 阿团
    python -m world.cli serve --interval 90 --tick-now --script "2:喂"
"""
from __future__ import annotations

import argparse
import asyncio
import json
from datetime import datetime

from .clock import human
from .config import load_config
from .engine import World
from .persona import seed
from .scheduler import IncomingMessage, Scheduler
from .trace import Trace


def _now(hour: int = -1) -> datetime:
    now = datetime.now().astimezone()
    if hour >= 0:
        now = now.replace(hour=hour, minute=0, second=0, microsecond=0)
    return now


def _trace(args) -> Trace:
    return Trace(level=getattr(args, "trace", "all"),
                 max_reasoning=getattr(args, "reasoning_chars", 0))


def _show(tag: str, result: dict) -> None:
    usage = result.get("usage") or {}
    print("[%s] tokens=%s 工具=%d 说话=%s" % (
        tag, usage.get("total_tokens"), result.get("tools", 0),
        result.get("spoke", 0) or "无"))


async def _serve(args) -> int:
    cfg = load_config()
    world = World(cfg, trace=_trace(args))

    sched = Scheduler(world, interval_seconds=args.interval or None,
                      on_new_batch=world.group_followup.on_new_batch)
    print("世界启动：每 %d 秒一拍，夜间 %02d:00-%02d:00 睡觉" % (
        sched.interval, cfg.sleep_start, cfg.sleep_end))
    await sched.start()
    world.deferred_replies.start(sched.schedule)
    if args.tick_now:
        await sched.queue.put(("tick", None))

    feeds = []
    if args.script:
        async def feed():
            for item in args.script:
                seconds, _, text = item.partition(":")
                try:
                    await asyncio.sleep(float(seconds))
                except ValueError:
                    continue
                print("%s 阿团 > %s" % (datetime.now().strftime("%H:%M:%S"), text))
                await sched.submit(IncomingMessage("test_user", text, "阿团"))
        feeds.append(asyncio.create_task(feed()))

    if args.for_seconds:
        await asyncio.sleep(args.for_seconds)
    else:
        try:
            while True:
                line = await asyncio.to_thread(input)
                if line.strip() in ("/exit", "/quit"):
                    break
                if line.strip():
                    await sched.submit(IncomingMessage("test_user", line.strip(), "阿团"))
        except (EOFError, KeyboardInterrupt):
            pass

    try:
        await world.deferred_replies.close()
    finally:
        await sched.stop()
    for task in feeds:
        task.cancel()
    await world.close()
    print("统计：%s" % sched.stats)
    return 0


async def _run(args) -> int:
    cfg = load_config()
    if args.command == "init":
        print(seed(cfg))
        return 0

    world = World(cfg, trace=_trace(args))
    try:
        if args.command == "consolidate":
            cons = world.consolidator
            if args.date:
                day = datetime.strptime(args.date, "%Y-%m-%d").replace(hour=12).astimezone()
                results = [await cons.run(day, dry=args.dry, force=args.force)]
            else:
                results = await cons.catch_up(include_today=args.today, dry=args.dry, force=args.force)
            if not results:
                print("没有需要整理的日期")
            for item in results:
                if item.get("error"):
                    print("× %s：%s" % (item["day"], item["error"]))
                elif item.get("skipped"):
                    print("· %s：%s（%s 条）" % (item["day"], item.get("note") or "跳过", item.get("entries")))
                elif item.get("dry"):
                    print("· %s：待整理 %s 条（dry-run，未写）" % (item["day"], item.get("entries")))
                else:
                    print("✓ %s：%s 条流水 → 新增 %s 条长期记忆" % (
                        item["day"], item.get("entries"), item.get("added")))
            return 0

        if args.command == "prompt":
            day = _now().strftime("%Y-%m-%d")
            path = cfg.brain_dir / "prompts" / (day + ".jsonl")
            if not path.exists():
                print("今天还没有记录")
                return 1
            rows = [json.loads(l) for l in path.read_text(encoding="utf-8").splitlines() if l.strip()]
            for entry in rows[-args.n:]:
                print("=" * 70)
                print("%s  scene=%s  conversation=%s" % (
                    entry.get("ts", "")[11:19], entry.get("scene"), (entry.get("conversation") or "")[:16]))
                for msg in entry.get("messages", []):
                    print("\n----- %s -----" % msg.get("role"))
                    print(msg.get("content", ""))
            print("=" * 70)
            print("共 %d 次；完整文件：%s" % (len(rows), path))
            return 0

        if args.command == "status":
            state = world.state
            now = datetime.now().astimezone()
            print("房间：", cfg.room_dir)
            print("大脑：", cfg.brain_dir)
            print("时间：", human(now),
                  "（%s）" % ("睡觉中" if world.sleep_phase(now) == "sleep" else "醒着"))
            print("状态：", state.mood_line())
            print("手上：", state.data.get("activity", {}).get("busy_note") or "发呆")
            print("任务：", [t.get("title") for t in world.memory.open_tasks()] or "无")
            print("重要记忆：", (world.memory.injected() or "（空）").replace("\n", " / ")[:200])
            print("中期记忆（热区）：%d 条" % len(world.memory.mid_hot()))
            memory_stats = world.memory.long_store.stats()
            print("长期记忆：活跃 %d 条 / 已归档 %d 条" % (memory_stats["active"], memory_stats["archived"]))
            print("房间文件：")
            print(world.room.index_text())
            return 0

        if args.command == "room":
            print(world.room.index_text())
            return 0

        if args.command == "tick":
            result = await world.tick(_now(args.hour), force=args.force)
            if result.get("note") == "sleeping":
                print("（这个点她在睡觉）")
            else:
                _show("tick %02d:00" % _now(args.hour).hour, result)
            return 0

        if args.command == "night":
            result = await world.night(_now(args.hour))
            print("整理完成：%s" % result)
            return 0

        if args.command == "day":
            for offset in range(args.count):
                hour = (args.start_hour + offset) % 24
                result = await world.tick(_now(hour))
                if result.get("note") == "sleeping":
                    print("[%02d:00] 睡觉" % hour)
                else:
                    _show("%02d:00" % hour, result)
            return 0

        if args.command == "say":
            result = await world.on_message(
                args.id or ("test_" + (args.user or "user")),
                args.text, nickname=args.user or "阿团",
                scene=args.scene, now=_now(args.hour))
            _show("say", result)
            return 0

        if args.command == "chat":
            print("和她聊天（/exit 退出，/status 看状态）")
            while True:
                try:
                    line = input("\n你 > ").strip()
                except (EOFError, KeyboardInterrupt):
                    break
                if not line:
                    continue
                if line in ("/exit", "/quit"):
                    break
                if line == "/status":
                    print(world.state.mood_line())
                    continue
                result = await world.on_message("test_user", line, nickname="阿团")
                _show("say", result)
            return 0

        print("未知命令")
        return 2
    finally:
        await world.close()


def _add_trace(parser) -> None:
    parser.add_argument("--trace", default="all", choices=["all", "full", "tools", "off"])
    parser.add_argument("--reasoning-chars", type=int, default=0)


def main() -> int:
    parser = argparse.ArgumentParser(prog="world")
    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("init", help="初始化人格/房间/世界/重要记忆")
    p_status = sub.add_parser("status", help="看当前状态")
    _add_trace(p_status)
    sub.add_parser("room", help="列出房间文件")

    p_tick = sub.add_parser("tick", help="跑一次心跳")
    p_tick.add_argument("--hour", type=int, default=-1)
    p_tick.add_argument("--force", action="store_true")
    _add_trace(p_tick)

    p_day = sub.add_parser("day", help="连续跑几次心跳")
    p_day.add_argument("count", type=int, nargs="?", default=6)
    p_day.add_argument("--start-hour", type=int, default=9)
    _add_trace(p_day)

    p_night = sub.add_parser("night", help="睡前整理")
    p_night.add_argument("--hour", type=int, default=23)
    _add_trace(p_night)

    p_say = sub.add_parser("say", help="发一条消息给她")
    p_say.add_argument("text")
    p_say.add_argument("--user", default="阿团")
    p_say.add_argument("--id", default="")
    p_say.add_argument("--scene", default="c2c", choices=["c2c", "group"])
    p_say.add_argument("--hour", type=int, default=-1)
    _add_trace(p_say)

    p_serve = sub.add_parser("serve", help="按真实时钟跑起来")
    p_serve.add_argument("--interval", type=int, default=0)
    p_serve.add_argument("--for", dest="for_seconds", type=float, default=0)
    p_serve.add_argument("--script", action="append", default=[])
    p_serve.add_argument("--tick-now", action="store_true")
    _add_trace(p_serve)

    p_cons = sub.add_parser("consolidate", help="整理记忆（长期档案）")
    p_cons.add_argument("--today", action="store_true", help="连当天一起整理")
    p_cons.add_argument("--date", default="", help="只整理指定日期 YYYY-MM-DD")
    p_cons.add_argument("--dry", action="store_true", help="只看，不写")
    p_cons.add_argument("--force", action="store_true", help="已整理过的也重跑")
    _add_trace(p_cons)

    p_prompt = sub.add_parser("prompt", help="看最近几次模型收到的 prompt")
    p_prompt.add_argument("-n", type=int, default=1, help="看最近几次，默认 1")

    sub.add_parser("chat", help="交互式聊天")

    args = parser.parse_args()
    if args.command == "serve":
        return asyncio.run(_serve(args))
    return asyncio.run(_run(args))


if __name__ == "__main__":
    raise SystemExit(main())
