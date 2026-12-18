# 游戏连接协议（game mod）

版本：protocol 1

游戏 mod 作为 WebSocket 客户端连接外部游戏。先启动游戏侧的 WebSocket 服务，再让游戏机连接。

## 配置

`config/mods/game.json`：

```json
{
  "connect_timeout": 10,
  "recent_log_count": 20,
  "games": [
    {"id": "demo", "name": "协议示例", "url": "ws://127.0.0.1:9011/game"}
  ]
}
```

- `id`：模型侧使用的短名
- `url`：外部游戏的 WebSocket 地址
- `connect_timeout`：底层握手超时；开机工具另有 3 秒连接等待窗口，以先到的期限为准，不等待游戏首帧
- 同一时间只保持一个连接

## 模型侧操作

```text
item_use("游戏机")                                   → 当前状态；没开机时附可连接列表
item_use("游戏机", {"op":"list"})                    → 可连接列表
item_use("游戏机", {"op":"start"})                   → 返回游戏名和ID列表，不连接
item_use("游戏机", {"op":"start","game":"游戏ID"})    → 连接指定游戏
item_use("游戏机", {"op":"input","input":{...}})     → 输入
item_use("游戏机", {"op":"stop"})                    → 关机
```

未填写、填空或只填写空白的 `game` 不会默认选择任何游戏，也不会中断已有连接。填写不存在的 ID 时返回错误及可连接列表。人工命令 `%game on` 同样只列出游戏，`%game on 游戏ID` 才开机。

## 连接生命周期

```text
idle
  → start：WebSocket 握手，status=connecting
  → WebSocket 连接成功并发出 hello/start：status=running，返回连接成功
  → 等待游戏推送画面；awaiting_input=true 时才触发模型决策
  → stop 或连接断开：idle
```

- 握手成功不等于游戏已就绪
- 没收到第一帧但已建立连接时 `status=running`，显示“已连接，等待游戏画面”，不自动触发 game Session
- connecting 状态下 input 会被拒绝
- `start` 最多等待 3 秒建立 WebSocket 连接并发送 hello/start；成功即返回“连接成功”及本轮会话不再需要操作游戏机的提示，不等待游戏第一帧
- 连接异常或握手被拒绝直接作为 `start` 的失败回执，不额外拉起 game Session
- 连接成功后的 `end`、`error`、断线按后续事件单独报告；没有 input 等待者时也不能吞掉游戏主动报告的 error
- 三秒内未能连接则取消并清理本次连接，返回“连接超时”；连接成功后不会因长期没有画面而被该超时关闭，旧连接迟到画面不能影响新连接
- 同一游戏的并发开机共用当前启动结果；切换游戏、关机或调用方取消时清理未完成的启动
- 在 game Session 内调用开机时，保留调用方执行链以接收连接回执；可操作画面到达后，新决策仍按原 pending 调度规则处理
- 连接成功后发生的游戏结束或断线，继续沿用原结束清理、胜负记录和通知流程
- 连接断开后状态回 idle，不会自动重连

## 握手

mod 连接后立即发送：

```json
{"type":"hello","protocol":1,"token":"..."}
```

```json
{"type":"start","session":"demo","options":{}}
```

- `token` 可为空
- Bot 侧从 config/secrets.local.json 的 game.token 读取握手凭据。未设置该字段时兼容旧 game.json 的 token。
- 游戏侧应校验 token
- 游戏侧应在 start 后尽快发送第一帧
- 不需要额外的 ack；第一帧就是就绪信号

`/gamepad` 通过带 Web Token 的 `/game/debug` 连接已配置的游戏。调试连接发送 `options.manual=true`，
复用 `frame`、`input`、`result` 和 `snapshot` 消息。调试输入没有 `job_id`，依赖 Session 续帧的游戏适配器
应在手动模式下自行发送操作结果和下一帧。同一款游戏的调试连接和模型连接互斥。

## mod → 游戏

### input

```json
{"type":"input","seq":3,"input":{"button":"A"}}
```

