"""统一模型调用入口：网络、中断和重试共用，协议差异交给桥接器。"""
from __future__ import annotations
import asyncio
import json
import logging
import uuid
import httpx

from config import ConfigError
from .model_config import ModelProfile
from .model_protocols import PROTOCOLS
from .model_types import LLMError, ModelRequest, result_of

log = logging.getLogger("world.llm")


class LLM:
    def __init__(self, cfg, profile=None):
        self.cfg = cfg
        self.profile_name = profile or getattr(cfg, "default_model_profile", "")
        if self.profile_name and self.profile_name not in (getattr(cfg, "model_profiles", None) or {}):
            raise ConfigError("模型配置不存在："+self.profile_name)
        self._client = None
        self.total_tokens = 0

    @property
    def profile(self):
        if self.profile_name:
            return self.cfg.model_profiles[self.profile_name]
        # 兼容旧 WorldConfig 和测试替身，仍从 cfg 读取当前值。
        return ModelProfile("legacy", "chat_completions", self.cfg.base_url, self.cfg.model, self.cfg.api_key)

    async def start(self):
        if self._client is None:
            profile = self.profile
            t = profile.transport
            self._client = httpx.AsyncClient(
                proxy=t["proxy"], trust_env=t["trust_env"],
                timeout=httpx.Timeout(connect=t["connect_timeout"], read=t["read_timeout"],
                                      write=t["write_timeout"], pool=t["pool_timeout"]),
                headers={"Authorization":"Bearer "+profile.api_key, "Content-Type":"application/json"})

    async def close(self):
        if self._client is not None:
            await self._client.aclose()
            self._client = None

    async def turn(self, messages, tools=None, effort=None, max_tokens=2000,
                   on_reasoning=None, interrupt_event=None, *, stream=None,
                   tool_choice="auto", native_options=None, budget_scope=None,
                   on_content=None, on_output_end=None):
        profile = self.profile
        if budget_scope is not None and budget_scope != profile.capabilities["output_budget_scope"]:
            raise ConfigError("请求预算范围无法由当前模型等价实现；请核对 output_budget_scope")
        request = ModelRequest(messages, tools, max_tokens,
                               effort if effort is not None else profile.common["reasoning_effort"],
                               profile.common["stream"] if stream is None else stream, tool_choice)
        bridge = PROTOCOLS[profile.protocol]
        payload = bridge.build(profile, request, native_options)
        await self.start()
        retries = profile.transport["retries"]
        request_id = uuid.uuid4().hex
        for attempt in range(retries+1):
            progress = {"request_id": request_id, "attempt": attempt + 1,
                        "on_content": on_content, "on_output_end": on_output_end}
            try:
                operation = self._stream(payload, on_reasoning, progress) if request.stream else self._plain(payload)
                result = await self._with_output(operation, interrupt_event, progress)
                break
            except LLMError as exc:
                error = exc
            if not error.retryable:
                raise error
            if attempt == retries:
                if not request.stream:
                    raise error
                log.warning("模型流式不可用，尝试非流式：profile=%s kind=%s", profile.name, error.kind)
                plain_progress = {"on_content": on_content, "on_output_end": on_output_end}
                result = await self._with_output(self._plain(payload), interrupt_event, plain_progress)
                break
            log.warning("模型请求重试：profile=%s attempt=%d kind=%s", profile.name, attempt+1, error.kind)
            await self._interruptible(asyncio.sleep(.6*(attempt+1)), interrupt_event, {})
            if interrupt_event is not None and interrupt_event.is_set():
                return result_of(finish="interrupted")
        result["profile"] = profile.name
        result["request_id"] = request_id
        result["protocol"] = profile.protocol
        result["budget_scope"] = profile.capabilities["output_budget_scope"]
        self.total_tokens += int((result.get("usage") or {}).get("total_tokens") or 0)
        if result.get("response_diagnostics"):
            result["response_diagnostics"].update(tools_offered=len(request.tools or []),
                                                   tool_choice=request.tool_choice, attempt=attempt + 1)
            # 只记结构摘要，不输出密钥、原始正文、工具参数或加密推理。
            log.info("模型响应核对：request=%s profile=%s protocol=%s diagnostics=%s",
                     request_id, profile.name, profile.protocol,
                     json.dumps(result["response_diagnostics"], ensure_ascii=False))
        return result

    @staticmethod
    def _emit_content(progress, piece):
        callback = progress.get("on_content")
        if callback and piece:
            progress.setdefault("content_shown", []).append(piece)
            try:
                callback(piece)
            except Exception:
                pass

    def _emit_final_content(self, result, progress):
        text = result.get("content") or ""
        shown = "".join(progress.get("content_shown", []))
        # 完成事件和非流式响应可能才带正文；只补未显示的后缀，不重放整段。
        if not shown:
            self._emit_content(progress, text)
        elif text.startswith(shown):
            self._emit_content(progress, text[len(shown):])
        elif text.startswith(shown.strip()):
            self._emit_content(progress, text[len(shown.strip()):])

    @staticmethod
    def _end_output(progress):
        if progress.get("output_ended"):
            return
        progress["output_ended"] = True
        callback = progress.get("on_output_end")
        if callback:
            try:
                callback()
            except Exception:
                pass

    async def _with_output(self, operation, event, progress):
        try:
            result = await self._perform(operation, event, progress)
            self._emit_final_content(result, progress)
            return result
        finally:
            # 正常结束、中断、重试和失败都先收尾，再打印状态，避免粘住半行正文。
            self._end_output(progress)

    async def _perform(self, operation, event, progress):
        try:
            return await self._interruptible(operation, event, progress)
        except httpx.TimeoutException:
            raise LLMError("模型请求超时", kind="timeout", retryable=True) from None
        except httpx.HTTPError as exc:
            raise LLMError("模型网络连接失败（%s）" % type(exc).__name__, kind="network", retryable=True) from None

    async def _interruptible(self, request, event, progress):
        if event is None:
            return await request
        if event.is_set():
            request.close()
            return result_of(finish="interrupted")
        task = asyncio.create_task(request)
        stop = asyncio.create_task(event.wait())
        try:
            done, _ = await asyncio.wait((task, stop), return_when=asyncio.FIRST_COMPLETED)
            if task in done:
                return await task
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
            # 半截工具仅供 Session 留痕，绝不附加可回放的原生响应项。
            return result_of("".join(progress.get("content", [])), "".join(progress.get("reasoning", [])),
                             list(progress.get("calls", {}).values()), "interrupted", progress.get("usage"))
        finally:
            for child in (task, stop):
                if not child.done():
                    child.cancel()
            await asyncio.gather(task, stop, return_exceptions=True)

    def _http_error(self, status, body):
        try:
            data = json.loads(body)
            detail = data.get("error", data)
            detail = detail.get("message", detail.get("code", "")) if isinstance(detail, dict) else str(detail)
        except (ValueError, AttributeError):
            detail = "服务未返回有效错误 JSON"
        if self.profile.api_key:
            detail = str(detail).replace(self.profile.api_key, "<redacted>")
        kind = {401:"auth", 403:"auth", 402:"quota", 429:"rate_limit"}.get(status, "invalid_request" if status < 500 else "provider")
        return LLMError("HTTP %d：%s" % (status, str(detail)[:240]), kind=kind,
                        retryable=status in (408, 429) or status >= 500, status=status)

    async def _stream(self, payload, on_reasoning, progress=None):
        profile = self.profile
        bridge = PROTOCOLS[profile.protocol]
        progress = progress if progress is not None else {}
        progress.update(content=[], reasoning=[], calls={}, usage={})
        def emit(piece):
            if on_reasoning and piece:
                try:
                    on_reasoning(piece)
                except Exception:
                    pass
        async with self._client.stream("POST", profile.url, json=payload) as response:
            if response.status_code != 200:
                raise self._http_error(response.status_code, (await response.aread()).decode("utf-8", "replace"))
            async for line in response.aiter_lines():
                if not line.startswith("data:"):
                    continue
                value = line[5:].strip()
                if not value or value == "[DONE]":
                    continue
                try:
                    chunk = json.loads(value)
                except ValueError:
                    raise LLMError("模型流式响应包含损坏的 JSON", kind="stream", retryable=True) from None
                completed = bridge.feed(chunk, progress, emit,
                                        lambda piece: self._emit_content(progress, piece))
                if completed is not None:
                    break
        try:
            result = bridge.finish(profile, progress)
        except LLMError:
            self._end_output(progress)
            log.warning("模型流式响应核对失败：request=%s attempt=%s profile=%s diagnostics=%s",
                        progress.get("request_id", ""), progress.get("attempt", 1), profile.name,
                        json.dumps(progress.get("response_diagnostics") or {}, ensure_ascii=False))
            raise
        self._emit_final_content(result, progress)
        self._end_output(progress)
        diagnostics = result.get("response_diagnostics") or {}
        if diagnostics.get("recovered_items"):
            log.warning("模型流式输出已补回：request=%s profile=%s diagnostics=%s",
                        progress.get("request_id", ""), profile.name,
                        json.dumps(diagnostics, ensure_ascii=False))
        return result

    async def _plain(self, payload):
        body = dict(payload, stream=False)
        body.pop("stream_options", None)
        response = await self._client.post(self.profile.url, json=body)
        if response.status_code != 200:
            raise self._http_error(response.status_code, response.text)
        try:
            data = response.json()
        except ValueError:
            raise LLMError("模型非流式响应不是有效 JSON", kind="provider") from None
        return PROTOCOLS[self.profile.protocol].plain(self.profile, data)
