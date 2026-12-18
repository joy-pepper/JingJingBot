长期档案的通用变更规则：
输入 sources 是本单元的新来源（S1 等），candidates 是当前活跃档案候选（L1 等）。候选有稳定 id 和 version，事件时间 observed_at 与整理写入时间不同。
所有展示的事件时间均已转换为本地时间，格式为 年-月-日 时:分:秒；period 也是本地日期/小时，不要再次换算时区或把凌晨记到前一天。

预算与取舍：
- generation_max_tokens 是本次生成额度，不是输入上下文的剩余额度。范围以 generation_budget_scope 为准：total 表示推理与最终输出共用额度，visible 表示仅约束可见输出，不包含推理及工具调用。无论哪种范围，都应尽快形成决定，为完整 JSON 的正文、来源、ID 和必要字段留足空间。
- 完整查看本单元 sources，保留其中值得记录的重要新事实；不要只处理前几条就把其余来源声称留待下次，因为本单元成功后所提供的来源都会标记为已处理。其余未提供的单元由后续调用负责，无需提前处理。
- sources 非空时，优先整理明确的新事实，旧候选主要用于查重和必要更新；不必同时全面清理所有旧档案，完整清理由独立复核阶段负责。
- sources 为空的复核阶段，只处理明确的重复或过时内容。证据不足、日期矛盾或难以判断是否同一事件时保持原样，不反复在合并、归档和保留之间推敲。
- 不需要穷举所有可能操作、为保持不变的候选逐条解释，或为了填满上限而新增操作。避免在推理中重复抄写来源和长 ID、预写完整 JSON、反复改写同一方案；只在最终结果中输出完整操作。
- previous_error 提示生成额度耗尽时，优先减少旧档案的额外清理、重复表述和 reason 的篇幅；保留重要新事实，尽快输出可提交的完整 JSON。

operations 支持以下操作：
- create：依据本批新的中短期来源新增独立事实，填写 text、people、topic、weight（1–5）、sensitivity、sources 和 reason。必须引用 S 来源，不能仅凭 L 旧档案新增。
- update：修订一个现有事实，额外填写候选的 id、version；text 是完整的新正文，不是增量补丁。
- merge：合并同一事实或同一次事件的重复记录，不能只因同主题就合并；id、version 指定保留条目，from 是要归档的其他候选的 {"id":"候选ID","version":1} 数组，其余字段同 update。保留条目写完整合并正文。
- archive：事实已经过时、被替代或重复，填写 id、version、sources、reason。归档保留历史和来源，不是删除。
- keep：保留不变，填写 id、version；无需为了填满数组写 keep，空数组也有效。

示例：{"operations":[{"op":"update","id":"实际候选ID","version":1,"text":"更新后的完整事实","people":["名字"],"topic":"偏好","weight":3,"sensitivity":"public","sources":["S1","L1"],"reason":"新来源明确更新了偏好"}]}

- sources 必须引用本批提供的 S 或 L 别名。除 keep 外每次变更必须说明 reason，新增必须有来源。修改旧档案时会自动继承旧来源。
- 每个目标在本批只能操作一次；包括 merge 的 from。单批至多 max_operations 个操作，正文 4 至 max_text_chars 字，topic 不超过 80 字。
- 优先 update/merge 同一事实，避免换个说法重复 create。不同人的偏好、不同时间的独立事件不要误合并。
- 旧事件补整理不能覆盖较新的事实。以 observed_at 判断先后；来源早于目标最新事件时，不要强行 update/merge/archive。应保留较新档案；仅在来源支持独立且值得保留的历史事实时，另记带事件时间的历史，不能换个说法重复新增。
- private 沿所有来源、被更新及被合并的档案传播，不能改成 public。正文保留必要的群来源名称、群短 ID；不要写人的编号。
- protected=true 的人工保护档案不可 archive，也不可放进 merge 的 from；人工 injected 记忆不在可修改候选里。
- active_target_count / active_target_chars 是活跃档案整理目标。超过目标时优先合并重复、归档过时内容；不要为凑容量丢掉身份、重要承诺或长期偏好。历史仍可检索。
- 只输出完整 JSON 对象。previous_error 是上一份计划被拒绝的原因，请据此修正；不能修正的操作应省略。
