# Mod 开发指南

本文描述当前代码实际支持的扩展接口。架构硬边界见 [mod-boundaries.md](mod-boundaries.md)。

模型调用通过统一 `LLM.turn`，协议、代理和原生参数交给模型桥接层。业务入口默认继承具名模型配置的思考强度；Session runner 继续使用 `world._run` 保存历史，不自行维护供应商对话。独立的一次性调用可用 `world.llm.turn`；需要另一个配置时可创建 `LLM(world.cfg, profile="配置名")` 并自行关闭。参数、返回格式和新增桥接器要求见[统一模型接口](model-api.md)。

通过 `world._run` 执行时按 `ctx.scene` 匹配 `llm.routes`，Session 首次选定模型后保持到结束。一次性判断可用 `world.model_for("场景名").turn(...)` 参与场景路由，客户端由 World 统一关闭；直接使用 `world.llm` 则始终使用默认配置。

Session 检查点、动态提示词、事件时间戳和结果回传见 [通用协作抢占与恢复](session-preemption.md)。

核心语音服务及播放结果见 [语音对话](voice-conversation.md)。模组仍经通用工具执行 speak_out；Session 可通过 `interrupt_turn()` 结束当前回复轮、`generation_interrupt()` 合并生成中断原因。持续交互 runner 可用 `world._run(..., session=session, continue_context=True)` 保留同一 Session 历史，每轮提示词独立刷新。上述接口不改变外部工具在安全边界才能让出的规则。

## 1. 从可运行示例开始

仓库提供 `examples/mod_sample/`，包含一个 Session 任务、两个模型场景、两个模型工具、聊天命令和模组提示词。

在仓库根目录执行：

```powershell
# 先安装依赖；新增工具参数校验使用 jsonschema。
.\.venv\Scripts\python.exe -m pip install -r requirements.txt

# 目标目录不存在时复制；不要覆盖已有模组。
Copy-Item -LiteralPath examples/mod_sample -Destination mod/sample -Recurse
```

项目的依赖声明在 `pyproject.toml`。调整后运行 `uv lock` 和 `uv run --no-project python -m tools.export_requirements`，同步更新 `uv.lock` 和 pip 安装清单。安装完整测试环境可用 `.\install.ps1 -AllFeatures` 或 `bash install.sh --all-features`。

重启 World。通过有权限的用户发送 `%help sample` 查看命令，发送 `%sample 请统计 hello world 的词数` 提交模型任务。模型会获得场景和工具，但是否调用工具仍由模型决定。

示例位于 `examples/` 时不会自动加载。`tests/test_mod_tools_scenes.py` 会复制它到临时目录，以模拟模型响应验证完整执行链，不使用真实模型服务。

## 2. 目录、加载与配置

推荐目录：

```text
mod/my_mod/
  mod.py                  # 声明扩展点和处理函数
  mod.json                # 可选，{"enabled": true}
  items.json              # 可选，物品模板
  prompts/
    manifest.json         # 模板文件及占位符清单
    scene.md
    tools/my_tool.md
  image/                  # 可选，模组图片
```

- 加载器按目录名排序，只加载存在 `mod.py` 的目录。
- `NAME` 默认为目录名。推荐使用英文字母、数字、下划线或连字符，并与目录名保持一致。
- `mod.json` 的 `enabled=false` 禁用模组，不注册其扩展。缺省时启用；当前无效的 `mod.json` 也会回退启用，因此应保证配置是有效 JSON。
- 同名 `NAME` 不会覆盖先加载的模组；导入失败会记录日志并跳过。
- 注册名称、Python 处理函数及启停配置变更后需要重启。`%persona reload` 只重载人物卡和提示词，不重新导入 Python 模组。
- 普通模组配置放 `config/mods/my_mod.json`。凭据放 `config/secrets.local.json`，可用 `from config import load_secrets` 后调用 `load_secrets().get("my_mod.token", "")`。
- 不要在导入时打开连接或创建后台协程，使用生命周期钩子管理资源。

## 3. 扩展入口总览

所有扩展都由 `mod.py` 导出，模组只需声明自己使用的项目。

