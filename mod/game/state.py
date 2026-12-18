# -*- coding: utf-8 -*-
"""game 每个 Session 的领域状态。"""
from __future__ import annotations

from typing import Any


DEFAULTS = {
    "frame": None,
    "status": "idle",
    "awaiting": True,
    "input_log": [],
    "hang_token": None,
    "hang_frame": None,
    "awaiting_hang": False,
    "wait_registered": False,
    "job_id": "",
    "round_id": "",
    "round_ended": False,
    "recovery_attempts": 0,
    "recovery_at": 0.0,
}


class GameState(dict):
    """game job 状态；属于 Session，不属于模块级连接状态。"""

    def __init__(self, **kwargs: Any):
        super().__init__(DEFAULTS)
        self.update(kwargs)

    @property
    def frame(self):
        return self.get("frame")

    @property
    def status(self) -> str:
        return str(self.get("status") or "")

    @property
    def job_id(self) -> str:
        return str(self.get("job_id") or "")

    def reset(self) -> None:
        self.clear()
        self.update(DEFAULTS)