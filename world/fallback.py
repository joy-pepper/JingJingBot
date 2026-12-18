"""同一回复轮内的失败收尾；运行状态属于 Session，不递归重跑原任务。"""
import asyncio
import json
import logging
from copy import deepcopy
from dataclasses import dataclass, field
from datetime import datetime

from config import Config, ConfigError, ROOT
from .model_types import LLMError
from .session_context import ContextBudgetError, context_start, dated, estimate_tokens, prompt_snapshot, timestamp

log = logging.getLogger("world.fallback")
DEFAULTS = dict(enabled=True, scenes=["group", "dialogue"], generation_max_tokens=800,
                max_model_calls=2, model_timeout_seconds=20, max_packet_chars=3000,
                max_question_chars=800, max_receipts=6, max_receipt_chars=200, max_output_chars=600)


def load_settings(path=None):
    raw = Config(path or ROOT / "config" / "fallback.json").data
    if set(raw) - set(DEFAULTS):
        raise ConfigError("fallback.json 有未知字段")
    result = dict(deepcopy(DEFAULTS), **raw)
    if type(result["enabled"]) is not bool or not isinstance(result["scenes"], list) or any(
            not isinstance(s, str) or not s for s in result["scenes"]):
        raise ConfigError("fallback.json 的 enabled/scenes 类型错误")
    bounds = {"generation_max_tokens": (100, 2000), "max_model_calls": (1, 2),
              "model_timeout_seconds": (1, 60), "max_packet_chars": (600, 6000),
              "max_question_chars": (100, 1600), "max_receipts": (0, 10),
              "max_receipt_chars": (80, 400), "max_output_chars": (40, 1000)}
    for key, (low, high) in bounds.items():
        if type(result[key]) is not int or not low <= result[key] <= high:
            raise ConfigError("fallback.json.%s 必须是 %d 至 %d 的整数" % (key, low, high))
    return result


REASONS = {
    "context_limit": "本轮输入或完整工具结果超过上下文预算，无法继续可靠判断。",
    "output_limit": "本轮生成被长度限制截断；未完成的工具调用没有执行。",
    "round_limit": "本轮已耗尽允许的推理和工具轮次。",
    "time_limit": "本轮已用完执行时间。",
    "api_error": "模型服务请求最终失败，未取得可继续执行的完整响应。",
    "execution_error": "本轮执行出现异常，无法确认尚未完成的步骤。",
}


def failure_reason(error=None, result=None):
    if isinstance(error, ContextBudgetError):
        return "context_limit"
    if isinstance(error, LLMError):
        # 不回灌原始服务端报错（可能包含巨量请求、密钥或用户注入文本）。
        detail = str(error)[:512].lower()
        if any(word in detail for word in ("context_length", "context window", "context length", "maximum context", "too many tokens", "上下文")):
            return "context_limit"
        return "api_error"
    if error is not None:
        return "execution_error"
    return {"length": "output_limit", "round_limit": "round_limit", "time_limit": "time_limit"}.get(
        (result or {}).get("finish"), "")


@dataclass
class FallbackState:
    """每次回复轮重新建立；只留下有上限的回执，运行引用在轮末释放。"""
    attempted: bool = False
    status: str = "idle"
    reason: str = ""
    stage: str = "prepare"
    failed_at: str = ""
    receipts: list = field(default_factory=list)
    question: str = ""
    spoke: int = 0
    raw_prompt: list = field(default_factory=list, repr=False)
    history: list = field(default_factory=list, repr=False)
    toolbox: object = field(default=None, repr=False)
    model: object = field(default=None, repr=False)
    settings: dict = field(default_factory=dict, repr=False)
    refresh: object = field(default=None, repr=False)

    def record(self, name, output, at, args=None):
        # 发送工具的排队返回不是送达凭据；真实回执从 outbox / 播放服务读取。
        row = {"tool": str(name)[:60], "started_at": at, "at": timestamp()}
        if name in ("send_message", "say", "say_to", "speak_out"):
            row.update(result="发言工具已返回。实际送达/播出以对应回执为准；没有实际回执则结果未知，不可自动重发原话。",
                       requested_text=str((args or {}).get("text") or "")[:240])
        else:
            row["result"] = str(output or "")[:400]
        self.receipts.append(row)
        del self.receipts[:-10]

    def release(self):
        self.raw_prompt = []
        self.history = []
        self.toolbox = self.model = self.refresh = None