| 导出项 | 内容与调用方式 |
| --- | --- |
| `TOOLS` | 模型工具声明：description、parameters、handler、可选 scenes |
| `JOB_SPECS` | `{场景名: builder(world, payload)}`，生成模型执行规格 |
| `SESSION_HANDLERS` | `{任务类型: async handler(world, session)}` |
| `SESSION_KINDS`、`create_session` | 选择使用自定义 Session 工厂的任务类型 |
| `SCENE_FLAGS` | `{场景名: 配置对象}`，如 skip_relationship |
| `CONVERSATION_SCENES` | `{会话前缀: 场景名}`，用于已有会话恢复等场景解析 |
| `ACTIONS` | `{动作名: handler(ctx, item, params)}`，物品通过 item_use 调用 |
| `COMMANDS` | `%命令` 的权限、说明和 handler(router, ctx) |
| `WEB_ACTIONS` | `{动作名: handler(payload)}`，供已有通用 Web API 调用 |
| `WEB_ROUTES` | `WebRoute` 列表，注册页面、资源、HTTP 或 WebSocket |
| `CHANNELS` | `{渠道名: factory(world, submit)}`，返回 Transport |
| `PROMPT_SECTIONS`、`GLOBAL_SECTIONS` | 场景或全局提示词段落，支持 `position: "top"` |
| `PROMPT_BUILDER(world, scene)` | 动态提示词文本 |
| `TOOL_NOTES` | 修改已有工具说明，不新增工具和执行能力 |
| `prompt_prefix(scene)`、`status_lines()` | 动态顶部提示词、简短模组状态 |
| `is_active()` | 模组运行模式；用于提示词与新模型工具的激活检查 |
| `IMAGES=True`、`IMAGE_DIR` | 挂载模组图片目录，默认 image/ |
| `SETUP(world)` | 加载时同步初始化；此时 Scheduler 尚不可用 |
| `on_scheduler_start(world)` | 同步启动钩子，可用 create_task 创建自管协程 |
| `on_scheduler_stop(world)` | 关闭钩子，支持同步和异步 |

`on_job_start(payload)`、`on_message_out(payload)`、`on_session_finished(payload)` 是同步事件观察钩子。它们分别在聊天批次开始、发送消息进入出站队列、Root Session 清理时调用；不是涵盖所有模型调用或所有发言形式的全局事件总线。

## 4. 注册模型工具

```python
def lookup(ctx, args):
    return {"query": args["query"], "scene": ctx.scene}

TOOLS = {
    "my_mod_lookup": {
        "description": {"file": "tools/lookup.md"},
        "parameters": {
            "type": "object",
            "properties": {"query": {"type": "string", "minLength": 1}},
            "required": ["query"],
            "additionalProperties": False,
        },
        "handler": lookup,
        "scenes": ["my_mod_read", "c2c"],
    },
}
```

- 工具名全局唯一，限 1～64 位英文字母、数字、下划线和连字符，建议加模组前缀。普通 `TOOLS` 不能覆盖内置工具及保留别名；显式替换已有内置工具使用下述 `TOOL_REPLACEMENTS`。
- `description` 支持非空文字，或 `{"file":"相对模板路径.md"}`。文件归属本模组的 `prompts/`，需要在本模组 manifest 中注册，不必修改根目录 `prompts/tools.json`。
- `parameters` 必须是 `type=object` 的 JSON Schema，使用 Draft 2020-12 校验。支持本地 `$defs` / `$ref`；注册表不联网获取外部引用。`format` 默认是说明信息，不自动校验日期、邮箱等格式。
- 声明只接受 description、parameters、handler、scenes 四个字段；拼错字段会拒绝注册，避免场景限制等配置被静默忽略。
- 省略 `scenes` 表示在所有场景可用，包括 effect；提供时必须是非空场景列表。
- handler 接收 `(ModContext, args)`，支持同步函数和 async 函数。字符串原样返回，其他结果须可 JSON 序列化；`None` 返回 `null`。
- 内核在执行前校验参数、当前场景和模组激活状态。隐藏的工具即使被模型手写名称调用，也不会绕过检查。
- 模型参数不符合 schema 时，handler 不会执行。领域校验仍由模组负责，例如目标是否存在、当前业务状态是否允许操作。
- 执行异常返回工具名、异常类型和简短原因，完整异常写日志；取消信号继续向上传播。调用沿用 Toolbox 的记录与 Engine trace。
- `is_active()` 返回 false 时，新工具不展示也不执行；读取激活状态发生异常时，新工具同样不可用。
- 新工具不会自动获得 `%命令` 的用户权限模型。需要用户授权的业务应在 handler 中按其业务身份校验，或提供有权限控制的聊天命令入口。

