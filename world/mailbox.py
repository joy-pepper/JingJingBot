# -*- coding: utf-8 -*-
"""邮箱投递摘要：只在 prompt 里出现一次。"""
from __future__ import annotations

from typing import List

LEDGER = "物品记录（自动）.md"


def entries(room) -> List[str]:
    path = room.root / "邮箱" / LEDGER
    if not path.exists():
        return []
    try:
        lines = [l.strip() for l in path.read_text(encoding="utf-8").splitlines()]
    except OSError:
        return []
    return [l for l in lines if l.startswith("- ")]


def take_pending(room, state, limit: int = 3) -> List[str]:
    """取出还没给她看过的投递记录，取完就标记，下次不再出现。"""
    lines = entries(room)
    counters = state.data.setdefault("counters", {})
    shown = int(counters.get("mail_shown", 0))
    if shown >= len(lines):
        return []
    chunk = lines[shown:shown + limit]
    counters["mail_shown"] = shown + len(chunk)
    state.save()
    return [l[:120] for l in chunk]