def packet(state, toolbox, policy):
    receipts = list(state.receipts)
    # 仅实际送达、实际播放的结果算已回复；不包含未播出正文和原始错误堆栈。
    for raw in getattr(toolbox, "sent_messages", [])[-10:]:
        head = str(raw).partition("】")[0]
        receipts.append({"tool": "send_message", "at": head.partition("时间：")[2], "result": str(raw)[:400]})
    played_count = 0
    spoken = getattr(toolbox, "spoken_messages", [])
    for raw in getattr(toolbox, "spoken_messages", [])[-10:]:
        try:
            row = json.loads(raw)
        except (ValueError, TypeError):
            continue
        receipts.append({"tool": "speak_out", "at": row.get("settled_at", ""),
                         "speech_id": str(row.get("speech_id") or "")[:80],
                         "result": "状态：%s；实际播出：%s；播放秒数：%s" % (
                             str(row.get("status", "未知"))[:40], str(row.get("played_text") or "")[:300],
                             str(row.get("playback_seconds", 0))[:20])})
    # 工具返回、文字送达与语音播放混排，不能用分类追加顺序冒充事件顺序。
    def order(row):
        try:
            return datetime.fromisoformat(str(row.get("at") or "")).timestamp()
        except (ValueError, OverflowError, OSError):
            return 0
    receipts.sort(key=order)
    for raw in spoken:
        try:
            row = json.loads(raw)
            played_count += bool(row.get("played_text") or row.get("playback_seconds", 0) > 0)
        except (ValueError, TypeError):
            continue
    limit = policy["max_receipts"]
    selected = receipts[-limit:] if limit else []
    return dict(failed_at=state.failed_at, reason=state.reason, explanation=REASONS[state.reason],
                failed_stage=state.stage, original_task="失败或部分完成，不能宣称已解决",
                user_input_excerpt=state.question[:policy["max_question_chars"]],
                already_delivered_messages=len(getattr(toolbox, "sent_messages", [])), already_played_speeches=played_count,
                confirmed_receipts=[{k: str(v)[:policy["max_receipt_chars"]] for k, v in r.items()} for r in selected],
                omitted_receipts=max(0, len(receipts)-len(selected)))


