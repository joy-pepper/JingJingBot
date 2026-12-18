# 统一模型接口与平台配置

具名模型配置指定请求协议、模型、网络和能力。当前支持 `chat_completions` 与 `responses`。

配置模板默认选用 `deepseek`，也预置了 `deepseek_pro` 与 `grok`。使用哪个配置，就在 `config/secrets.local.json` 中填写该配置的凭据。

两个 DeepSeek 配置均显式开启思考，声明 `reasoning_efforts:["low","high","max"]` 与 `chat_reasoning_content:true`，默认仍为 low。`chat_reasoning_content` 是通用 Chat 协议能力开关，其他平台默认关闭，不按厂商名称猜测。


## 配置

普通配置位于 `config/app.json` 的 `llm`，完整例子见 `config/app.example.json`。最小结构如下：

```json
{
  "llm": {
    "default": "grok",
    "defaults": {
      "common": {"reasoning_effort": "low", "stream": true},
      "transport": {"trust_env": false, "read_timeout": 180}
    },
    "profiles": {
      "grok": {
        "protocol": "responses",
        "base_url": "https://api.x.ai/v1",
        "model": "grok-4.7",
        "transport": {"proxy": null},
        "capabilities": {
          "reasoning_efforts": ["low", "medium", "high", "xhigh"],
          "output_budget_scope": "visible"
        },
        "native_options": {"include": ["reasoning.encrypted_content"]}
      }
    }
  }
}
```

代理端口需要填写真实整数；本机代理若关闭，模型无法通过该地址访问。直连时设置 `proxy:null`；默认忽略环境代理，只有显式 `trust_env:true` 时读取 HTTP_PROXY 等环境变量。

凭据位于 `config/secrets.local.json`，不放进普通配置：

```json
{"llm":{"profiles":{"grok":{"api_key":"填写密钥"}}}}
```

模型、协议、代理及凭据修改后需要重启内核。`%context reload` 重载上下文策略。用 `python -m tools.check --online --model-only` 给默认模型发送一次短测试请求。

`llm.default` 是未覆盖场景及记忆整理的默认配置。可使用 `llm.routes` 为模型执行场景指定配置名，例如：

```json
"default": "deepseek",
"routes": {
  "c2c": "grok",
  "group": "grok",
  "group_followup": "grok",
  "dialogue": "grok",
  "resume": "grok",
  "defer": "grok"
}
```

这些路由分别对应私聊、群聊、群跟进判断、语音对话、聊天唤醒及延迟回复。路由可使用其他已注册场景名；目标必须是已存在的模型配置，配置加载时校验。游戏、自省、物品等未覆盖场景使用默认模型。记忆整理和模组直接使用 `world.llm.turn` 的辅助调用继续使用默认模型；不是所有由群消息触发的辅助请求都会自动匹配群聊路由。

World 按配置名称复用不保存上下文的 HTTP 客户端，并在关闭时清理全部客户端。Session 第一次模型执行时锁定配置名，抢占/挂起恢复、继续对话及工具后续轮次保持该配置，避免入口场景改变导致换平台；不同 Session 可使用不同模型。角色与记忆整理继续使用独立客户端。配置修改需要重启才能对运行中的内核生效。

## 公共参数与原生扩展

解析优先级：内置默认值 → `llm.defaults` → 具名配置覆盖 → 本次调用显式参数。场景生成额度继续由 `context.json` 决定，记忆整理额度继续由 `memory.json` 决定，作为具体请求参数交给模型层。

| 分区 | 字段与默认值 |
| --- | --- |
| `common` | `reasoning_effort:"low"`、`stream:true`；可选 `temperature`、`top_p` |
| `transport` | `proxy:null`、`trust_env:false`、`connect_timeout:15`、`read_timeout:180`、`write_timeout:30`、`pool_timeout:15`、`retries:2` |
| `capabilities` | `tools:true`、`stream:true`、`reasoning_efforts:["low","medium","high"]`、`output_budget_scope:"total"`、`chat_token_parameter:"max_tokens"`、`chat_reasoning_content:false` |
| `native_options` | 额外的原生 JSON 参数，例如 `include`、`parallel_tool_calls`；默认空对象 |

