# 上下文配置

`config/context.json` 统一管理普通执行会话的上下文与显示预算。优先级为：内置默认值 → 文件 `defaults` / `prompt` → `scenes.<场景>` → 具体任务显式执行参数。嵌套字段逐项合并，无需复制整个分区。

## 结构和修改方式

文件分为三层，例如：

```json
{
  "defaults": {
    "window_tokens": 64000,
    "generation_max_tokens": 2500,
    "max_rounds": 15
  },
  "prompt": {
    "chat": {"limit": 10, "max_chars": 120, "meaning_chars": 80},
    "events": {"hours": 3, "limit": 18, "max_chars": 80},
    "long_memory": {"limit": 18, "max_chars": 0}
  },
  "scenes": {
    "group_followup": {
      "generation_max_tokens": 1000,
      "prompt": {"group_chat": {"limit": 12, "max_chars": 320}}
    },
    "dialogue": {"generation_max_tokens": 1600, "max_rounds": 6}
  }
}
```

首次更新代码需要重启内核。之后编辑文件，执行 `%context reload`；需要 `context` 或 `all` 聊天命令权限。重载先完整校验所有场景，失败保留原快照。正在进行的请求不取消，下一次请求读取新值；提示词也重新组装，已进入历史的文字不会因显示设置改变而被追溯删除。

`%context show` 查看默认有效值，`%context show group_followup` 查看指定场景及逐字段 `sources`。`/prompts` 的“上下文最终配置与参数来源”还显示各场景值，以及最近实际请求的任务覆盖、估算输入量与时间。场景预览反映当前配置，最近请求记录反映当时参数。

## 执行和滑动参数

下列字段可写入 `defaults`，也可写入某个场景覆盖。

| 字段 | 默认值 | 作用 |
| --- | ---: | --- |
| `window_tokens` | 64000 | 本地请求总窗口预算，应匹配模型能力 |
| `reserve_tokens` | 2048 | 除生成额度外额外预留的空间 |
| `trim_target_ratio` | 0.75 | 滑动后争取降至输入预算的比例 |
| `max_history_messages` | 160 | Session 历史消息数上限，工具调用与结果保持完整 |
| `speech_history_limit` | 80 | 对话同步共享实际发言时的读取窗口；目前由语音服务使用 |
| `generation_max_tokens` | 2500 | 单次模型调用的生成额度；范围由所选模型的 `capabilities.output_budget_scope` 明确声明，见[统一模型接口](model-api.md) |
| `max_rounds` | 15 | 每次执行最多调用模型多少轮 |
| `max_seconds` | 60 | 执行循环在检查点限制的活跃时间，不含 Session 暂停时间 |

`max_seconds` 不会强制取消已经开始的请求或工具；网络请求超时仍使用原网络配置。群跟进是单次只读请求，只使用生成和窗口预算，不通过循环实现轮数/活跃时间限制。

整数执行参数范围 1–1000000，窗口至少 4000、历史消息上限至少 8；比例范围 0.3–0.9。必须满足 `reserve_tokens + generation_max_tokens < window_tokens`。未知字段、错误类型及无效场景配置都会拒绝加载。

请求输入预算为窗口减去生成额度与预留；估算包含提示词、工具 schema、历史，使用保守估算，并非供应商精确 tokenizer。达到阈值时 Session 滑动旧历史；最新输入或固定提示词本身过大时明确报预算错误，避免发送已知超预算请求。群跟进同样检查预算；其最新群聊窗口作为一个完整输入，过大时返回 failed 并记录原因，使用既有有限重试流程。

## 注入提示词的显示量

`prompt.related_memory.limit` 默认 8、`max_chars` 默认 160，控制自动关联的长期档案数与每条正文长度。关联条目占用 `long_memory.limit` 中的名额，去重后用普通重要档案补齐；人工 injected 记忆继续保留。可在 `scenes.<场景>.prompt.related_memory` 覆盖，limit=0 关闭该场景的关联。恢复仍刷新其他提示词，Session/mod 的关联策略见 [本地向量记忆](memory-vectors.md)。

放在全局 `prompt` 或 `scenes.<场景>.prompt` 中，普通分区支持 `limit` 和 `max_chars`；`events` 还支持 `hours`，`chat` 还支持 `meaning_chars`。`mention_history` 使用下方独立字段。