- `seq` 由 mod 递增，可用于日志/去重
- `input` 是模型自由填写的 JSON 对象
- 游戏侧必须校验，不可信

### stop

```json
{"type":"stop"}
```

手动关机时发送，随后关闭 WebSocket。

## 游戏 → mod

### frame

```json
{
  "type": "frame",
  "seq": 1,
  "text": "当前画面文字",
  "controls": ["A 跳", "B 攻击"],
  "awaiting_input": true,
  "state": {"hp": 100}
}
```

字段：

| 字段 | 必需 | 说明 |
| --- | --- | --- |
| type | 是 | 固定 `frame` |
| text | 是 | 模型看到的画面文字 |
| controls | 否 | 操作提示。可提供当前帧的 JSON 对象字符串，输入出错时游戏机会将其展示为完整的工具调用示例 |
| awaiting_input | 否 | 默认 true；false 表示只是状态更新，不触发模型 |
| state | 否 | 任意结构化状态，mod 不解释 |
| timestamp | 否 | 带时区的画面生成时间 |
| run_id | 否 | 本局标识，建议与 log 一致 |

行为：

- `awaiting_input=true` 且没有挂起 job → 触发新游戏 job
- 有挂起 job → 唤醒原 job，保留上下文
- `awaiting_input=false` 且没有挂起 job → 只更新状态，不触发模型
- 挂起中的 job 收到 frame 会唤醒，即使 `awaiting_input=false`
- 建议 hang 后的下一帧只发增量信息

### log（独立游戏日志，可选）

游戏有实际事件时直接发送一条消息，无需维护历史窗口，也无需等待 frame：

```json
{
  "type": "log",
  "run_id": "run-20261125-1",
  "timestamp": "2026-11-25T18:20:01.120+08:00",
  "text": "敌人攻击玩家：格挡抵消 5 点，失去 3 点生命。"
}
```

画面独立携带生成时间，同样适用于 `result.frame` 与 snapshot 返回的 frame：

```json
{
  "type": "frame",
  "run_id": "run-20261125-1",
  "timestamp": "2026-11-25T18:20:02.300+08:00",
  "text": "当前画面",
  "awaiting_input": true,
  "controls": []
}
```

- `log` 仅要求 `type` 与非空字符串 `text`，不要求游戏提供序号。日志内容来自实际事件，不从画面差异或操作尝试推测游戏事实。
- `timestamp` 推荐采用带时区的 ISO 8601 时间，日志填事件时间、frame 填采集时间。缺省或无法解析时，game mod 使用收到该消息的时间并明确标注“接收时间”；不会在每次展示时刷新时间。不同机器时钟不准会影响接收时间与游戏时间的比较，接收时间不保证等于事件发生时间。
- game mod 按事件时间排序，时间相同按接收编号排序，保留最新 100 条、每条最多 200 字；重复文本也可能是不同事件，不按内容去重。编号由 game mod 分配，与输入/消息的 `seq` 无关。
- `run_id` 可选但推荐在同一局的 frame 和 log 中一致提供；新局更换标识，game mod 自动清空旧局日志。旧局迟到消息会被忽略，排队中的旧局画面不会搭配新局日志。没有 `run_id` 时只能按连接隔离，游戏需要换连接来明确区分新局。
- 缓存属于 game mod 的连接，跨模型 Session 与决策轮保留；读取不消费，不因 frame 省略日志而清空。关机、切换游戏、重建连接时清空；第一版不做断线补发、历史回放或磁盘持久化。
- `log` 只更新缓存，不触发 job、不恢复 hang、不完成正在等待的 input，也不改变 `awaiting_input`、`result.status` 或 recovery。
- 模型每次看到画面时，同时看到该次展示已收到的同局最新日志；日志可以晚于画面。状态查看、snapshot、新会话、挂起恢复及操作响应附带的画面均采用相同规则；已经生成的模型消息不被后续日志修改。
- `config/mods/game.json` 的 `recent_log_count` 控制显示最近 N 条，默认 20，0 隐藏，最大 100。日志块限制为 2000 字符，过长时优先保留最新事件并说明较早日志已省略。
- frame 不再附带 `logs` 窗口。未接入日志的旧游戏仍可只发送原有 frame；“最近操作”继续单独记录模型输入。

