# 本地向量记忆

长期档案仍以当前角色的 `brain/memory/long.db` 为准。SQLite 向量扩展 `sqlite-vec` 在独立 `brain/memory/vectors.db` 保存 ID、版本、正文摘要、模型标识和向量，不保存第二份记忆正文，也不导入聊天原始流水。删除辅助索引不会删除档案、修订或来源；下次运行会逐批补齐。

本地模型为 `BAAI/bge-small-zh-v1.5`，MIT 许可，FastEmbed 的 ONNX 版本约 90 MB、512 维、最多 512 输入 token。使用 CPUExecutionProvider，不依赖 PyTorch、GPU 或外部向量数据库服务。FastEmbed 为 Apache-2.0，sqlite-vec 为 MIT/Apache-2.0 双许可。模型支持中文，英文专名仍由关键词通道补充；它不是多语言聊天模型，也不负责生成或判断事实。

来源：[模型卡](https://huggingface.co/BAAI/bge-small-zh-v1.5)、[FastEmbed 模型注册与规格](https://github.com/qdrant/fastembed/blob/v0.7.4/fastembed/text/onnx_embedding.py)、[sqlite-vec Python 接口](https://alexgarcia.xyz/sqlite-vec/python.html)。

## 启用

在仓库根目录安装向量记忆依赖，再执行一次公开模型下载与验证：

```powershell
.\install.ps1 -With vectors
.\.venv\Scripts\python.exe -m world.memory_vectors prepare
```

准备命令只下载公开模型并编码固定测试句，不读取、上传或修改任何角色档案。缓存放在 `models/embeddings/`，多个角色可共享权重；每个角色的向量库独立。依赖固定 FastEmbed 0.7.4、huggingface-hub 0.36.0，兼容本项目 Python 3.9，采用普通 HTTPS 下载公开权重。

将 `config/memory_vectors.json` 中的 `enabled` 改为 `true`，再重启内核。运行入口启动 Memory 的独立后台服务，逐批回填已有档案。构造 World/Memory 不加载模型；不会创建 Session、占用 Scheduler 槽或触发真实 LLM 整理。运行时模型只加载本地缓存，不在聊天或关机时等待网络下载。未准备模型、扩展缺失、索引不可用或查询超时时，关键词检索继续可用，日志记录降级原因。

`config/memory_vectors.json`：

| 参数 | 默认 | 含义 |
| --- | --- | --- |
| enabled | false | 新安装模板默认关闭，改为 true 后重启可启用语义索引与召回 |
| model / dimensions | BAAI/bge-small-zh-v1.5 / 512 | 本地模型与实际维度，必须匹配 |
| cache_dir | models/embeddings | 相对仓库根目录的权重缓存，可填写绝对路径 |
| threads | 2 | ONNX CPU 线程数 |
| batch_size | 16 | 每批回填档案数与编码批大小 |
| poll_seconds | 30 | 无待处理档案或暂时失败后的检查间隔 |
| query_timeout_seconds | 3 | 语义查询等待上限，超时沿用关键词 |
| prompt_wait_seconds | 1 | 自动注入关联记忆的等待上限，独立于 recall，范围 0.05~1 秒 |
| min_similarity | 0.50 | 余弦相似度最低要求，非概率；可按实际效果调整 |
| max_query_chars | 500 | 查询文本上限，整理来源拼接后同样截取 |
| lexical_weight / semantic_weight | 1 / 1 | 两条召回通道的名次融合权重 |

这是辅助召回预算；输出条数、整理输入和生成预留仍由 `config/context.json`、`config/memory.json` 与工具现有上限控制。

## 接入位置

- 模型的 `recall` 工具改为异步混合召回，可输入关键词或简短自然语言；继续区分当前档案、中期记录和归档历史，最多显示原有条数。中期记录仍按关键词，不生成向量。群场景排除 private 内容，避免扩大的语义召回带出私聊档案。
- 小时、夜间来源整理增加语义候选；原关键词通道作为另一条候选来源，保留既有候选上限和事务校验。
- 旧档案复核只增加相关参考，仍按原轮换规则选择一个目标，并保留较新的匹配证据位置。保持 update/merge/archive/keep 操作限制，不允许仅凭语义相似新增、合并或归档。
- `Memory.recall()`、`long_candidates()` 等同步接口保留原关键词行为；异步调用用 `recall_async()`、`long_candidates_async()`、`review_references_async()`。`search_history` 的范围、游标与原文展开保持不变。普通长期记忆仍按重要度选择，提示词自动关联使用下述受预算约束的 Session 接口。

## 提示词自动关联与 Session/mod 接口

标准 `build_messages` 对长期记忆区块作内部标记，Engine 在下一次生成前异步检索、替换该区块，再统一生成提示词时间封套。只替换提示词，不把关联结果追加进 Session 历史；实际检索时间、事件时间和人物随结果展示，提示词可在 `prompts/memory/related.md` 人工调整。预览只显示普通档案，不主动加载向量模型或发起查询。

默认采用自动策略：开始、新的有效外部输入、抢占/挂起恢复时检查；同一轮工具调用不重复检索。同一查询、筛选、模型及档案版本集合未变化时可复用有效结果，并保留原检索时间。空结果在下一次新输入/恢复时可重新尝试，避免初次索引忙造成一直没有关联。输入时间用于识别事件，查询正文不重复编码时间封套，也不采用系统提示词、模型草稿或工具结果作为默认联想材料。

`config/context.json` 的 `prompt.related_memory` 默认 `limit=8,max_chars=160`，支持场景覆盖。关联项与普通项共用 `long_memory.limit`，不是在原名额外追加；人工 injected 不受这次替换影响。正文同时遵守普通长期记忆设置的更严格字数上限。`related_memory.limit=0` 关闭该场景关联。自动注入最多等待 1 秒；mod 可缩短等待，但不能通过会话参数提高上限。超时、检索未就绪或回调错误都沿用普通长期记忆。

mod 可在自己的 Session 工厂中一次配置：

```python
def memory_query(session, event):
    state = session.mod_state.get(NAME, {})
    return {
        "query": state.get("memory_hint") or event["input"],
        "people": ["爸爸"],  # 可选；填写档案中的确切人物身份或名称
    }

def create_session(world, job, scheduler, **kwargs):
    session = Session(job=job, scheduler=scheduler, **kwargs)
    session.configure_memory(mode="auto", query_builder=memory_query,
                             limit=4, timeout_seconds=0.5)
    return session
```

`session.configure_memory` 仅配置本 Session；再次调用会重置关联快照，不应每次生成都调用。参数：

| 参数 | 语义 |
| --- | --- |
| mode="auto" | 新输入/恢复时按需刷新 |
| mode="once" | 首次尝试后冻结；仍可手动请求刷新 |
| mode="manual" | 只有显式 request_memory_refresh 才检索，配置本身不发起查询 |
| mode="off" | 不自动关联，普通长期记忆与其他提示词继续更新 |
| query_builder | 快速同步回调 `(session, event)`；不得等待网络/模型或执行耗时工作 |
| limit | 0~100，仍被场景关联额度与长期档案总额度限制 |
| timeout_seconds | 0.01~1 秒，实际取全局预算与本值中更小的一个 |
| filters | 可选 people/start/end/public_only 筛选 |

回调接收只含简短输入材料的 event：`reason`（start/input/resume/manual）、`scene`、`conversation`、`user_id`、`input` 与至多三条 `recent_inputs`。可以从自己的 `session.mod_state` 获取局面、阶段或任务目标。返回字符串，或包含 `query` 和 people/start/end/public_only 的对象；不允许借此包含归档或放宽群会话的 private 筛选。回调只构造信息，检索由内核统一执行。显式输入的时间、筛选类型、回调输出与模式会校验，失败仅记录不含正文的错误类型并降级。

筛选仅用于关联召回，不改变普通长期记忆、人设和其他提示词的可见内容。回调须由受信任的 mod 提供快速、同步的数据拼装逻辑；一秒预算限制异步检索等待，不会强行中止回调中的任意 Python 计算。

mod 的工具或领域输入处理需要主动刷新时：

```python
if ctx.session is not None:
    ctx.session.request_memory_refresh()
```

它只登记请求，在下一次模型生成前执行，不打断正在运行的工具，不新建 Session，也不手动改历史/提示词。对 auto/once/manual 均有效，off 下不触发检索。每个子 Session 默认独立自动策略，可由自己的工厂配置；不自动继承父 Session 的结果或查询回调。

即使 once/manual 冻结，生成前仍核对档案版本、活跃状态与会话隐私，失效关联不会继续展示；冻结不影响 buff、直播状态、世界状态和普通提示词的恢复刷新。标准构建器默认接入；完全自定义的消息列表可以显式配置 Session 策略，让 Engine 添加受同一预算约束的管理区块，固定指令不改写。绕过通用执行链而自行调用 LLM 的 mod 不会被自动截获。

相关结果只是候选：未召回不代表不存在，相似不代表同一事实，归档不代表当前状态。整理模型仍阅读原文、来源和时间；原本“参考被预算裁剪时不得修改目标”的规则继续有效。

## 一致性与运行

扩展只在一个专用工作线程中加载、查询和写入。原档案库以只读附加数据库打开；先按状态、隐私、人物和时间筛选，再用 `vec_distance_cosine` 排序，避免先全库 top-k 后过滤造成漏召回。当前档案规模采用精确距离扫描，不引入 ANN 索引和服务进程。

向量必须同时匹配当前档案的 ID、版本、文本摘要和模型标识。更新或归档立即使旧版本失效；后台补齐前仍可由关键词找到新正文。生成向量后提交前、返回模型正文前再次核对当前版本，避免整理与查询交错时返回旧文。换模型名称、维度、FastEmbed 版本或预处理规则后自动回填，不混合不同向量空间。手工替换同名权重时应停止内核后删除辅助库，再重建。

索引忙时查询立即回退关键词，不积压工作。查询超时不会把工作线程强杀，也不会堆积后续查询；完成后恢复可用。World 先关闭后台任务和线程，再关闭原记忆库。索引失败不会影响原档案事务，后续轮询可继续补齐。

停止内核后可删除当前角色 `brain/memory/vectors.db` 及其 `-wal/-shm` 文件以重建；不要删除 `long.db`。完整备份仍遵循长期档案文档的数据库备份规则。权重缓存和辅助向量库均被 Git 忽略。

Python 扩展单独使用 Memory 时，在异步环境调用 `memory.start_search()`，关闭前先 `await memory.close_search()` 再 `memory.close()`；未启动服务时异步检索自然回退为关键词。

测试：

```powershell
.\.venv\Scripts\python.exe -m unittest discover -s tests -p test_memory_vectors.py
```

专项测试使用真实 SQLite 扩展与确定性向量，不联网、不下载权重、不读取真实角色记忆。真实模型效果通过准备和单独的公开合成句检索验证，不能把单个相似度当作所有场景的质量保证。

2026-12-05 验证：本机 SQLite 3.35.5 成功加载 sqlite-vec 0.1.9。真实模型在禁止 socket 连接的临时库中完成推理，证明运行路径可完全离线。4 条改写问题分别召回“连续追问偏好、下棋输赢、聊天口吻偏好、宠物归属”；4 条无关的天气、快递、服务器排错、晚餐问题未达到 0.50 阈值。连续追问的改写分数约 0.512，客服口吻约 0.618，故默认不用初拟的 0.65。这里只是小样本检查，实际档案仍需观察相关性并调整阈值。临时库 5 条初次建索引含模型加载约 0.56 秒，已加载后的单次查询约 3~5 毫秒；实际耗时取决于硬件与档案规模。
