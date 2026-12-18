"""API 协议桥接：转换请求和流式事件，业务层不识别供应商。"""
from copy import deepcopy
import json

from config import ConfigError
from .model_config import native_options
from .model_types import LLMError, result_of

CONTEXT_FIELD = "_model_context"


def common_payload(profile, request, extra=None):
    if type(request.max_tokens) is not int or request.max_tokens <= 0:
        raise ConfigError("生成额度必须为正整数")
    if type(request.stream) is not bool:
        raise ConfigError("stream 必须为布尔值")
    choice = request.tool_choice
    if not (isinstance(choice, str) and choice in ("auto", "required", "none") or
            isinstance(choice, dict) and choice.get("type") == "function" and
            isinstance(choice.get("function"), dict) and isinstance(choice["function"].get("name"), str)):
        raise ConfigError("tool_choice 应为 auto/required/none 或指定函数")
    if not request.tools and choice != "auto" and choice != "none":
        raise ConfigError("要求调用工具时必须提供工具定义")
    if request.tools and not profile.capabilities["tools"]:
        raise ConfigError("当前模型未声明工具调用能力")
    if request.stream and not profile.capabilities["stream"]:
        raise ConfigError("当前模型未声明流式能力")
    if request.effort is not None and request.effort not in profile.capabilities["reasoning_efforts"]:
        raise ConfigError("请求的思考强度不在当前模型能力声明中")
    payload = dict(profile.native_options, **native_options(extra or {}))
    payload["model"] = profile.model
    payload["stream"] = request.stream
    for key in ("temperature", "top_p"):
        if key in profile.common:
            payload[key] = profile.common[key]
    return payload


class ChatCompletions:
    name = "chat_completions"

    def build(self, profile, request, extra=None):
        payload = common_payload(profile, request, extra)
        # 内部附属数据不属于 Chat 消息字段，切换协议后也不能误发到另一平台。
        payload["messages"] = []
        for row in request.messages:
            message = {k:deepcopy(v) for k,v in row.items() if k in
                       ("role", "content", "tool_calls", "tool_call_id", "name")}
            if row.get("role") == "assistant" and profile.capabilities["chat_reasoning_content"]:
                context = row.get(CONTEXT_FIELD) or {}
                # 思考原文随该条历史保存；只允许回传到同接口、模型和凭据，不用显示用摘要代替。
                # 无原生历史的旧消息补空字段，不能伪造已丢失的思考或借用其他模型的思考。
                message["reasoning_content"] = (context.get("reasoning_content", "")
                                                if context.get("key") == profile.context_key else "")
            payload["messages"].append(message)
        payload[profile.capabilities["chat_token_parameter"]] = request.max_tokens
        if request.effort is not None:
            payload["reasoning_effort"] = request.effort
        if request.stream:
            payload["stream_options"] = {"include_usage": True}
        if request.tools:
            payload.update(tools=request.tools, tool_choice=request.tool_choice)
        return payload

    def feed(self, chunk, progress, emit, emit_content=None):
        if chunk.get("error"):
            raise LLMError("模型流式接口报告错误", kind="provider")
        for key in ("id", "model"):
            if chunk.get(key):
                progress[key] = chunk[key]
        if chunk.get("usage"):
            progress["usage"].update(chunk["usage"])
        choices = chunk.get("choices") or []
        if not choices:
            return None
        choice = choices[0]
        delta = choice.get("delta") or {}
        for key, target in (("content", "content"), ("reasoning_content", "reasoning")):
            value = delta.get(key)
            if value:
                progress[target].append(value)
                if target == "reasoning":
                    emit(value)
                elif emit_content:
                    emit_content(value)
        for item in delta.get("tool_calls") or []:
            index = int(item.get("index") or 0)
            slot = progress["calls"].setdefault(index, {"id":"", "type":"function", "function":{"name":"", "arguments":""}})
            if item.get("id"):
                slot["id"] = item["id"]
            fn = item.get("function") or {}
            if fn.get("name"):
                slot["function"]["name"] = fn["name"]
            slot["function"]["arguments"] += fn.get("arguments") or ""
        if choice.get("finish_reason"):
            progress["finish"] = choice["finish_reason"]
        return None

    def finish(self, profile, progress):
        if not progress.get("finish"):
            raise LLMError("模型流式连接结束但未收到完成标记", kind="stream", retryable=True)
        finish = progress["finish"]
        if finish in ("end_turn", "completed"):
            finish = "stop"
        if finish in ("content_filter", "refusal"):
            raise LLMError("模型拒绝了本次请求", kind="refusal")
        calls = [progress["calls"][k] for k in sorted(progress["calls"])] if finish != "length" else []
        reasoning = "".join(progress["reasoning"])
        result = result_of("".join(progress["content"]).strip(), reasoning.strip(),
                           calls, finish, progress["usage"])
        if profile.capabilities["chat_reasoning_content"] and finish != "length":
            # 使用既有通用 provider_context，Engine 不需要增加供应商判断或跨 Session 状态。
            result["provider_context"] = {"key":profile.context_key, "reasoning_content":reasoning}
        result["response_diagnostics"] = dict(api_response_id=progress.get("id"),
            api_model=progress.get("model"), api_finish=progress["finish"],
            final_calls=len(calls), final_finish=finish, text_chars=len(result["content"]),
            reasoning_chars=len(reasoning), mode=progress.get("mode", "stream"))
        return result

    def plain(self, profile, data):
        choice = (data.get("choices") or [{}])[0]
        msg = choice.get("message") or {}
        if msg.get("refusal"):
            raise LLMError("模型拒绝了本次请求", kind="refusal")
        return self.finish(profile, {"finish":choice.get("finish_reason"), "content":[msg.get("content") or ""],
                           "reasoning":[msg.get("reasoning_content") or ""],
                           "calls":dict(enumerate(msg.get("tool_calls") or [])), "usage":data.get("usage") or {},
                           "id":data.get("id"), "model":data.get("model"), "mode":"plain"})


