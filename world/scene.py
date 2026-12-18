# -*- coding: utf-8 -*-
"""场景事件：引擎发，渲染页收。"""
from __future__ import annotations

import asyncio
import json
import time
from collections import deque
from typing import Any, Dict, List


class SceneBus:
    def __init__(self) -> None:
        self.seq = 0
        self.history = deque(maxlen=80)
        self.queues: List[asyncio.Queue] = []

    def emit(self, kind: str, **data: Any) -> Dict[str, Any]:
        self.seq += 1
        event = {"seq": self.seq, "type": kind, "at": round(time.time(), 3)}
        event.update(data)
        self.history.append(event)
        for queue in list(self.queues):
            try:
                queue.put_nowait(event)
            except asyncio.QueueFull:
                pass
        return event

    def subscribe(self) -> asyncio.Queue:
        queue: asyncio.Queue = asyncio.Queue(maxsize=200)
        self.queues.append(queue)
        return queue

    def unsubscribe(self, queue: asyncio.Queue) -> None:
        if queue in self.queues:
            self.queues.remove(queue)

    def recent(self, limit: int = 40) -> List[Dict[str, Any]]:
        return list(self.history)[-limit:]

    def snapshot(self) -> str:
        return json.dumps({"seq": self.seq, "events": self.recent()}, ensure_ascii=False)