### 显式替换内置工具

模组可导出 `TOOL_REPLACEMENTS = {内置工具名: 工具声明}`，声明字段与 `TOOLS` 相同。只允许替换当前已有的内置 schema 工具，不能替换隐藏兼容别名或注册不存在的工具。同名只接受第一个有效注册，冲突条目记录日志并拒绝，不按目录顺序叠加多层处理。

启用时，在原工具可用的场景中同时替换参数定义和执行入口，模型只看到一份同名工具；模组 `scenes` 只能进一步缩小范围，不能把 effect 专属工具暴露给普通会话。模组未激活或当前场景不匹配时恢复原 schema 与原执行，旧历史中的参数不因此触发替换。

替换 handler 内可调用 `await ctx.call_original_tool(args)`，继续该内置工具原实现；该方法只允许调用正在被替换的同一个工具，不递归进入自己，不重复记外层工具日志。普通模组工具没有原实现入口。参数校验仍由注册器执行，原实现保留地址校验、原有出站钩子和队列行为。注册、场景限制、停用恢复和原实现调用的完整示例可参考 `tests/test_tool_replacements.py`，这些能力独立于具体业务模组。

工具回调与物品动作使用同一种 `ModContext`：

| 属性或方法 | 含义 |
| --- | --- |
| `ctx.world` | 共享服务入口 |
| `ctx.toolbox` | 当前工具箱；后台任务中可能为 None |
| `ctx.mod_name` | 所属模组名 |
| `ctx.session` | 当前 Session；没有执行会话时为 None |
| `ctx.scene` | 当前工具箱的场景名 |
| `ctx.prompt_messages` | 本次主模型请求的提示词快照副本，含更新和状态信息 |
| `ctx.messages` | 当前执行历史副本，使用方应按目标会话选择及裁剪；不可把原生模型上下文转发给其他平台 |
| `ctx.resolve_message_target(who="")` | 用原发送规则解析并校验文字接收地址，不发送消息 |
| `await ctx.call_original_tool(args)` | 仅替换 handler 可调用被替换工具的原实现 |
| `ctx.world.model_client(profile)` | 复用指定具名无状态模型客户端，由 World 统一关闭；不改变 Session 模型绑定 |
| `ctx.item_path` | 物品动作的相对路径；独立工具通常为空 |
| `ctx.room/state/memory/groups/relations/trace` | 已有共享能力 |
| `ctx.say(text)` | 有回复目标时加入出站队列，由 Engine 统一发送 |
| `ctx.image(name)` | 校验并返回 mod:模组名/文件名 图片引用 |
| `ctx.remember`、`ctx.write`、`ctx.set_mood` | 共享能力的便捷调用 |
| `await ctx.ask(prompt, system="")` | 简单模型调用；不替代有生命周期的 Session |

Mod 是受信任的 Python 扩展。ModContext 用于统一获取上下文，不是代码隔离沙箱。

## 5. 注册模型场景

一个模组可以注册多个不同名字的场景，场景名不需要等于模组名：

```python
def build_read(world, payload):
    return {
        "messages": [
            {"role": "system", "content": "处理本次阅读任务。"},
            {"role": "user", "content": str(payload.get("text") or "")},
        ],
        "ctx": {"scene": "my_mod_read", "conversation": "my_mod:reading"},
        "conversation": "my_mod:reading",
        "rounds": 5,
        "max_tokens": 2000,
        "effort": "low",
    }

JOB_SPECS = {"my_mod_read": build_read, "my_mod_summary": build_summary}
```

`build_summary` 需要自行实现。模组长期维护的提示词应放入自己的模板；完整人物、记忆和房间提示词的构建方式参考示例中的 `world.prompt.build_messages()`。

| builder 返回字段 | 含义 |
| --- | --- |
| `messages` | 交给模型的消息列表 |
| `ctx` | 工具执行上下文，建议显式提供 scene、conversation，按需加入 user_id、reply_to |
| `conversation` | 模型会话记录使用的会话键；不等同于发送地址 |
| `rounds` | 最大模型轮次，默认采用内核默认值 |
| `max_tokens`、`effort` | 本次模型调用预算和思考设置 |
| `allow_tools_last` | 最后一轮是否允许工具，默认 false |
| `now` | 可选，记录此次执行使用的时间 |

