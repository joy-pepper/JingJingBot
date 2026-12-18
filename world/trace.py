# -*- coding: utf-8 -*-
"""控制台轨迹：像 vibecoding 一样看见模型在想什么、调了什么。"""
from __future__ import annotations

import sys
from datetime import datetime
from typing import Optional


class Trace:
    """
    level:
      all   推理/未发送正文逐字 + 工具 + 说话（工具摘要）
      full  同 all，但工具参数/结果完整输出，不截断
      tools 只看工具和说话
      off   全关
    max_reasoning: 每轮最多打印多少字（0=不限）
    """

    def __init__(self, level: str = "all", max_reasoning: int = 0, out=None, sink=None, record=None):
        self.level = level
        self.max_reasoning = max_reasoning
        self.out = out or sys.stdout
        self.record = record
        self.sink = sink          # callable(kind: str, payload: dict)
        self._printed = 0
        self._in_reasoning = False
        self._reasoning_buf = []
        self._in_content = False
        self._content_buf = []

    # ---------- 基础 ----------
    def _stamp(self) -> str:
        return datetime.now().strftime("%H:%M:%S")

    def _emit(self, kind: str, payload) -> None:
        if not self.sink:
            return
        try:
            self.sink(kind, payload)
        except Exception:
            pass

    def _write(self, text: str) -> None:
        # 终端或文件任一不可写时，另一个输出仍然可用。
        for stream in (self.out, self.record):
            if stream is None:
                continue
            try:
                stream.write(text)
                stream.flush()
            except Exception:
                pass

    # ---------- 事件 ----------
    def event(self, text: str) -> None:
        if self.level == "off":
            return
        self.end_output()
        self._write("\n[%s] 事件  %s\n" % (self._stamp(), text))
        self._emit("event", {"text": text, "ts": self._stamp()})

    def reasoning(self, chunk: str) -> None:
        if self.level not in ("all", "full") or not chunk:
            return
        self.end_content()
        if not self._in_reasoning:
            self._write("[%s] 思考  " % self._stamp())
            self._in_reasoning = True
            self._printed = 0
            self._reasoning_buf = []
        if self.max_reasoning and self._printed >= self.max_reasoning:
            return
        piece = chunk
        if self.max_reasoning:
            room = self.max_reasoning - self._printed
            piece = chunk[:room]
        self._printed += len(piece)
        self._reasoning_buf.append(piece)
        self._write(piece.replace("\n", "\n        "))

    def end_reasoning(self) -> None:
        if self._in_reasoning:
            self._write("\n")
            self._in_reasoning = False
            if self._reasoning_buf:
                self._emit("reasoning", {"text": "".join(self._reasoning_buf), "ts": self._stamp()})
                self._reasoning_buf = []

    def content(self, chunk: str) -> None:
        """正文只作诊断展示，不能冒充发送/播放成功，也不进入角色发言流水。"""
        if self.level not in ("all", "full") or not chunk:
            return
        self.end_reasoning()
        if not self._in_content:
            self._write("[%s] 正文（未发送）  " % self._stamp())
            self._in_content = True
            self._content_buf = []
        self._content_buf.append(chunk)
        self._write(chunk.replace("\n", "\n        "))

    def end_content(self) -> None:
        if self._in_content:
            self._write("\n")
            self._in_content = False
            self._emit("content", {"text": "".join(self._content_buf), "ts": self._stamp()})
            self._content_buf = []

    def end_output(self) -> None:
        self.end_reasoning()
        self.end_content()

    def tool(self, name: str, args: str, result: str) -> None:
        if self.level == "off":
            return
        self.end_output()
        if self.level == "full":
            self._write("[%s] 工具  %s\n" % (self._stamp(), name))
            self._write("  参数：\n")
            for line in str(args or "").splitlines() or [""]:
                self._write("    " + line + "\n")
            self._write("  结果：\n")
            for line in str(result or "").splitlines() or [""]:
                self._write("    " + line + "\n")
        else:
            self._write("[%s] 工具  %s(%s)\n" % (self._stamp(), name, args[:160]))
            first = (result or "").replace("\n", " ")[:120]
            self._write("         └→ %s\n" % first)
        self._emit("tool", {"name": name, "args": args[:200], "result": result[:400], "ts": self._stamp()})

    def say(self, target: str, text: str) -> None:
        if self.level == "off":
            return
        self.end_output()
        self._write("[%s] 说话  （%s）%s\n" % (self._stamp(), target or "没人", text))
        self._emit("say", {"text": text, "target": target or "", "ts": self._stamp()})

    def note(self, text: str) -> None:
        if self.level == "off":
            return
        self.end_output()
        self._write("[%s] %s\n" % (self._stamp(), text))


def null_trace() -> Trace:
    return Trace(level="off")