超时范围大于 0 且不超过 3600 秒，重试为 0–5。读取超时限制等待下一段数据的时间，并非整个请求的总时长。公共浮点参数拒绝非有限值；未知普通字段拒绝加载。能力声明需按实际使用的模型填写，不自动猜测型号。

不支持思考参数的模型可设置 `common.reasoning_effort:null`、`capabilities.reasoning_efforts:[]`，桥接器会省略该字段。现有业务默认继承公共配置；某个模组显式传入 `effort` 时，该参数优先，并检查是否受模型支持。

原生参数不能覆盖统一接口管理的 `model/messages/input/instructions/tools/tool_choice/stream/stream_options`、生成额度、思考强度、采样设置，也不能设置 `previous_response_id/background/context_management` 或把密钥/请求头混入请求体。`store` 只接受 false。发生冲突会在请求前报配置错误，不静默覆盖。原生扩展不自动跨协议转换，其余字段由服务端校验。

## 统一调用

兼容现有入口：

```python
result = await world.llm.turn(
    messages,
    tools=schemas,
    max_tokens=2000,
    interrupt_event=session.generation_interrupt(),
)
```

附加关键字参数支持 `stream`、`tool_choice`、`native_options`、`budget_scope`、`on_content`、`on_output_end`。`tool_choice` 使用 auto/required/none 或 Chat 风格指定函数对象，Responses 桥接器负责转换。`on_content(chunk)` 接收普通正文增量，工具名/参数不会进入该回调；`on_output_end()` 在单次尝试结束、失败或中断时收尾。`LLM(cfg, profile="deepseek")` 可以创建选定配置的独立客户端；客户端不拥有聊天上下文，使用方负责 `close()`。

返回保留原字段 `content/reasoning/tool_calls/finish/usage`，增加 `profile/protocol/budget_scope/provider_context`：

- `content`：正文；`reasoning`：接口实际返回的可展示思考或摘要，不包含解密后的私有推理。
- `tool_calls`：统一的 function/name/arguments 调用结构；同轮多个调用都保留。
- `finish`：stop、tool_calls、length 或 interrupted；拒绝、网络及接口错误通过带 `kind/status/retryable` 的 `LLMError` 报告。
- `usage`：统一 input/output/reasoning/total tokens，兼容 prompt_tokens/completion_tokens，原始供应商数据保留在 raw；未报告的数值为 null。输出总量优先用实际 total-input，避免不同计费口径导致推理重复加算。
- `provider_context`：成功响应对应的原生输出项；交给 Session 保存，不保存在 LLM 客户端里。

开启 `chat_reasoning_content` 后，Chat 桥接器将每条已完成 assistant 响应的 `reasoning_content` 原文保存在 `provider_context` 中，保留空白并包含未调用工具的普通回复。请求时从对应消息的 `_model_context` 取回；只有接口、模型和凭据均一致才回传原文，其他来源或旧消息补空字段，不借用其他平台思考。显示用 `reasoning` 仍可去除首尾空白，不能用它替代原生思考。此要求对应 DeepSeek 思考模式携带工具时对全部历史 assistant 思考的回传约束。中断或截断的响应不生成可重放的原生上下文，半截工具仍不得执行。原生思考随完整工具组一起计入滑动预算和删除，恢复会话时继续刷新提示词，保留原生成时间。Chat 核对日志新增服务端 `api_model`、响应 ID、结束原因及思考字符数，不在核对摘要中记录原始思考或密钥。

当前统一接口面向文字与函数工具，图像识别仍走独立 VLM 服务。新增其他多模态协议需另行扩展输入类型，不能把不支持的数据静默转为字符串。

