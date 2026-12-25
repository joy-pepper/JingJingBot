# 独立语音对话

语音对话使用内核的语音输入、播放和中断服务。默认在 Avatar 页面播放，也可配置本机扬声器。对话与其他任务之间的调度见 [通用协作抢占与恢复](session-preemption.md)。

同日用户补充允许：可选本地 Vosk、按住说话、可绑定键盘快捷键和转写不准确提示。改动限定在核心语音输入、识别适配器、语音页面及提示词；不修改 Scheduler 优先级，不增加模组特判。全局快捷键目前通过 Windows API 查询绑定键，仅在活动通话期间运行。

## 1. 启用顺序

1. 停止正在运行的 World，在仓库根目录安装新依赖（完整 PowerShell 命令见下方）。
2. 在 `config/secrets.local.json` 配置 ASR 凭据，确认已开通对应的流式语音识别资源。TTS 继续使用原配置。
3. 重启 World，打开原来的聊天控制台，点击「语音对话」。本机 token 和远程管理员登录继续有效。
4. 默认输出为 avatar：打开或刷新原 `/avatar` 页面，点击「启用声音」，保持页面连接。先在语音页点击「测试播放」。
5. 在语音页选择 people 身份、麦克风来源和设备，点击「开始通话」。云端授权检查或本地模型准备完成后才打开麦克风。默认「按住说话」，按住 F8 或页面按钮讲话，松开提交；也可切换「自动监听」使用静音断句。
6. 点击「结束通话」关闭设备并清理 Session。仅关闭浏览器收音页也会停止该浏览器通话；本机收音不依赖控制页持续打开。

```powershell
.\install.ps1 -With voice
.\run-world.ps1
```

现有 API Key 已在用户开通服务后通过火山 ASR 握手和固定合成短句识别验证。本地 Vosk 也已用同一短句验证。真实环境麦克风和游戏中的全局快捷键体验仍需现场验证；启动识别准备失败时会返回原因，不会继续打开麦克风。

## 2. 身份、输入与输出

语音绑定 `people.json` 的 `user_id`，默认取 `config/voice.json.user_id`，为空时取通用 `relations.owner`。它拥有独立 Dialogue Root Session 和历史，不通过 QQ/网页文字消息入口，也不自动把转写发进文字会话。

| 配置 | 选项 | 含义 |
| --- | --- | --- |
| `input.backend` | `native`（默认） | 运行内核的电脑直接采集麦克风，控制页关闭后仍可通话 |
| `input.backend` | `browser` | 当前浏览器采集，AudioWorklet 转为 16kHz 单声道 PCM16，通过 WebSocket 上送 |
| `playback.backend` | `avatar`（默认） | 内核发播放/停止命令，avatar 页面执行并报告位置，保留气泡和表情 |
| `playback.backend` | `speaker` | 内核直接打开所选本机输出设备，avatar 如已打开仍可显示文字和表情 |

本机设备始终指运行内核的主机。远程浏览器要听到声音应选择 avatar，并在远程浏览器打开 avatar；选择 speaker 会让内核所在电脑出声。浏览器麦克风需要 HTTPS 或 localhost，裸公网 HTTP IP 无法直接获取麦克风。

当前仅支持一个活动通话、一个浏览器收音连接。设置只能在停止通话后修改。多个 avatar 页面只有首个连接是主播放器，其余只显示画面；主播放器断开会终止当前发言并提升后续连接，旧音频不会重播。

浏览器启动收音允许 45 秒授权宽限；自动监听或正在按住讲话时，连续 5 秒没有音频帧会停止通话并报告设备/连接问题。静音和等待按键期间不按缺帧误判故障。

### 按住说话和快捷键

页面新增「收音模式」「说话快捷键」「快捷键范围」。停止通话后点击快捷键按钮，再按想绑定的键；支持 F1–F24、字母、数字、空格及 Ctrl/Alt/Shift/Win 组合，默认 F8。设置和设备选择一并保存。