### result

游戏侧不需要知道内核是否已挂起或结束 Session，也不应查询内核的等待路由、等待登记回执或会话结束钩子。按同一 WebSocket 的消息顺序返回结果，然后在游戏到达可操作状态时直接推送 frame 即可：

```text
同一决策轮：result.status=hang → frame（可立即发送）
下一决策轮：result.status=end  → frame（可立即发送）
```

game mod 接住早于工具返回、同批发言结束或 Session 登记等待到达的画面。已挂起的 Session 直接恢复；未登记时保存提前唤醒，登记后消费。end 后的新画面保留为下一轮，在旧 Session 完成后入队，不会被重复处理 end 时丢弃。

只作为某个 `input` 的响应发送。

```json
{"type":"result","status":"hang","reason":"动画中","frame":{...}}
```

```json
{"type":"result","status":"end","reason":"move accepted"}
```

| 字段 | 必需 | 说明 |
| --- | --- | --- |
| type | 是 | 固定 `result` |
| status | 是 | `hang` / `end` / `reject` |
| reason | 否 | 给人/模型看的简短原因 |
| frame | 否 | 可附带最新画面 |

行为：

- `hang`：当前 job 挂起，保留上下文，等下一帧
- `end`：本轮结束，不保留上下文
- `reject`：操作没提交成功，本轮不结束，模型可以重试
- `input` 的默认结果等待时限为 20 秒。可在 `config/mods/game.json` 的对应游戏项中设置 `input_timeout`（秒）。超时后会说明动作是否生效未知，提示根据后续画面确认。
- 后续 frame 仍会触发/唤醒 job

### end（游戏主动结束）

```json
{"type":"end","reason":"game over"}
```

用于不是由某次 input 触发的结束，例如游戏内被击败。

明确获胜或失败时可附加 `outcome`（模型所控制角色视角）、`run_id` 和带时区的事件时间：

```json
{"type":"end","reason":"本局失败","outcome":"loss","run_id":"本局ID","timestamp":"2026-11-27T01:28:41+08:00"}
```

`outcome` 仅允许 `win` / `loss`。game 模组在关闭连接前通过现有记忆接口保存一条“何时、哪个游戏、赢了或输了”的中期事实笔记，供后续对话及记忆整理读取；不直接新增长期档案。同局同结果使用稳定笔记 ID 去重。时间缺失或无效时使用接收时间。没有明确 outcome 的旧消息仍正常结束，但不猜测胜负。普通 `result.status=end`、菜单、重开、主动关机、断线与错误均不记录输赢。手动调试接管不代表模型参赛，也不写角色胜负。

适配器应在整局胜负已确定时上报 outcome。单次操作成功、一次战斗获胜或一个决策轮结束都可以继续同一局游戏。

这是整段游戏连接的终止，与 `result.status=end` 的决策轮结束不同。game mod 会关闭连接、终止其绑定的旧 Root Session、清理等待路由与提前唤醒，再按需通知游戏结束。`silent=true` 只抑制通知，不跳过清理。

主动关机、切换游戏和 WebSocket 异常断开采用相同的清理入口。未完成请求返回关闭原因；旧连接的接收任务、画面、操作结果、恢复任务不会污染重连。旧 Session 的终止通过通用取消流程释放调度占位；开机工具当前调用方的执行链保留到回执，但旧连接的决策不能向新连接提交 input。重连后的可操作画面能发起新决策。

- 状态回 idle
- 如果有等待 input 的请求，按 end 结束
- 触发一个“游戏结束”通知 job

### error

```json
{"type":"error","message":"非法输入"}
```

