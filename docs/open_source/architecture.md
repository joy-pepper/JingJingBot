# 架构概览

JingJingBot 在一个 World 中运行一个角色。网页、聊天渠道、语音和模组为角色提供输入，Session 保存每项工作的执行进度。调度器在协程之间分配一个角色执行槽，让角色可以暂停一件事、处理更紧急的输入，再继续原来的工作。

## 一条群消息如何变成回复

```mermaid
flowchart LR
    Channel["聊天渠道"] -->|IncomingMessage| Scheduler["Scheduler"]
    Scheduler -->|分配执行槽| Session["根 Session"]
    Session --> Handlers["SessionHandlers"]
    Handlers -->|准备场景与上下文| Engine["Engine"]
    Engine --> Model["模型接口"]
    Model -->|工具调用| Engine
    Engine --> Registry["ToolRegistry"]
    Registry -->|发送消息进入出站队列| Outbox["出站队列"]
    Outbox --> Channel
```

渠道将发送者、会话和回复地址整理成 `IncomingMessage`，Scheduler 负责同会话消息的合批、排队和派发。Session 通过已注册的聊天 handler 开始执行。聊天逻辑组合角色设定、相关记忆和当前聊天上下文，Engine 将本场景可用的工具交给模型。模型调用 `send_message` 时，工具将内容放入出站队列，Engine 通过对应渠道投递，发送成功后记录回执和历史。[聊天任务入口](../../world/session_handlers.py) · [消息处理与发送](../../world/engine.py)

## 组件和状态归属

| 组件 | 持有或负责的内容 | 源码入口 |
| --- | --- | --- |
| World | 配置、人物关系、记忆、房间、模组加载以及各 Session 共享的服务 | [`world/engine.py`](../../world/engine.py) |
| Scheduler | 根 Session 的排队、优先级、执行槽和恢复入队 | [`world/scheduler.py`](../../world/scheduler.py) |
| Session | 单次任务的上下文、执行控制、等待状态、时间线、子 Session 和执行结果 | [`world/stack.py`](../../world/stack.py) |
| SessionRegistry | 等待令牌到 Session 的路由，以及等待登记前收到的结果 | [`world/session_registry.py`](../../world/session_registry.py) |
| SessionHandlers | 按任务类型寻找已注册的执行入口 | [`world/session_handlers.py`](../../world/session_handlers.py) |
| Engine | 发起模型请求、执行工具和结算出站消息。执行方法位于 `World` 类，模型协议在单独的桥接模块实现 | [`world/engine.py`](../../world/engine.py) · [`world/model_protocols.py`](../../world/model_protocols.py) |
| ToolRegistry | 内置和模组工具的注册、场景筛选、工具替换和分派 | [`world/tool_registry.py`](../../world/tool_registry.py) |
| Mod | 自己的连接、协议、领域状态和后台工作，通过注册入口接入内核 | [模组加载](../../world/mods.py) · [Mod 与内核边界](mod-boundaries.md) |

运行时负责装配 World、Scheduler 和渠道。角色记忆等共享数据由 World 的服务持久化，单次执行的提示词与上下文由 Session 管理。延迟回复归共享服务，群聊跟进归核心聊天逻辑，报纸定时归报纸模组。到点需要角色执行时，由各自的入口提交任务。[运行时入口](../../world/runtime.py) · [延迟回复](../../world/deferred_replies.py) · [群聊跟进](../../world/group_followup.py) · [报纸模组](../../mod/newspaper/mod.py)

## 等待游戏画面与恢复

游戏工具发出操作后，可以让 Session 等待带令牌的外部结果。游戏模组收到新画面时提交唤醒消息。如果画面先于等待登记到达，SessionRegistry 会暂存结果，原 Session 在登记等待时取回它。Session 让出执行槽后，即使等待条件已经满足，也会重新排队，等应调度的根 Session 获得执行槽才从原处继续。子 Session 挂起时，整条执行链一起让出槽位。[通用游戏协议](game_protocol.md) · [抢占与恢复](session-preemption.md)

抢占在协作检查点发生。恢复时重新构建当前提示词，原 Session 保留上下文以及已发生事件的时间。需要结束当前轮并等待用户下一条消息时，使用 `hang`，下一条消息会开启新一轮。[Session 提示词与上下文](session-preemption.md#提示词与上下文)