class Responses:
    name = "responses"

    def build(self, profile, request, extra=None):
        payload = common_payload(profile, request, extra)
        payload.update(input=self.input_items(profile, request.messages), store=False, max_output_tokens=request.max_tokens)
        if request.effort is not None:
            payload["reasoning"] = {"effort": request.effort}
        if request.tools:
            payload["tools"] = [dict(type="function", **deepcopy(tool["function"])) for tool in request.tools]
            choice = request.tool_choice
            if isinstance(choice, dict) and choice.get("type") == "function":
                choice = {"type":"function", "name": choice["function"]["name"]}
            payload["tool_choice"] = choice
        return payload

    def input_items(self, profile, messages):
        items = []
        for row in messages:
            context = row.get(CONTEXT_FIELD) or {}
            if row.get("role") == "assistant" and context.get("key") == profile.context_key:
                # 原始响应项（含密文）保持不变。时间另附元数据消息，不篡改原生推理或工具项。
                if context.get("recorded_at"):
                    items.append({"role":"assistant", "content":"【历史生成完成时间：%s】" % context["recorded_at"]})
                items.extend(deepcopy(context["items"]))
                continue
            role, text = row.get("role"), row.get("content") or ""
            if role == "tool":
                items.append({"type":"function_call_output", "call_id":row["tool_call_id"], "output":text})
                continue
            if text:
                if not isinstance(text, str):
                    raise ConfigError("当前统一文本接口要求消息正文为字符串；图像使用独立视觉服务")
                items.append({"role":role, "content":text})
            for call in row.get("tool_calls") or []:
                fn = call["function"]
                items.append({"type":"function_call", "call_id":call["id"], "name":fn["name"], "arguments":fn["arguments"]})
        return items

    @staticmethod
    def call(item):
        return {"id":item.get("call_id") or item.get("id") or "", "type":"function",
                "function":{"name":item.get("name") or "", "arguments":item.get("arguments") or ""}}

    def feed(self, chunk, progress, emit, emit_content=None):
        kind = chunk.get("type", "")
        if kind == "response.output_text.delta":
            piece = chunk.get("delta") or ""
            progress["content"].append(piece)
            if emit_content and piece:
                emit_content(piece)
        elif kind in ("response.reasoning_summary_text.delta", "response.reasoning_text.delta"):
            piece = chunk.get("delta") or ""
            progress["reasoning"].append(piece)
            emit(piece)
        elif kind in ("response.output_item.added", "response.output_item.done"):
            item = chunk.get("item") or {}
            index = int(chunk.get("output_index") or 0)
            if kind == "response.output_item.done":
                # 只缓存完整项；added/参数 delta 可能只有半截，不能据此恢复并执行工具。
                progress.setdefault("done_items", {})[index] = deepcopy(item)
            if item.get("type") == "function_call":
                progress["calls"][index] = self.call(item)
        elif kind == "response.function_call_arguments.delta":
            index = int(chunk.get("output_index") or 0)
            call = progress["calls"].setdefault(index, self.call({}))
            call["function"]["arguments"] += chunk.get("delta") or ""
        elif kind in ("response.completed", "response.incomplete"):
            progress["terminal_event"] = kind
            progress["terminal_response"] = chunk.get("response") or {}
            return chunk.get("response") or {}
        elif kind in ("response.failed", "error"):
            raise LLMError("Responses 接口报告生成失败", kind="provider")
        return None

    def finish(self, profile, progress):
        if "terminal_response" not in progress:
            progress["response_diagnostics"] = {"terminal_event": "missing",
                "stream_calls_seen": len(progress["calls"]),
                "stream_calls_done": sum(item.get("type") == "function_call"
                                          for item in progress.get("done_items", {}).values())}
            raise LLMError("Responses 流式连接结束但未收到完整响应", kind="stream", retryable=True)
        data = progress["terminal_response"]
        diagnostics = self.diagnostics(data)
        progress["response_diagnostics"] = diagnostics
        diagnostics.update(terminal_event=progress["terminal_event"],
                           stream_calls_seen=len(progress["calls"]),
                           stream_calls_done=sum(item.get("type") == "function_call"
                                                 for item in progress.get("done_items", {}).values()))
        items = deepcopy(data.get("output") or [])
        recovered = []
        conflicts = 0
        for index, item in sorted(progress.get("done_items", {}).items()):
            identities = self.identities(item)
            matches = [other for other in items if identities & self.identities(other)]
            if not identities and index < len(items) and items[index] == item:
                matches = [items[index]]
            if matches:
                if item.get("type") == "function_call" and any(not self.same_call(other, item) for other in matches):
                    conflicts += 1
                continue
            # 完成事件可能只含统计或部分 output；按原索引补回完整项，保留密文和工具 ID。
            items.insert(min(index, len(items)), deepcopy(item))
            recovered.append(item)
        diagnostics.update(recovered_items=len(recovered),
                           recovered_calls=sum(item.get("type") == "function_call" for item in recovered),
                           conflicting_calls=conflicts)
        final_calls = sum(item.get("type") == "function_call" for item in items)
        final_ids = {self.call(item)["id"] for item in items if item.get("type") == "function_call"}
        unresolved = sum(bool(call.get("id")) and call["id"] not in final_ids
                         for call in progress["calls"].values())
        diagnostics["unresolved_stream_calls"] = unresolved
        missing_text = bool(progress["content"]) and not any(item.get("type") == "message" for item in items)
        if data.get("status") == "completed" and (conflicts or unresolved or len(progress["calls"]) > final_calls or missing_text):
            # 完整项不足或两份调用相冲突时显式失败，不能把半截调用执行掉或伪装成正常结束。
            raise LLMError("Responses 流式输出项不完整或与完成事件冲突", kind="stream", retryable=True)
        merged = dict(data, output=items)
        result = self.plain(profile, merged)
        diagnostics.update(final_calls=len(result["tool_calls"]), final_finish=result["finish"],
                           text_chars=len(result["content"]), mode="stream")
        result["response_diagnostics"] = diagnostics
        return result

    @staticmethod
    def identities(item):
        return {(key, item[key]) for key in ("id", "call_id") if item.get(key)}

    def same_call(self, first, second):
        first, second = self.call(first), self.call(second)
        if first["id"] != second["id"] or first["function"]["name"] != second["function"]["name"]:
            return False
        left, right = first["function"]["arguments"], second["function"]["arguments"]
        try:
            # JSON 空白或键顺序变化不算冲突；回放仍保留完成事件的原始参数文本。
            return json.loads(left) == json.loads(right)
        except (ValueError, TypeError):
            return left == right

    @staticmethod
    def diagnostics(data):
        items = data.get("output") or []
        return {"api_response_id": str(data.get("id") or "")[:128], "api_status": data.get("status"),
                "terminal_output": "missing" if "output" not in data else "present" if items else "empty",
                "terminal_output_types": [item.get("type") for item in items],
                "terminal_calls": sum(item.get("type") == "function_call" for item in items)}

    def plain(self, profile, data):
        status = data.get("status")
        if status not in ("completed", "incomplete"):
            raise LLMError("Responses 未正常完成：%s" % status, kind="provider")
        items = data.get("output") or []
        texts, reasoning, calls = [], [], []
        refused = False
        for item in items:
            kind = item.get("type")
            if kind == "message":
                for part in item.get("content") or []:
                    if part.get("type") == "output_text":
                        texts.append(part.get("text") or "")
                    elif part.get("type") == "refusal":
                        refused = True
            elif kind == "reasoning":
                reasoning.extend(part.get("text") or "" for part in item.get("summary") or [])
            elif kind == "function_call":
                if status == "completed" and item.get("status") not in (None, "completed"):
                    raise LLMError("Responses 已结束但工具项尚未完成", kind="stream", retryable=True)
                calls.append(self.call(item))
        if refused:
            raise LLMError("模型拒绝了本次请求", kind="refusal")
        finish = "length" if status == "incomplete" else "tool_calls" if calls else "stop"
        if finish == "length":
            calls = []  # 半截工具不能执行，也不能作为原生历史回放。
        result = result_of("".join(texts).strip(), "".join(reasoning).strip(), calls, finish, data.get("usage"))
        if finish != "length":
            result["provider_context"] = {"key":profile.context_key, "items":deepcopy(items)}
        result["response_diagnostics"] = dict(self.diagnostics(data), final_calls=len(calls),
                                               final_finish=finish, text_chars=len(result["content"]), mode="plain")
        return result


PROTOCOLS = {"chat_completions": ChatCompletions(), "responses": Responses()}