- 如果正在等 input，按 end 结束当前决策轮，并将 `message` 返回给模型
- 如果没有等待请求，仅记录，不触发模型
- 不应导致连接崩溃

## 游戏侧容灾

模型输入不可信：

- 校验类型/范围/当前是否允许操作
- 同一指令重复发送要幂等或拒绝
- 限频，防无限循环
- 长时间无操作可结束本局
- 异常输入不能崩，返回 error
- 不要依赖模型一定看懂 `controls`
- 不要在一次输入里执行无法撤销的重操作

## 决策轮消息顺序

```text
mod → hello
mod → start
game → frame（可操作，awaiting_input=true）
mod → input
game → result end
game → frame（下一次可操作时开启新决策轮）
```

同一决策轮需要继续操作时，流程如下。

```text
game → frame（可操作，awaiting_input=true）
mod → input
game → result hang
game → frame（更新后可继续操作）
mod → input
game → result end
```

## 最小 Python 服务器

以下示例使用项目已有的 aiohttp。运行后可以通过上面的 demo 配置连接。若设置了 game.token，请给示例服务设置相同的 DEMO_GAME_TOKEN 环境变量。

```python
import os

from aiohttp import WSMsgType, web


async def handler(request):
    ws = web.WebSocketResponse()
    await ws.prepare(request)
    token = os.environ.get("DEMO_GAME_TOKEN", "")
    authenticated = False
    awaiting = False
    async for packet in ws:
        if packet.type != WSMsgType.TEXT:
            continue
        try:
            msg = packet.json()
        except ValueError:
            msg = None
        if not isinstance(msg, dict):
            await ws.send_json({"type": "error", "message": "需要 JSON 对象"})
            continue
        kind = msg.get("type")
        if kind == "hello" and msg.get("protocol") == 1 and msg.get("token", "") == token:
            authenticated = True
        elif not authenticated:
            await ws.send_json({"type": "error", "message": "握手失败"})
            break
        elif kind == "start":
            awaiting = True
            await ws.send_json({
                "type": "frame", "seq": 1,
                "text": "等待按下确认键",
                "controls": ['{"op":"confirm"}'],
                "awaiting_input": True,
            })
        elif kind == "input":
            if not awaiting or msg.get("input") != {"op": "confirm"}:
                await ws.send_json({"type": "result", "status": "reject", "reason": "当前只能确认一次"})
                continue
            awaiting = False
            await ws.send_json({"type": "result", "status": "end", "reason": "已确认"})
            await ws.send_json({"type": "end", "reason": "示例结束"})
            break
        elif kind == "stop":
            break
    await ws.close()
    return ws


if __name__ == "__main__":
    app = web.Application()
    app.router.add_get("/game", handler)
    web.run_app(app, host="127.0.0.1", port=9011)
```

## 联调检查表

1. 游戏先启动，监听配置里的端口
2. 模型 start 后，日志应出现 connecting
3. WebSocket 握手成功后，状态变 running，等待第一张可操作画面
4. 模型 item_use 能看到 text
5. 模型 input 后，游戏返回 result
6. result=hang 后，下一帧能唤醒原 job
7. result=end 后，本轮结束
8. 断开游戏，状态回 idle
9. 游戏返回非法输入错误，不应崩

## 输入示例

```json
{"input":{"op":"confirm"}}
```

游戏侧不要假设模型一定按上面的格式；这些只是建议 schema，仍要校验。

## 限制与前提

写实现前必须先知道这些：

1. **mod 不启动游戏进程**
   - 外部游戏由人先启动
   - 游戏监听 `config/mods/game.json` 里的 `url`
   - 连接失败时 `start` 会直接报错

2. **mod 不自动重连**
   - 连接断开后状态回 `idle`
   - 不会自动重新连接
   - 需要人重新 `item_use(..., {"op":"start", ...})`

3. **同一时间只有一个连接**
   - 连新游戏会先断开旧连接
   - 不支持的并发多游戏