- **当前页面**：网页获得焦点时有效。支持本机麦克风和浏览器麦克风。按键重复事件不重复开始，输入框/选择框编辑时不截获快捷键。页面失焦、隐藏、指针取消或断线会取消未提交片段。
- **本机全局**：适用于 Windows 内核主机的本机麦克风。切到游戏后仍可按键；仅查询绑定键状态，不屏蔽游戏接收该键。远程网页选择此项时，实际监听的是内核主机键盘，不是远程电脑键盘。Linux 和浏览器麦克风请选择页面范围。
- 也可按住页面「按住说话」按钮，鼠标/触屏均支持。按下立即打断回复，正常松开提交；空按、纯静音、取消不调用模型。按住期间允许静音停顿，不提前提交。超过 `vad.max_seconds` 自动取消本段并关闭收音开关，松键后可重试。
- 未按键采样在缓冲/VAD/识别前丢弃；浏览器端也停止向内核发送这些片段。麦克风设备可能保持打开以降低延迟，所以系统使用指示可能继续亮着。
- 浏览器控制消息和音频共用 WebSocket，松键先提交 worklet 剩余音频再发送结束。每段有独立票据，旧采样、旧松键和旧连接取消不能作用到下一段。

本机入口需要现有 Web token；远程入口仅管理员可以管理身份、麦克风、输出设备和 avatar。普通远程聊天账号仍不能进入这些页面或操作语音接口。本版不是向所有普通账号开放的私有语音房间。

## 3. 配置与凭据

`config/voice.json` 保存可公开的参数，凭据只放在 `config/secrets.local.json`，参考 `config/secrets.example.json`：

```json
{
  "voice": {
    "asr": {
      "appid": "识别服务的应用ID",
      "token": "识别服务访问令牌",
      "api_key": ""
    }
  }
}
```

支持新版 `voice.asr.api_key`，或 `appid`/`token` 组合。同组中 API key 优先；整组 ASR 凭据都为空时才兼容取 `tts` 凭据，不混用两个应用的凭据。TTS 能用不代表识别资源已授权。请在本机填写，不要把凭据发到聊天中。更换授权形式时清空旧的 `voice.asr.api_key`，避免它覆盖 appid/token。

| 参数 | 默认值 / 作用 |
| --- | --- |
| `enabled` | `true`，允许手动开始通话，不表示开机自动录音 |
| `user_id` | 空，默认使用通用 owner 身份 |
| `input.device` / `playback.device` | `null` 使用系统默认，可选设备编号或名称 |
| `input.sample_rate` | 固定 16000 Hz |
| `input.mode` | `push_to_talk`；`auto` 为原自动监听 |
| `input.hotkey` / `hotkey_scope` | `F8` / `page`；`global` 为 Windows 本机全局 |
| `asr.provider` / `model_path` | `volc` 或 `vosk`；本地模型目录 |
| `playback.start_timeout` | 8 秒内须开始播放 |
| `playback.progress_timeout` | 5 秒未收到播放反馈即失败 |
| `playback.stop_timeout` | 最多等待 1 秒停止反馈，超时返回停止点未确认 |
| `vad.start_ms` / `end_ms` | 240 / 700 毫秒；确认讲话和结束静音时长 |
| `vad.preroll_ms` / `min_ms` | 300 / 300 毫秒；前滚音频与最小有效人声 |
| `vad.mode` / `min_rms` | 2 / 180；VAD 严格程度与 PCM16 音量门限 |
| `vad.max_seconds` | 单段最长 30 秒 |
| `asr.timeout` | 20 秒未收到识别进展即失败 |
| `dialogue.idle_seconds` | 最后一次处理后空闲 900 秒结束通话 |
| `context.json: scenes.dialogue.max_rounds / generation_max_tokens` | 每次回复最多 6 轮、每次生成 1600 tokens；已从 voice.json 迁出 |