## 预算范围

`output_budget_scope` 是显式声明的额度语义：`total` 表示总生成，`visible` 表示只限制可见输出。桥接器使用 Chat 的 max_tokens/max_completion_tokens 或 Responses 的 max_output_tokens，但不把同名/相似字段当作相同限制。

当前 Grok 配置使用 visible：推理及函数调用不包含在该输出上限中。因此该配置不是总推理、总费用的硬上限。显式调用 `budget_scope="total"` 与配置不一致时，会在发请求前报错，而不会假装已经施加总额度限制。记忆整理输入同步携带 generation_budget_scope，避免提示词错误描述预算。`/prompts` 最近实际请求参数也显示 profile、protocol、budget_scope。

## Session 历史、恢复和裁剪

Responses 使用本地完整历史和 store=false，不依赖服务端 previous_response_id。成功返回的 output 原样附在对应 assistant 消息的 `_model_context`，包括原生 message、function_call、加密 reasoning；桥接器下一轮回传原始项，避免重复生成工具调用。

时间戳以独立历史元数据消息携带，不能改写加密项。提示词恢复刷新后，使用新的 system 前缀及保留的 Session 历史。附属数据参与本地输入估算，滑动时与其 assistant/tool 组整体删除。切换接口、模型或凭据后，通过非明文身份摘要隔离原生历史，只保留普通上下文供新模型阅读。

流式中断保留已经收到的文本、摘要及半截工具参数供 Session 留痕，半截工具不执行，也不作为原生输出回放。Responses 的 incomplete 响应同样不回放未完成工具。网络流提前结束且没有完成标记会报错，避免把空结果误判成结束。

Responses 完成事件缺少或只携带部分 output 时，桥接层按原输出索引补回 `response.output_item.done` 的完整项，并按原生 id/call_id 去重。未完成项或冲突调用按流错误处理。

`world.llm` 的“模型响应核对”日志记录本地 request、API response ID、原始状态、完成事件 output 类型、流式已见/完整工具数、完成事件工具数、补回数、最终工具数、正文长度、提供的工具数量和 tool_choice。补回输出及核对失败会单独警告。Session 和群跟进返回日志附带同一 request，最终审计记录也保存 request_id/response_diagnostics，便于对应到具体会话；日志不输出完整正文、工具参数或加密推理。

例如 stream_calls_done=1、terminal_calls=0、recovered_calls=1、final_calls=1 表示桥接补回了调用；所有工具计数均为 0、terminal_output_types 含 message 且 text_chars>0，表示 API 返回普通正文。finish=stop 是本地归一化值，不能单独作为 API 原始结束证据。

`all` 和 `full` 轨迹级别以「正文（未发送）」显示普通正文。实际发消息和播放语音由对应工具调用执行并记录。

401/402/403、无效参数和拒绝不重试；408/429/5xx、网络失败及可恢复的流错误有限重试，流式耗尽重试后尝试一次非流式。重试等待也响应中断。客户端错误文字会移除当前密钥，不记录完整请求体或 Authorization。

## 扩展位置

- `world/model_config.py`：配置和能力校验。
- `world/model_types.py`：统一请求、错误、用量结构。
- `world/model_protocols.py`：无状态协议桥接器及注册表。
- `world/llm.py`：共享 HTTP、重试、中断和桥接调度。
- `world/engine.py`：把原生历史附在 Session 的对应消息上。

新增协议实现 build/feed/finish/plain 并注册到 PROTOCOLS，再扩展配置协议校验及对应测试。平台差异优先通过配置表达；不得在 Scheduler、游戏规则或业务 Session 中加入平台名称特判。

接口依据：[Chat Completions](https://docs.grok.com/developers/rest-api-reference/inference/chat-completions.md)、[Responses](https://docs.grok.com/developers/rest-api-reference/inference/responses.md)、[多轮推理建议](https://docs.grok.com/developers/model-capabilities/text/best-practices)。