执行参数统一通过 [上下文配置](context-configuration.md) 解析。未填写 `rounds/max_tokens` 时继承 `config/context.json` 的全局与当前场景值；显式填写则作为具体任务覆盖，优先级更高。builder 也可返回 `execution_overrides`（使用 `max_rounds/generation_max_tokens` 等规范字段）来精确声明覆盖集合；空对象表示不覆盖，原 `rounds/max_tokens` 即使存在也不参与覆盖。不要把模组的固定默认值标为具体任务参数，否则会遮住用户的场景设置。

直接调用 `world._run` 的持续 runner 可以传 `managed_context=True`，配合 `ctx.scene` 使用统一策略、在请求之间接收热重载；具体任务参数通过 `execution_overrides` 传入。未开启时保留低层兼容行为，调用参数 `max_tokens/rounds` 作为具体任务值，窗口与显示配置仍来自统一策略。提示词通过 `build_messages` 构建时默认读取同一场景；若显式覆盖轮数，应同时将实际轮数传给提示词构建器。

`world.run_scene_job("my_mod_read", payload, session=session)` 调用注册的 builder，再进入通用模型和工具循环。传入的 `session` 决定 control、messages 等生命周期状态的归属。

工具的 `scenes` 按最终 `ctx.scene` 判断，builder 应令它与当前模型场景一致。场景不会因为写入 `JOB_SPECS` 就自动调度，也不会自动创建 Session handler。

`SCENE_FLAGS` 也按全局场景名查找。同一场景的 builder 和 flags 归同一模组，其他模组不能用同名 flags 覆盖它。当前 `skip_relationship` 在聊天批次处理路径中跳过关系更新；它不控制工具权限或 Session 生命周期。

## 6. 新增 Session 任务

任务类型负责决定“执行什么”，场景负责决定“模型这次看到什么”。可以让同一种任务根据 payload 选择多个场景。

```python
async def run_task(world, session):
    return await world.run_scene_job("my_mod_read", session.job.payload, session=session)

SESSION_HANDLERS = {"my_mod_task": run_task}
```

只需要执行函数时，通用 Session 就够用。要初始化本次任务的领域状态，可提供工厂：

```python
from world.stack import Session

SESSION_KINDS = {"my_mod_task"}

def create_session(world, job, scheduler, job_id="", round_id="", conv=""):
    session = Session(job=job, scheduler=scheduler, job_id=job_id,
                      round_id=round_id, scene="my_mod_read", conv=conv)
    session.mod_state[NAME] = {"step": 0}
    return session
```

`SESSION_KINDS` 只选择工厂，不能代替 `SESSION_HANDLERS`。也可以由工厂提供 `session.runner`；已有 live 模组采用这种方式。没有自定义工厂时，内核创建通用 Session。

运行时通过通用接口提交：

```python
world.scheduler.schedule("my_mod_task", {"text": "待处理内容"},
                         priority=2, coalesce="my_mod:task")
```

返回 false 表示被同 coalesce 的活跃任务抑制，模组自行决定是否保留最新领域请求。不要直接操作 Scheduler 的私有队列或 Session 字段。

## 7. 状态、等待和生命周期