ASR 默认使用豆包双向流式接口 `wss://openspeech.bytedance.com/api/v3/sauc/bigmodel_async`，识别 2.0 按时长资源 `volc.seedasr.sauc.duration`。已有 1.0 授权时按账户资源修改为 `volc.bigasr.sauc.duration`，不要仅凭 HTTP 403 自动降级。官方说明：[双向流式 ASR](https://docs.volcengine.com/docs/doubao-voice/bidirectional-streaming-automatic-speech-recognition-websocket?lang=en)、[接入须知](https://docs.volcengine.com/docs/doubao-voice/access-must-read-1-1?lang=en)。

Windows 本机使用 PortAudio（sounddevice）；Linux 如缺少原生音频库还需安装发行版提供的 PortAudio、libsndfile，并确保运行用户可以访问声音设备。

### 可选本地 Vosk

在仓库根目录执行一次：

```powershell
.\install.ps1 -With voice-local
.\.venv\Scripts\python.exe tools/setup_local_asr.py
```

安装脚本从官方站点下载约 42MB 的 `vosk-model-small-cn-0.22`（Apache 2.0）至 `models/asr/`，模型目录已忽略版本控制，不会随仓库提交。已有模型时不会重复下载或覆盖。模型路径可在 `asr.model_path` 修改；支持 Windows/Linux，使用 CPU，模型共享加载，每段解码状态独立。依赖只在选择本地识别时需要，缺少依赖或模型会在打开麦克风前明确失败。

页面选择「本地 Vosk（离线）」并保存即可。识别过程不读取火山凭据或访问云端；LLM 与 TTS 仍使用原有服务。当前按通话选择识别后端，不自动混用两种识别结果。官方资料：[模型列表](https://alphacephei.com/vosk/models)、[Vosk API](https://github.com/alphacep/vosk-api)。


## 4. 中断、恢复和任务交接

确认人声开始后立即请求停止当前发言，不必等待识别完整文本。无运行中任务时启动独立对话 Session；有任务时使用声明优先级 -1 请求通用抢占，到安全检查点让出。普通任务不会通过老化进入负优先级。

对话内再次讲话触发 `Session.interrupt_turn()`：取消当前 LLM 请求或合成/播放步骤、保留已生成上下文，当前普通工具已经提交的外部效果仍保留，剩余旧工具补齐「未执行」结果。计时等待和事件等待也可被本轮中断唤醒，但不伪造原领域事件结果。没有新输入时回到监听；Root Session、people 身份和历史继续保留。

普通工具只能在检查点让出，无法安全撤回已提交的操作。对话如果调用 `hang` / `system_wait` / `wait_for_event`，挂起后释放执行槽，原任务可以先恢复；下一句讲话重新唤醒对话，不额外引入常驻阻塞层。

输入开始时记录关联的最近活动任务，语音原话在识别完成后交回，实际发言结果在本轮结束时交回，不等到通话挂断。交接使用通用 `send_to_session()` 收件箱，不解除原任务自己的事件等待。若目标已结束则不强行恢复；原任务收到新信息后结合游戏/领域最新状态判断。

对话提示词明确说明最终转写也可能不准确，允许上下文无法消解的明显歧义按没听清处理、简短追问。交回原任务的转写同样带「自动转写，可能有误」及识别后端，避免把转写包装成已经确认的指令。

提示词每轮及挂起恢复时刷新，历史上下文连续保留。输入开始、识别完成、工具执行、播放结算、中断和恢复各带时间戳。独立语音提示词位于 `prompts/scenes/dialogue.md`。

所有场景通过共享 SpeechService 播出的语音，在播放结算时写入 `brain/memory/chat.db` 的 `speech_log`，包含稳定发言 ID、顺序号、来源 Session/场景、请求与结算时间、实际播出文字和中断处词语。完整已播文字不受短期流水的正文长度限制；未播放文字不伪装成已经说过，零播放失败不记为发言。任务取消后的已播部分同样结算记录。工具侧不再重复写一份 say 流水。

对话 Session 注册通用 `input_sources`，在模型请求和工具检查点按顺序补读其他场景的实际发言。自己的 speak_out 工具回执已包含该发言 ID 时不重复插入。首次可补最近窗口，之后由每个通话保存播放顺序游标；不会因为新发言自动额外发起一轮回复或解除用户语音等待。升级时会从最近三个短期流水文件补录旧的实际发言，标注旧正文可能已截断。仅同步角色发言不等于同步其他 Session 的全部工具轨迹。

## 4.1 会话上下文滑动

`config/context.json` 统一控制经过 Engine 执行的 Session，在每次模型请求前检查输入空间。下表字段位于 `defaults`，可由 `scenes.dialogue` 等场景逐字段覆盖；完整配置及热重载见 [上下文配置](context-configuration.md)。

| 配置 | 默认值 | 含义 |
| --- | ---: | --- |
| `window_tokens` | 64000 | 本地使用的上下文窗口预算，应按实际使用模型调整 |
| `reserve_tokens` | 2048 | 除本次 `max_tokens` 外额外预留的空间 |
| `trim_target_ratio` | 0.75 | 触发滑动后优先回落到输入预算的比例，减少频繁的小幅裁剪 |
| `max_history_messages` | 160 | 模型请求前历史消息数量上限 |
| `speech_history_limit` | 80 | 对话每次补读最近实际发言的窗口，较早记录仍保存在 SQLite |

估计包含动态提示词、工具定义与历史，使用保守 UTF-8 字节估计，不是供应商精确 tokenizer。实际输入预算为 window_tokens 减本次生成额度再减 reserve_tokens。达到额度或消息数上限时，从较早历史向后滑动，不拆开 assistant 的工具调用与对应的全部工具结果；保留最新用户输入、最近的完整交互和上下文起点。滑动通知注明时间和累计省略消息数，提醒模型需要时重新查历史。

Session 自己修改自己的 messages 和裁剪计数，Engine 只在安全检查点调用。动态提示词继续刷新，不作为普通历史消息被删除。若最新输入、固定提示词或最近完整工具组本身过大，返回明确的上下文预算错误，不继续发送已知超预算的请求。滑动不会删除原聊天或实际发言数据库，不额外调用模型生成摘要。对话输入与完整语音的磁盘记录仍会增长，本功能限制的是模型上下文。

## 5. speak_out 的播放结果

发言经过内核的单一队列。avatar 只执行当前 speech_id 对应命令，报告 started/progress/completed/stopped/failed；内核验证主连接和 ID、约束进度、决定下一条和最终结果。扬声器模式通过本机设备时钟与缓冲延迟估计已输出位置。网页回报是设备观测，并不把调度顺序或完成判定交给网页。

Avatar 建立连接后会用同一个未静音的 audio 元素尝试播放 40ms 本地静音 PCM，并向内核发送 `ready` 状态。支持自动播放的 OBS 浏览器源可以直接就绪，浏览器拒绝播放时点击页面即可重试。只有已就绪的播放器参与主播放器选择。未就绪或无连接时跳过 TTS；合成期间最后一个可用播放器失效时取消合成，有其他可用播放器则继续。扬声器模式在合成前检查所选设备的输出能力。角色 Session 的动态提示词会反映音频接收器不可用，下一次生成时自动刷新。

工具返回 `status`（completed/interrupted/failed）、`backend`、`playback_seconds`、`blocked_seconds`、`duration_seconds`、`played_text`、`current_word`、`unplayed_text`、`precision`、`reason`、创建及结算时间。无 avatar、自动播放被拒、连接断开、反馈超时均返回失败原因，不以估算 sleep 声称播放成功。

Edge TTS 使用 WordBoundary，豆包 TTS 使用返回的时间戳/字幕。服务时间轴与音频位置共同估计播放到了哪个字词；数字读法等无法与原文本可靠对应时降级为音频秒数，不猜已播字词。即使有时间轴，仍是设备输出估计，无法证明人耳已经听到。停止反馈超时会明确说明只知道最后观测位置。历史记忆只记录可确定已播放的文字，未播内容不当成说过。

本机麦克风有播放参考相关性过滤，减少角色自己声音再次触发识别，但它不是完整声学回声消除。外放环境建议浏览器收音（启用 echoCancellation）或耳机，实际双讲仍需现场验证；可在页面静音麦克风并保留通话。

## 6. 文件、接口与验证边界

- `world/voice.py`：通话生命周期与独立 Session；`world/asr.py`：识别协议。
- `world/local_asr.py`：可选 Vosk、CPU 工作队列及模型生命周期；`world/voice_hotkey.py`：绑定格式与 Windows 全局按键。
- `world/speech.py`：发言队列、播放结算与打断；`world/audio_io.py`：设备和 VAD。
- `world/voice_web.py`、`world/web/voice.html`、`world/web/voice.js`：控制和浏览器收音；`world/web/avatar.html`：薄播放器。
- `GET /api/voice/status`、`POST /api/voice/action`、`WS /api/voice/microphone?call=...`、`WS /api/speech/player` 使用现有鉴权。
- 通话事件与最终转写写入 `brain/voice/<call_id>.jsonl`，已从版本控制忽略；不保存麦克风原始音频。TTS 临时音频继续沿用每十分钟清理超过十分钟文件的机制。
- 自动测试使用合成 PCM、模拟 ASR/播放器和本机临时 WebSocket，覆盖抢占、持续上下文、等待打断、迟到连接、启停竞态与权限；不会启动真实麦克风或调用付费服务。

已额外验证真实 TTS 合成、火山和本地 Vosk 对固定合成短句的识别、avatar 静音音频完整播放与完成回报、本机设备 0.2 秒静音播放，以及隔离页面的快捷键绑定和按住提交。真实环境仍需检查麦克风灵敏度、回声、游戏中的全局按键和中断体验。