4. **没有正式鉴权响应**
   - `token` 在 `hello` 里发送
   - 游戏侧可以拒绝，但没有标准 `auth_error`
   - 建议游戏侧直接发 `error` 并关闭连接

5. **没有应用层心跳约定**
   - 依赖 WebSocket 自身的 ping/pong
   - 需要长连接保活时，游戏侧自己处理

6. **文档只覆盖协议，不覆盖 mod 内部**
   - 这里没有 `wait_for_event`、job 队列、prompt 的实现
   - 改 mod 内部需要看代码，不是这份协议

7. **模型输入不可信**
   - 游戏侧必须自己校验、限频、防重复
   - 不能假设模型一定按建议格式输入
   - 不能因为一次异常输入崩掉游戏

8. **hang 后的 frame 建议只发增量**
   - 不要重复整屏
   - 减少 prompt 和上下文开销

9. **`end` 只表示本轮结束**
   - 不是关闭游戏进程
   - 下一轮需要操作时游戏再发 `frame`

## JSON Schema

协议 schema：

```text
mod/game/game_protocol.schema.json
```

用法：

```python
import json
import jsonschema

schema = json.load(open("mod/game/game_protocol.schema.json", encoding="utf-8"))
jsonschema.validate(message, schema)
```

也可以把 `$defs/frame`、`$defs/result` 单独拿出来校验。

schema 只校验消息结构，不校验游戏规则；游戏侧仍要自己做业务校验。


## start 的返回时机

`start` 等待 WebSocket 连接结果，不等待游戏第一帧：

```text
item_use(..., {"op":"start",...})
→ 最多等待 3 秒建立连接并发出 hello/start
→ 成功返回“游戏机连接成功：<游戏名> <|模型本轮会话不再需要操作游戏机…|>”
→ 失败或超时直接返回本次工具错误，不为连接失败新建 job
→ 已连接但没有可操作画面时保持连接，不拉起模型 Session
→ awaiting_input=true 的画面到来时触发新 job
```

模型看到 start 返回后，本轮不需要再操作游戏机。

## 模型专用括号

`<|...|>` 里的内容是给模型的系统状态：

- 角色看不到
- 角色不要念出来
- start / end / 失败 / 等待提示可以包
- 棋盘、游戏画面不要包

## result.status = reject

输入没有提交成功时返回：

```json
{"type":"result","status":"reject","reason":"这步不能走"}
```

- `reject` 不结束本轮
- 模型可以修正后重试，或结束本轮
- 只有 `end` 表示操作已提交、本轮结束

## 画面缓存

模型走完一步后，游戏会补发：

```json
{"type":"frame","awaiting_input":false,"text":"现在轮到红方（网页玩家）走棋。"}
```

这帧只更新缓存，不触发新 job，避免模型看到旧的黑方画面。

## 默认返回文案

`start` 立刻返回：

```text
游戏机正在连接：<游戏名> <|连接过程请勿操作，模型本轮会话不再需要操作游戏机，
游戏机会在新画面到来时自动发起新一轮回话，模型请自行决定是否结束本轮会话|>
```

`end`：

```text
操作提交成功 <|模型本轮会话不再需要操作游戏机，
游戏机会在新画面到来时自动发起新一轮回话，模型请自行决定是否结束本轮会话|>
```

`reject`：

```text
游戏返回操作失败，原因：<原因> <|操作已提交，模型在本轮回话中可以基于角色人设选择继续尝试或中止|>
```

`hang`：

```text
游戏还在处理，等下一帧。
```

## 游戏级思考预算

`config/mods/game.json` 的每个游戏可以单独设置：

```json
{"id":"demo","max_tokens":6000}
```

- 显式配置的预算随画面进入游戏 Session。
- 未配置时使用 `config/context.json` 的 game 场景预算。

## 测试范围

通用游戏机测试使用模拟的 WebSocket 后端，覆盖连接、推帧、取消、调试隔离和结果记录。具体游戏适配器的联调测试集中在 `tests/game_adapters/`，随适配器一起分发。