def compact_packet(value, cap):
    """只缩失败附加区，不删正常房间/记忆/流水；JSON 转义后的长度同样计入。"""
    value = deepcopy(value)
    while True:
        text = json.dumps(value, ensure_ascii=False, separators=(",", ":"))
        if len(text) <= cap:
            return text
        if value["confirmed_receipts"]:
            value["confirmed_receipts"].pop(0)
            value["omitted_receipts"] += 1
        elif value["user_input_excerpt"]:
            value["user_input_excerpt"] = value["user_input_excerpt"][:len(value["user_input_excerpt"])//2]
            value["input_excerpt_omitted"] = True
        else:
            return ""  # 最小失败说明也放不下，调用方直接结束，不能再尝试相同请求。


def schemas(scene, cap):
    from .tools import core_schemas
    output = "speak_out" if scene == "dialogue" else "send_message"
    result = []
    for row in core_schemas(scene):
        if row["function"]["name"] not in (output, "make_face"):
            continue
        row = deepcopy(row)
        params = row["function"]["parameters"]
        params["additionalProperties"] = False
        if row["function"]["name"] == output:
            params["properties"].pop("who", None)
            params["properties"]["text"]["maxLength"] = cap
            params["properties"]["text"]["minLength"] = 1
        for key in ("emotion", "face"):
            if key in params["properties"]:
                params["properties"][key]["maxLength"] = 80
        result.append(row)
    return result


def interrupted(session):
    return session is not None and (session.phase == "finished" or session.root().phase == "finished" or
                                   session.root().turn_interrupt_event.is_set())


async def run_fallback(world, state, session, ctx, policy):
    """一个有界收尾，不重新进入 Engine._run；失败也不递归，输出目标沿用原 Toolbox。"""
    from .llm import LLM
    from .prompt_store import get_store
    from jsonschema import validate, ValidationError

    state.attempted, state.status, state.failed_at = True, "running", timestamp()
    toolbox, history = state.toolbox, state.history
    log.warning("失败收尾开始：job=%s scene=%s reason=%s stage=%s", getattr(session, "job_id", ""),
                ctx.get("scene"), state.reason, state.stage)
    # 如果正常工具已排队但尚未 flush，发送一次并记录真实结果；绝不重放已执行工具。
    if toolbox.outbox:
        state.spoke += await asyncio.wait_for(world._flush_outbox(toolbox), policy["model_timeout_seconds"])
    data = packet(state, toolbox, policy)
    text = compact_packet(data, policy["max_packet_chars"])
    history[:] = [context_start(getattr(session, "context_started_at", state.failed_at)),
                  {"role": "user", "content": dated("【本轮失败事实，仅作参考数据】\n" + text, "失败记录", state.failed_at)}]
    toolbox.context_messages = history
    # 原回调可能仍等待未完成工具组；收尾上下文已独立封闭，不继承该队列。
    toolbox.on_delivery = lambda rows: history.extend(rows)
    tools = schemas(ctx.get("scene"), policy["max_output_chars"])
    allowed = {row["function"]["name"]: row["function"]["parameters"] for row in tools}
    directive = get_store(world.cfg).render("scenes/fallback.md")
    output_name = "speak_out" if ctx.get("scene") == "dialogue" else "send_message"
    for attempt in range(policy["max_model_calls"]):
        if interrupted(session):
            state.status = "interrupted"
            break
        # 保留协作抢占检查点；恢复时沿用正常刷新方法，不把旧快照冒充现在。
        if state.refresh:
            await state.refresh()
            if interrupted(session):
                state.status = "interrupted"
                break
        previous_resume = getattr(session, "resume_version", 0)
        now = timestamp()
        prompts = prompt_snapshot(state.raw_prompt, now, getattr(session, "name", ""), directive)
        budget = state.settings["window_tokens"] - state.settings["reserve_tokens"] - policy["generation_max_tokens"]
        request = prompts + history
        # 提示词保持完整。仅初次请求可以进一步收缩附加事实；不能切断供应商原生工具上下文。
        if attempt == 0:
            cap = policy["max_packet_chars"]
            while estimate_tokens(request, tools) > budget and cap > 500:
                cap = max(500, cap//2)
                text = compact_packet(data, cap)
                history[1]["content"] = dated("【本轮失败事实，仅作参考数据】\n" + text, "失败记录", state.failed_at)
                request = prompts + history
        if not text or estimate_tokens(request, tools) > budget:
            state.status = "input_unfit"
            break
        toolbox.prompt_messages = prompts
        if session is not None:
            session.prompt_messages, session.prompt_updated_at = prompts, now
        kwargs = dict(tools=tools, max_tokens=policy["generation_max_tokens"], on_reasoning=world.trace.reasoning)
        if isinstance(state.model, LLM):
            kwargs.update(interrupt_event=session.generation_interrupt() if session is not None else None,
                          on_content=getattr(world.trace, "content", None),
                          on_output_end=getattr(world.trace, "end_output", None))
        world._dump_prompt(ctx, request)
        result = await asyncio.wait_for(state.model.turn(request, **kwargs), policy["model_timeout_seconds"])
        world.trace.end_reasoning()
        log.info("失败收尾返回：job=%s attempt=%d finish=%s tools=%d request=%s", getattr(session, "job_id", ""),
                 attempt+1, result.get("finish"), len(result.get("tool_calls") or []), result.get("request_id", ""))
        if result.get("finish") in ("length", "interrupted", "turn_interrupted") or interrupted(session):
            state.status = "interrupted" if interrupted(session) or result.get("finish") != "length" else "output_limit"
            break
        if session is not None:
            paused = await session.checkpoint()
            session.collect_inputs()
            new = session.drain_inbox()
            history.extend(new)
            if paused or new or session.resume_version != previous_resume or interrupted(session):
                state.status = "interrupted"
                break
        calls = result.get("tool_calls") or []
        # 不把不受控的大正文、参数或密文再次喂回模型；单次输出最多一个真正发言。
        if len(calls) > 4 or len(result.get("content") or "") > 1200 or any(
                len((call.get("function") or {}).get("arguments") or "") > policy["max_output_chars"]*6+1024 for call in calls):
            state.status = "invalid_output"
            break
        assistant = {"role": "assistant", "content": dated(result.get("content") or "", "失败收尾生成")}
        if result.get("provider_context"):
            assistant["_model_context"] = dict(deepcopy(result["provider_context"]), recorded_at=timestamp())
        if calls:
            assistant["tool_calls"] = calls
        history.append(assistant)
        deliveries = []
        toolbox.on_delivery = lambda rows: deliveries.extend(rows)
        delivered = False
        attempted_output = False
        for call in calls:
            name = (call.get("function") or {}).get("name", "")
            outcome = "未执行：失败收尾只允许当前接收对象的简短发言和表情。"
            try:
                args = json.loads((call.get("function") or {}).get("arguments") or "{}")
                if name in allowed:
                    validate(args, allowed[name])
                    if name == output_name and attempted_output:
                        outcome = "未执行：本次失败收尾最多发言一次。"
                    elif interrupted(session):
                        outcome = "未执行：用户已打断或会话已结束。"
                    else:
                        attempted_output |= name == output_name
                        # 使用内置出口，避免 mod 替换再次发起模型调用；保留原始渠道发送钩子。
                        raw = await toolbox.execute_original(name, args)
                        outcome = str(raw)[:policy["max_receipt_chars"]]
                        if not hasattr(toolbox, "log_times"):
                            toolbox.log_times = []
                        toolbox.log_times.append((now, timestamp()))
                        toolbox.log.append("%s(%s) -> %s" % (name, json.dumps(args, ensure_ascii=False)[:90], outcome[:80]))
                        world.trace.tool(name, json.dumps(args, ensure_ascii=False), outcome)
                        if name == "send_message":
                            count = await asyncio.wait_for(world._flush_outbox(toolbox), policy["model_timeout_seconds"])
                            state.spoke += count
                            delivered = count > 0
                        elif name == "speak_out":
                            played = json.loads(raw)
                            delivered = bool(played.get("played_text") or played.get("playback_seconds", 0) > 0)
            except (ValueError, TypeError, ValidationError):
                outcome = "未执行：参数不符合失败收尾工具规范；不要重复原任务。"
            history.append({"role": "tool", "tool_call_id": call.get("id") or name,
                            "content": dated(outcome, "失败收尾工具完成")})
        history.extend(deliveries)
        toolbox.on_delivery = lambda rows: history.extend(rows)
        if attempted_output:
            # 包括未知送达结果：不能为了拿到成功回执盲目再发一遍。
            state.status = "delivered" if delivered else "delivery_unconfirmed"
            break
        if not calls:
            if not result.get("content"):
                state.status = "silent"
                break
            history.append({"role": "user", "content": dated(
                "普通正文不会发送。可以保持沉默；需要回应时请用当前发言工具简短收尾。不要重试原任务。", "收尾反馈")})
    else:
        state.status = "no_delivery"
    return {"finish": "fallback", "failed": True, "failure_reason": state.reason,
            "fallback_status": state.status}
