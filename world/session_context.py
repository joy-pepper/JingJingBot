"""Session 时间线：时间属于事件，不能用恢复时间冒充消息的发生时间。"""
from datetime import datetime
from .session_header import with_session
import asyncio
import json


class ContextBudgetError(ValueError):
    pass


def estimate_tokens(messages, tools=()):
    # UTF-8 字节估计保守地覆盖多语言与工具 JSON，不冒充供应商的精确分词器。
    return len(json.dumps({"messages": messages, "tools": tools}, ensure_ascii=False,
                          separators=(",", ":")).encode("utf-8")) + 128


def slide_context(messages, prompt, tools, max_tokens, settings, dropped_before=0):
    """只删除历史前段，以完整工具组为边界；最新用户输入即使在裁剪线前也保留。"""
    budget = settings["window_tokens"] - settings["reserve_tokens"] - max_tokens
    if budget <= 0:
        raise ContextBudgetError("上下文配置未给输入留下空间，请调整 context.json")
    if estimate_tokens(prompt + messages, tools) <= budget and len(messages) <= settings["max_history_messages"]:
        return messages, 0
    header = messages[:1] if messages and "【Session 上下文开始】" in str(messages[0].get("content", "")) else []
    body = messages[len(header):]
    body = [row for row in body if not str(row.get("content", "")).startswith("【上下文滑动】")]
    anchors = [i for i, row in enumerate(body) if row.get("role") == "user" and
               str(row.get("content", "")).startswith("【输入时间：")]
    if not anchors:
        anchors = [i for i, row in enumerate(body) if row.get("role") == "user"]
    anchor = anchors[-1] if anchors else None
    pending, cuts = set(), []
    for index, row in enumerate(body):
        if row.get("role") == "assistant":
            pending.update(call.get("id") for call in row.get("tool_calls", []) if call.get("id"))
        elif row.get("role") == "tool":
            pending.discard(row.get("tool_call_id"))
        if not pending and index + 1 < len(body):
            cuts.append(index + 1)
    fallback = None
    for cut in cuts:
        pinned = [body[anchor]] if anchor is not None and anchor < cut else []
        removed = cut - len(pinned)
        if removed <= 0:
            continue
        notice = {"role": "user", "content":
                  "【上下文滑动】\n滑动时间：%s；累计省略 %d 条较早历史消息。\n"
                  "下面保留最近用户输入及较新的完整交互；较早细节不在本次上下文中，"
                  "不要把未提供的旧计划当作当前事实，需要时查询历史。" % (timestamp(), dropped_before + removed)}
        candidate = header + [notice] + pinned + body[cut:]
        size = estimate_tokens(prompt + candidate, tools)
        if size <= budget and len(candidate) <= settings["max_history_messages"]:
            fallback = (candidate, removed)
            if size <= budget * settings["trim_target_ratio"]:
                return fallback
    if fallback:
        return fallback
    # 固定提示词或最新完整消息组过大时明确失败，绝不发送已知超预算的请求或切断工具协议。
    raise ContextBudgetError("最新输入或完整工具结果超过会话上下文预算；请缩小单次输入/结果，或调整 context.json")


class AnyEvent:
    """多个独立中断原因共用一个等待接口，不把抢占和结束回复轮混为一种生命周期。"""
    def __init__(self, *events):
        self.events = events

    def is_set(self):
        return any(event.is_set() for event in self.events)

    async def wait(self):
        tasks = [asyncio.create_task(event.wait()) for event in self.events]
        try:
            await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
        finally:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)


def timestamp(value=None):
    if isinstance(value, str):
        return value
    if isinstance(value, (int, float)):
        value = datetime.fromtimestamp(value).astimezone()
    return (value or datetime.now().astimezone()).isoformat(timespec="milliseconds")


def dated(text, kind="消息", at=None):
    return "【%s时间：%s】\n%s" % (kind, timestamp(at), text or "")


def prompt_snapshot(messages, updated_at, name="", extra=""):
    """提示词封套只有一个更新时间，结束标记后才是持久的历史上下文。"""
    body = "\n\n".join(m.get("content", "") for m in messages if m.get("role") == "system")
    if extra:
        body += "\n" + extra
    return [{"role": "system", "content":
             "【Session 提示词开始】\n%s\n【提示词更新时间：%s】\n【Session 提示词结束】" %
             (with_session(name, body), updated_at)}]


def context_start(started_at):
    return {"role": "user", "content":
            "【Session 上下文开始】\n【上下文起点时间：%s】\n"
            "以下为本执行上下文的历史记录；每条事件的发生时间以各自时间戳为准。" % started_at}
