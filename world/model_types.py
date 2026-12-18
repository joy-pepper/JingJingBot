"""统一模型请求、失败和用量；不持有任何会话状态。"""
from dataclasses import dataclass
from typing import Optional


class LLMError(RuntimeError):
    def __init__(self, message, *, kind="request", retryable=False, status=None):
        super().__init__(message)
        self.kind, self.retryable, self.status = kind, retryable, status


@dataclass
class ModelRequest:
    messages: list
    tools: Optional[list]
    max_tokens: int
    effort: Optional[str]
    stream: bool
    tool_choice: object = "auto"


def usage_of(raw):
    raw = raw or {}
    incoming = raw.get("input_tokens", raw.get("prompt_tokens"))
    reported_output = raw.get("output_tokens", raw.get("completion_tokens"))
    details = raw.get("output_tokens_details", raw.get("completion_tokens_details")) or {}
    reasoning = details.get("reasoning_tokens")
    total = raw.get("total_tokens")
    # total 是供应商实际报告的总量；避免把已包含在 output 中的推理再加一遍。
    output = total-incoming if isinstance(total, int) and isinstance(incoming, int) and total >= incoming else reported_output
    result = dict(raw, input_tokens=incoming, output_tokens=output, reasoning_tokens=reasoning,
                  prompt_tokens=incoming, completion_tokens=output, total_tokens=total, raw=dict(raw))
    if isinstance(output, int) and isinstance(reasoning, int):
        result["visible_output_tokens"] = max(0, output-reasoning)
    return result


def result_of(content="", reasoning="", calls=None, finish="stop", usage=None, **extra):
    return dict(content=content, reasoning=reasoning, tool_calls=calls or [], finish=finish,
                usage=usage_of(usage), **extra)