| 分区 | 默认数量 / 单条字数 | 内容 |
| --- | --- | --- |
| `chat` | 10 / 120 | 当前会话近期聊天，包含实际发送记录 |
| `events` | 18 / 80 | 近期流水，默认取最近 3 小时；沿用各场景过滤规则 |
| `long_memory` | 18 / 0 | 长期档案正文，沿用权限和可见性过滤 |
| `mid_memory` | 50 / 0 | 中期记忆候选，排除小时摘要后展示 |
| `hourly_summary` | 3 / 0 | 小时摘要，沿用近期候选窗口筛选 |
| `group_chat` | 8 / 40 | 正式群聊的额外群消息窗口 |
| `own_replies` | 2 / 320 | 群跟进判断中的本群角色实际发言 |

`limit=0` 关闭该分区正文注入；`max_chars=0` 不额外截断单条正文。它们不改变数据库的保存量，也不会恢复采集阶段已经截断的内容。显示整数范围 0–100000，`events.hours` 至少为 1。注入量是上限，实际数量受候选窗口、过滤、现有记录数量影响。最新用户输入和具体任务内容不受历史显示量开关影响；人物相关的固定关系记忆也继续保留。

群跟进默认覆盖 `group_chat=12/320`，并独立保留 `own_replies=2/320`，避免其他人的消息挤掉角色刚发过的话。

### 发言含义与被 @ 后的本群历史

`prompt.chat.meaning_chars` 默认 80，控制“最近的对话”中角色消息末尾 `〔含义：…〕` 的显示长度，0 表示隐藏含义，不影响正文。私聊、群聊等使用此共享排版；群跟进自己的已发送回复也沿用这个含义长度。含义是内部说明，不属于实际发送内容，没有记录时省略，不替旧回复或用户发言补写。

`prompt.mention_history` 默认值如下，可在 `scenes.group.prompt.mention_history` 逐项覆盖：

```json
{
  "user_messages": 4,
  "role_replies": 4,
  "max_chars": 160,
  "meaning_chars": 80,
  "max_total_chars": 1800
}
```

只在本批输入具有渠道提供的真实 @ 标记时补充，群跟进主动生成的输入不会冒充被 @。用户发言取自当前群最多 2000 条的既有群流水，包含此前未触发 Session 的发言；角色回复通过 SQLite 本群受众索引检索，仅使用实际发送成功且明确标注该用户的记录。每条一行，保留完整本地日期和时分，含义附在末尾。

同批最多三位被 @ 触发的发言者共享 4 条用户发言和 4 条角色回复预算，用户发言名额轮流分配。只取整个当前批次开始之前的记录，排除当前源消息 ID 与普通近期对话/群窗口已经展示的记录，按时间合并；恢复时保留原触发边界，后到输入不伪装成触发前历史。受众为 `["all"]` 或未标注的旧回复不推断为个人回复，跨群记录也不混入。

`user_messages` / `role_replies` 为 0 分别关闭该类补充，`max_chars=0` 不额外截断正文，但仍受总预算约束；`meaning_chars=0` 隐藏含义；`max_total_chars=0` 关闭整块补充。超出总字数时移除完整的较早行并注明省略，不把半段含义留下。没有可补记录时不显示空区块。普通近期窗口仍保留，历史资料不足时不会推测填充。

## 场景和原参数迁移

普通入口包括 `c2c`、`group`、`tick`、`group_followup`、`dialogue`、`effect`、`resume`、`defer`。模组场景可直接用其注册名配置，例如 `game`、`live`；内核不根据模组名特判。

现有数值已保留：群跟进 1000 tokens；对话 1600 / 6 轮；物品效果 1200 / 4 轮；恢复 1500 / 3 轮；延后处理 2000；游戏场景 2000；直播 2000 / 4 轮。其余继承默认。对话原来的 `voice.json.dialogue.rounds/max_tokens` 已迁入 `context.json.scenes.dialogue`，旧位置不再接受，避免两个入口互相遮盖。旧版平铺窗口字段仍可读取，但不可与新 `defaults` 混用。

游戏的明确 `max_tokens` 继续作为任务覆盖；未配置具体游戏额度时，继承 `scenes.game`。记忆整理的单元大小、生成及输入预算仍归 `config/memory.json`；语音设备、ASR、播放与空闲结束归 `config/voice.json`；游戏短日志等领域参数仍归对应模组配置。任务清单、联系人摘要和模组自己生成的内容未统一改为显示参数。

模组接入方法见 [Mod 开发指南](mod-development.md)。

群聊和语音对话的失败收尾保留本文件配置的全部常规提示词分区，只压缩失败执行上下文。收尾生成和附加信息上限独立放在 `config/fallback.json`，仍按同一场景的窗口和预留做整体检查，详见 [会话失败收尾](session-fallback.md)。
