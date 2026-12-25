# 通用协作抢占与恢复

Session 支持协作式抢占与恢复、流式中断后的片段保留、事件时间戳和恢复时重建提示词。语音对话的播放结算和回复轮中断见 [语音对话](voice-conversation.md)。

## 调度与状态边界

- Scheduler 只按声明优先级请求当前 Root 让出，不判断 tick/message/mod 名称，不用取消 Root 实现可恢复抢占。
- 同优先级排队；老化只影响队列顺序。负优先级可表达高于普通聊天的输入，普通任务老化不会进入该等级。
- Session 拥有 interrupt_event、resume_event、收件箱、时间线、历史上下文和提示词重建配方。Engine 不保存跨 Session 状态。
- Session 自己登记和撤销等待、处理唤醒、结算结束和取消。SessionRegistry 路由令牌并暂存早到结果。`hang` 会结束当前轮并留下等待新消息的标记，下一条消息开启新一轮。
- 计时等待、事件等待和抢占暂停都释放执行槽；恢复原 Root 时重新入 ready 队列，不重建 Session，不重跑 handler，不更换 job_id。
- 工具普通 await 不自动释放执行槽。Engine 在 LLM 前后、工具边界检查抢占；长 runner 可以主动调用 `await session.checkpoint()`。
- 返回 True 表示已让出并恢复，应重读领域状态，放弃尚未执行的旧计划。原生 LLM 流可中断本次 HTTP 请求；生成片段留在原 Session，半截工具参数绝不执行。
- 已提交外部效果不撤销、不重放。剩余旧工具调用补齐跳过结果后重新决策，保持工具协议完整。
- 子 Session 在所属 Root 的协程和执行槽内运行。子挂起使整条链让出，唤醒子 Session 后仍要等 Root 重新取得执行槽。

## 提示词与上下文

记忆维护不再属于 Session：小时和夜间整理在 World 的后台服务中串行执行，无需通过角色的抢占/恢复机制让出执行槽。维护只更新共享记忆，角色在原有提示词刷新点读取最新结果。

`session.messages` 保存带时间戳的历史上下文，`session.prompt_messages` 保存当前 system 提示词，`session.prompt_factory` 负责重建。恢复时刷新人物、已加载模板、记忆、聊天历史、房间、模组状态和工具 schema，旧 system 不进入历史上下文。

提示词统一包在 `【Session 提示词开始】` / `【Session 提示词结束】` 之间。`【提示词更新时间】` 位于提示词末尾的结束标记之前，以便复用前面稳定的前缀。模组顶部提示词放在 Session 头部之后、核心提示词之前，并随恢复重新采集，见[顶部提示词](mod-development.md#顶部提示词)。`【Session 上下文开始】` 后包含 `【上下文起点时间】`，起点为 Session 创建时的时间，恢复不重置，具体事件以自己的发生时间为准。最后一轮工具限制也位于提示词区内。提示词预览采用同样的封套。

`build_messages()` 返回带重建配方的列表。直接传给 Engine，不要先转成普通 list。动态附加片段使用：

```python
messages = build_messages(
    world.cfg, world.persona, world.state, world.relations,
    world.memory, world.room, now, scene=scene,
    incoming=text, groups=world.groups, ids=world.ids,
    extra_sections=lambda: world.mod_prompt_sections(scene),
    mod_status=world.mod_status_lines(),
)
```

固定片段仍可传列表。恢复重建使用 preview，避免再次消费初始提示词的邮箱。人物卡和模板使用当前已加载快照，人工改文件仍需原有 reload 操作。

自定义 JOB_SPECS 返回普通消息列表时，builder 应为无副作用的提示词构建函数；恢复可能重新调用它获取 system，历史 user/assistant/tool 不重新导入。需要完整动态世界状态时优先使用 build_messages。

## 结果回传与因果时间

```python
world.scheduler.send_to_session(
    job_id, text, source=source_id, at=occurred_at,
)
```

返回 False 表示目标已经失效。接收 Session 自己写收件箱，在安全边界纳入上下文；这不是等待工具的结果，不会解除原来的事件等待。

抢占任务的 `session.interrupted_session_id` 指向被抢占的活动 Session。runner 返回 `{"resume_note": "相关结论"}`，结束时可自动交回；普通聊天交回来源身份、带原时间的输入及实际发送回执，接收方自行判断相关性。跨决策轮指令仍由模组领域状态管理。

实际回复同时包含 `send_message` 的成功发送回执和 `speak_out` 的实际播放回执（含播放结算时间）。被打断或播放失败时只汇总已播出的部分，不把未播出的请求正文当作已回复；有播放进度但缺少确定文字时明确说明。两者都没有实际交付才写“没有发送回复”。

事件恢复可使用 `world.sessions.resume(token, note, job_id, at=...)`。提前唤醒保留原时间。输入、生成、工具开始/完成、发送、状态观测、中断和恢复时间各自记录，不以恢复时间冒充原事件时间。

live/game 各自维护状态变化时间，内核只消费通用 status_lines；历史未记录的变化时间显示为未记录。语音现已复用该抢占恢复模型，speak_out 统一等待设备播放结算，具体协议见 [语音对话](voice-conversation.md)。

## 核心睡眠状态（2026-11-26 用户补充要求）

`prompts/core.md` 统一呈现 `【睡眠】` 状态，后面紧跟当前适用的行为提示。关闭表示不需要睡眠；开启表示立即处于睡眠；自动显示配置时段及当前是否在睡眠。临睡与被吵醒提示不再由各场景单独插入，恢复时按新时间和运行时设置重新计算。

`%sleep off/on/auto` 对应上述三态。显式 auto 覆盖配置中的禁用，旧空字符串仍按配置解释。调度、状态衰减、直播 tick、聊天睡眠阶段和 CLI 状态共用同一语义，防止提示词说已睡眠但实际仍按白天运行。
