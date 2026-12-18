# -*- coding: utf-8 -*-
"""统一的 session 头部。"""
from __future__ import annotations


def with_session(name: str, content: str) -> str:
    if not name:
        return content or ""
    return "【当前session】：%s\n%s" % (name, content or "")