Session 的自动关联记忆通过 `session.configure_memory(mode="auto", query_builder=callback, limit=4)` 定制，回调签名为 `(session, event)`，返回简短查询文字或带 query 的筛选对象。模式支持 auto/once/manual/off；`session.request_memory_refresh()` 只请求下一次生成前刷新，不操作调度或历史。等待最多 1 秒，关联条目共享长期记忆名额，子 Session 独立保存策略与快照。完整示例、筛选与原始提示词接入见 [本地向量记忆](memory-vectors.md#提示词自动关联与-sessionmod-接口)。

- World 管配置、记忆、房间、关系及共享服务。
- Scheduler 只选择 Root Session 的执行顺序。
- 每次任务的 messages、control、等待和 mod_state 属于该 Session。
- Mod 管连接、协议、服务状态、缓存和后台任务，并负责清理。
- Engine 执行模型和工具，不保存模组跨 Session 状态。

工具需要等待外部事件时，在存在 Session 的前提下设置：

```python
token = f"{ctx.mod_name}:{ctx.session.job_id}:reply"
ctx.session.control.wait_for_event(token, "等待外部结果")
```

工具返回后，Engine 消费控制信号，Session 登记等待并让出根执行槽。事件就绪后，Scheduler 按原优先级安排根 Session 恢复。模组通过以下入口提交结果。

```python
world.sessions.resume(token, "外部结果已到达", job_id=job_id)
```

token 应包含足够的任务标识。SessionRegistry 管理等待路由和提前到达的结果，模组不用在 Scheduler 中添加等待表。不要在工具内用长时间 sleep 或循环读取 UI 来代替事件等待。

Session 支持 `finish(result)`、`abort(reason)`、`spawn_child(child)`、`child_finished(result)`。子 Session 不单独入 ready 队列，最大深度为 5；需要完整子执行编排时参考现有 Session/Engine 实现。

外部服务断开或资源关闭，需要让一个正在等待的 Root Session 真正退出时，调用 `await session.cancel(reason)`。该接口会终止整条子执行链，清理注册路由和提前唤醒，并取消、等待其执行任务退出，由 Scheduler 的原有完成回调释放占位。如果在该 Root Session 自己的工具中调用，则先正常返回工具结果，再由 Engine 结束执行，不取消当前工具本身。此接口要求对 Root 调用；同步 `abort()` 只标记终止，不能替代它对挂起协程的清理。

等待路由及 pending 清理由 SessionRegistry 的 `discard_session(session)` 管理；模组不要直接修改 waiting 或 pending 字典。游戏及其他外部事件生产方不需要读取这些内部表来判断何时可以发消息：提前到达的事件由注册表和领域适配层接住。

## 8. 物品动作、模板与图片

物品能力继续通过 `ACTIONS` 提供，独立工具不需要伪装成物品：

```python
def water(ctx, item, params):
    return {"result": "浇水完成", "extraData": {"watered": True}, "consume": False}

ACTIONS = {"water": water}
IMAGES = True
```

物品模板 `items.json` 使用模板名到物品对象的映射：

```json
{
  "pot": {
    "name": "示例花盆",
    "description": "可以浇水。",
    "uses": -1,
    "use_effect": {"mod": "my_mod", "action": "water"}
  }
}
```

模板 ID 为 `my_mod:pot`，可通过 `%mail_item_by_id` 的模板查询和寄送机制使用。模板创建新实例，实例自己的 extraData 与后续状态独立保存。

动作支持同步和异步，返回对象；常用字段为 result、error、extraData、consume，也支持 name、description、image、uses 等已有物品更新字段。它与独立工具“返回字符串或 JSON 值”的协议不同。

核心持续效果可通过物品的 `use_effect.buff` 或模组 `ctx.add_buff({...})` 添加，查询用 `ctx.buffs.active()`，移除用 `ctx.remove_buff(id)`。参数为 id/name/description/duration_seconds，相同 ID 刷新计时；内核统一持久化、到期判断与提示词显示，模组不需要创建计时任务。格式、容量、物品使用回执及自然语言效果工具边界见 [持续效果与物品反馈](buffs-and-item-effects.md)。

开启 IMAGES 后可引用 `mod:my_mod/image.png`，文件位于该模组的 image/ 下；IMAGE_DIR 可修改挂载目录。

## 9. 聊天命令、Web 与渠道

聊天命令使用：

```python
COMMANDS = {
    "my_mod": {"permission": "all", "description": "查看模组：%my_mod",
               "handler": command_handler},
}
```

handler 接收 `(router, ctx)`，ctx 包含 user_id、nickname、args、channel。支持同步和异步，返回文字由原渠道回复；可选 silent=true 抑制回复。核心统一检查用户权限、写命令日志并提供 `%help`。不能覆盖内置命令，未知命令仍按普通聊天处理。

所有已注册聊天命令都要求显式授权，包括 `%help`（需要 `help` 权限）。授权位于当前角色 `brain/relations/people.json` 中对应人物的 `permissions` 文本列表，例如 `["help", "game", "live"]`；`["all"]` 表示该用户可执行全部命令。空权限、未配置权限、未登记用户或错误的权限字段类型都不放行。命令声明 `permission: "all"` 仅供拥有全权的用户使用，不表示公开命令。帮助列表与实际执行共用相同判断，只显示当前用户能执行的命令。原有语速、音色、隐私和重载命令分别使用 `speak_speed`、`voice`、`group_privacy`、`privacy`、`reload`，游戏机和直播命令分别使用 `game`、`live`；`mail_item_by_id` 仍与 `mail_item` 共用 `mail_item` 权限。

Web 页面推荐声明：

```python
from aiohttp import web
from world.web_routes import WebRoute

async def page(request):
    return web.Response(text="模组页面")

WEB_ROUTES = [WebRoute("/panel", page)]
```

页面位于 `/my_mod/panel`。默认复用 Web 认证；requires_token=false 明确表示不经过这层认证。WebSocket 也在 handler 中按 aiohttp 的方式建立。路由前缀不能覆盖核心页面。

已有 `WEB_ACTIONS` 可通过 `/api/mod/my_mod/动作名` 的 GET/POST 调用，handler 接收合并后的 payload，支持异步，返回 JSON。这是 Web 接口，不会自动成为模型工具。

渠道用 `CHANNELS = {"my_channel": factory}` 注册。工厂接收 `(world, submit)`，返回实现 async start/send/close 的 Transport。submit 接收通用 IncomingMessage；发送地址应为 `my_channel:目标`。私聊、群聊语义和通用会话管理仍归内核，平台连接、凭据和协议归渠道模组。

群消息应填写 `IncomingMessage.mention`（协议确认真实提及角色才为 true）与 `message_id`（平台源消息 ID），不能从普通正文的 `@名字` 猜测。未填写时分别默认为 false/空字符串；群跟进等合成输入不冒充真实提及。渠道记录群流水和提交消息时应使用同一个经过 aliases 解析的内部用户 ID，源消息 ID 也应一致，以供本群相关历史按对象检索、排除当前输入及去重。

内置 `send_message` 的 `meaning` 与 `audience` 是内部元数据，不传给 Transport，也不生成真实 @。调用原工具的替换实现可继续传入这些参数；`meaning` 为最多 200 字的可选说明，`audience` 是最多三个本群成员短 ID 或单独 `["all"]`。直接追加旧 `(target,text)` 出站元组仍支持，但不自动推测其含义和受众。`on_message_out` 仍只表示进入发送队列，不能据此把发言认定为发送成功；实际正文、含义和受众由内核成功发送后统一保存。

NapCat 通过 CHANNELS、COMMANDS、TOOLS 与模组提示词接入 OneBot 11。普通配置位于 `config/mods/napcat.json`，凭据位于 `config/secrets.local.json` 的 `napcat.access_token`。渠道在记录入站消息前调用 `world.message_policy.is_user_blocked(world, user_id)`。接入步骤和屏蔽机制见 [NapCat](napcat.md) 与 [用户屏蔽与群跟进](user-blocking.md)。

## 10. 提示词与生命周期钩子

提示词放在 `mod/my_mod/prompts/`，由自己的 manifest 声明：

```json
{"scene.md": ["name"], "tools/lookup.md": []}
```

文件内使用 `[[var:name]]`，必须与 manifest 的占位符列表一致。通过 PROMPT_SECTIONS / GLOBAL_SECTIONS / TOOL_NOTES 的 `{"file":...}` 引用，或调用 `mod_text(NAME, "scene.md", world, name="...")`。新工具 description 模板支持人物名 `[[var:name]]`，其他参数不能依赖一次工具调用来填入说明。

### 顶部提示词

对需要在角色人设和核心行为规则之前呈现的模组指令，可以在已有声明中设置 `position="top"`。省略时使用 `body`，在普通模组提示词区域显示。

```python
PROMPT_SECTIONS = [
    {"scene": "game", "file": "important.md", "position": "top"},
    {"scene": "game", "file": "scene.md"},
]

GLOBAL_SECTIONS = [
    {"text": "这里填写全局提示内容", "position": "top"},
]
```

通过 `file` 使用的模板需要在模组的 manifest 中注册，读取与重载沿用 PromptStore。`PROMPT_SECTIONS` 中的 `scene` 用于限定角色执行场景，`group_followup` 可单独限定群跟进判断。`GLOBAL_SECTIONS` 对所有角色执行场景生效。

动态顶部内容使用 `prompt_prefix(scene)`，返回字符串，返回空字符串即可省略。此回调由模组自行决定是否展示当前运行状态。静态声明在模组处于激活状态时生效。多个模组的顶部内容按加载顺序和声明顺序拼装。

```python
def prompt_prefix(scene):
    if scene == "game":
        return "这里填写当前游戏状态对应的提示"
    return ""
```

顶部内容由统一执行入口装配在 Session 头部之后和核心提示词之前，首次执行及抢占、事件等待、计时等待恢复时均重新读取。它属于当前提示词快照，计入正常上下文预算，按声明内容直接显示。后台记忆整理使用各自的专用提示词。通过 `/prompts` 可查看内核与模组场景的通用提示词预览，场景入口来自 `JOB_SPECS`、`SCENE_FLAGS` 和 `PROMPT_SECTIONS` 中显式声明的场景。直接实现 Session handler 的模组也可以通过提示词场景声明获得预览入口。自行组装模型请求的模组仍由自身决定最终提示词内容。

`%persona reload` 会先读取并校验整个提示词快照，成功后一次替换。新工具说明文件也参与校验；失败保留旧快照。模组不应绕过 PromptStore 在每次调用时自行读取提示词文件。

生命周期示例：

```python
import asyncio

task = None

def on_scheduler_start(world):
    global task
    task = asyncio.create_task(service_loop(world))

async def on_scheduler_stop(world):
    global task
    if task is not None:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        task = None
```

service_loop 由模组自行实现。启动钩子是同步函数；关闭钩子可以异步，按启动的逆序执行。连接级服务状态保留在模组中是允许的，前提是内核不依赖该状态，模组自己负责关闭资源。

## 11. 校验、测试与排错

工具和场景在加载完成后统一建立注册表。同名保留先注册者，无效条目写入日志并跳过，不覆盖其他有效扩展。工具参数错误、场景不可用和 handler 错误会返回模型可见的原因。

```powershell
.\.venv\Scripts\python.exe -m unittest discover -s tests -p "test_*.py"
.\.venv\Scripts\python.exe -m unittest discover -s tests -p test_mod_tools_scenes.py
```

开发时至少验证：禁用模组不暴露扩展；重名不能覆盖；错误参数不执行 handler；隐藏工具不能绕过场景限制；任务和工具共享正确的 Session；异步取消和关闭能清理资源；提示词重载失败保留旧快照。

日志查看 `logs/world.log`。注册错误通常包含模组名、导出表和具体键。工具异常包含所属模组和工具名。游戏适配层需要另做构建和真实游戏验证。[游戏连接协议](game_protocol.md)

## 12. 当前统一程度与保留差异

统一的是声明入口、模组归属、共享执行设施和架构边界。工具与场景现在都有全局注册和冲突检查；模组不需要向内核加入业务分支。

尚未强行合并的部分：

- 工具、物品动作、聊天命令、场景 builder、Web handler 各有适合用途的调用签名和返回协议，详见上文。
- 新工具和场景拒绝坏条目并记录日志；渠道名称冲突目前会抛出 ConfigError，其他旧扩展的错误处理并非完全一致。
- SESSION_KINDS 工厂仍按模组声明查找，不是每个 kind 一个工厂对象；一个工厂可按 job.kind 初始化不同任务。
- SCENE_FLAGS 只提供已有内核行为的配置，不会让任意新字段自动生效。
- `is_active()` 不是全局停机开关；已注册场景、任务、物品动作和聊天命令不会自动全部关闭。需要暂停服务时由模组处理；enabled=false 是重启后的完整禁用。
- 定时任务由模组自己的协程决定触发时间，通过启动和关闭钩子管理生命周期。需要角色执行槽时，通过 `scheduler.schedule` 提交由 `SESSION_HANDLERS` 注册的任务类型。
- 模组 Python 代码和注册声明不支持运行时热替换；提示词支持原子重载。

需要新能力时应扩展通用注册协议。不得通过内核判断某个 mod 名、添加专属 job 常量或直接读取模组领域状态来实现。

长期记忆请通过 `ctx.memory` 的公开 API 使用，勿直接追加旧 `archive.jsonl`。兼容 `add_long()` 仍可用，需要更新、合并、归档时使用带候选版本和来源的 `apply_long_changes()`；迁移、配置与查询历史见 [长期档案开发接口](long-term-memory.md)。

持续 Session 可通过 `session.input_sources` 注册同步回调 `source(session)`，在 Engine 安全检查点调用；回调使用 `session.receive(text, source, at)` 提供带时间戳的新事件，不直接改其他 Session 的 messages。结束时移除自己的回调。调用 `world.speech.speak()` 的真实播放结果统一保存，可由 `memory.speech_since(seq, limit)` 按序读取；不要在模组重复写实际发言流水。所有 Engine Session 共用 `config/context.json` 的上下文滑动预算。
