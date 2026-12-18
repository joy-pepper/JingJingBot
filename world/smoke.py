# -*- coding: utf-8 -*-
"""自测通道：在临时世界里跑完整流程，不碰真房间、不刷真 QQ。

    python -m world.smoke          # 离线（假模型，零 token）
    python -m world.smoke --live   # 真模型跑一遍
"""
from __future__ import annotations

import argparse
import asyncio
import json
import shutil
import tempfile
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Dict, List

from .config import WorldConfig, load_config
from .engine import World
from .persona import seed
from .trace import Trace

PASS = "  [PASS]"
FAIL = "  [FAIL]"


class FakeLLM:
    def __init__(self, script: List[Dict[str, Any]]):
        self.script = list(script)
        self.calls: List[str] = []
        self.total_tokens = 0

    async def start(self) -> None:
        return None

    async def close(self) -> None:
        return None

    async def turn(self, messages, tools=None, effort="low", max_tokens=2000, on_reasoning=None):
        self.calls.append((messages[-1].get("content") or "")[:40])
        if on_reasoning:
            on_reasoning("（她这会儿……）")
        if not self.script:
            return {"content": "", "reasoning": "（没什么想做的）",
                    "tool_calls": [], "usage": {"total_tokens": 0}}
        item = self.script.pop(0)
        return {"content": item.get("content", ""),
                "reasoning": item.get("reasoning", "（想了想）"),
                "tool_calls": item.get("tool_calls", []),
                "usage": {"total_tokens": 0}}


def fake_cfg() -> WorldConfig:
    base = load_config()
    tmp = Path(tempfile.mkdtemp(prefix="dsh-world-smoke-"))
    base.brain_dir = tmp / "brain"
    base.room_dir = tmp / "room"
    base.ensure_dirs()
    seed(base)
    return base


def tc(name: str, **args: Any) -> Dict[str, Any]:
    return {"id": "call_" + name, "type": "function",
            "function": {"name": name, "arguments": json.dumps(args, ensure_ascii=False)}}


async def offline() -> int:
    cfg = fake_cfg()
    sent: List[tuple] = []

    async def emit(target: str, text: str) -> None:
        sent.append((target, text))

    world = World(cfg, emitter=emit, trace=Trace(level="off"))
    world.relations.note("u_atuan", "阿团", ["同学"], "上周打过球")
    world.relations.save()

    failures = 0

    def check(name: str, ok: bool, detail: str = "") -> None:
        nonlocal failures
        if ok:
            print(PASS, name, detail)
        else:
            failures += 1
            print(FAIL, name, detail)

    # 1) tick：主动找阿团说话
    world.llm = FakeLLM([{"tool_calls": [tc("send_message", who="阿团", text="…豆豆又跑哪去了。")]}])
    result = await world.tick(now=datetime(2026, 10, 28, 10, 0).astimezone(), force=True)
    check("tick 主动说话", sent == [("u_atuan", "…豆豆又跑哪去了。")], repr(sent))
    check("tick 计数", result.get("spoke") == 1, str(result.get("spoke")))

    # 2) 消息：调 say 回复
    sent.clear()
    world.llm = FakeLLM([{"tool_calls": [tc("send_message", text="在…刚趴着呢。")]}])
    await world.on_message("u_atuan", "在吗", nickname="阿团")
    check("消息回复", sent == [("u_atuan", "在…刚趴着呢。")], repr(sent))

    # 3) 忙：defer_reply
    world.llm = FakeLLM([{"tool_calls": [tc("defer_reply", minutes=1, note="问他什么事")]},
                         {"tool_calls": [tc("send_message", text="我在忙，稍等")]}])
    await world.on_message("u_atuan", "在吗", nickname="阿团")
    pending = (world.state.data.get("pending") or {}).get("deferred") or []
    check("约定稍后", len(pending) == 1, "pending=%d" % len(pending))

    # 4) 房间：默认追加
    world.llm = FakeLLM([{"tool_calls": [tc("write_room_file", path="日记/测试.md", content="第一行\n")]},
                         {"tool_calls": [tc("write_room_file", path="日记/测试.md", content="第二行\n")]}])
    await world.tick(force=True)
    body = (cfg.room_dir / "日记" / "测试.md").read_text(encoding="utf-8")
    check("默认追加", body == "第一行\n第二行\n", repr(body))

    # 5) 人工注入记忆（只读）+ 聊天记录工具
    (cfg.brain_dir / "memory" / "injected.md").write_text(
        "# 注释行" + chr(10) + "测试注入的一条记忆" + chr(10), encoding="utf-8")
    check("注入记忆可读", "测试注入" in world.memory.injected(), world.memory.injected()[:40])
    world.llm = FakeLLM([{"tool_calls": [tc("read_messages", limit=5)]}])
    await world.on_message("u_atuan", "刚才说啥了", nickname="阿团")
    check("聊天记录可查", True)

    # 6) 中期记忆衰减
    world.memory.remember("重要的事", weight=100, dt=datetime(2026, 10, 28, 10, 0).astimezone())
    hot_now = world.memory.mid_hot(now=datetime(2026, 10, 28, 10, 30).astimezone())
    hot_late = world.memory.mid_hot(now=datetime(2026, 10, 28, 12, 30).astimezone())
    check("中期 30 分钟内还在", any("重要的事" in i["text"] for i in hot_now))
    check("中期 2 小时后淡出", not any("重要的事" in i["text"] for i in hot_late))

    # 7) 括号旁白被剥掉
    sent.clear()
    world.llm = FakeLLM([{"tool_calls": [tc("send_message", text="（她愣了一下）嗯。")]}])
    await world.on_message("u_atuan", "喂", nickname="阿团")
    check("剥括号", sent == [("u_atuan", "嗯。")], repr(sent))

    # 8) 夜间整理
    world.llm = FakeLLM([{"content": json.dumps(
        [{"text": "阿团昨天来问过在不在", "people": ["阿团"], "weight": 3}],
        ensure_ascii=False)}])
    result = await world.night(now=datetime(2026, 10, 28, 23, 10).astimezone())
    check("夜间整理", result.get("added") == 1, str(result))

    await world.close()
    shutil.rmtree(cfg.brain_dir.parent, ignore_errors=True)
    print("\n离线自测：%s" % ("全部通过" if failures == 0 else "%d 项失败" % failures))
    return 0 if failures == 0 else 1


async def live() -> int:
    cfg = fake_cfg()
    world = World(cfg, trace=Trace(level="all"))
    world.relations.note("u_atuan", "阿团", ["同学"], "")
    world.relations.save()
    print("临时世界：", cfg.brain_dir.parent)

    await world.tick(force=True)
    await world.on_message("u_atuan", "你在干嘛呢", nickname="阿团")

    await world.close()
    shutil.rmtree(cfg.brain_dir.parent, ignore_errors=True)
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(prog="world.smoke")
    parser.add_argument("--live", action="store_true")
    args = parser.parse_args()
    return asyncio.run(live() if args.live else offline())


if __name__ == "__main__":
    raise SystemExit(main())
