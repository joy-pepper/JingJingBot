"""Mod 可声明的 Web 页面、资源和 WebSocket 路由。"""
from dataclasses import dataclass
from typing import Awaitable, Callable

from aiohttp import web


@dataclass(frozen=True)
class WebRoute:
    path: str
    handler: Callable[[web.Request], Awaitable[web.StreamResponse]]
    method: str = "GET"
    requires_token: bool = True
