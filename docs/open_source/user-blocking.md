# 用户屏蔽与群跟进

用户屏蔽区别于免打扰：新消息直接丢弃，不产生聊天流水、自动群消息或记忆来源。状态存放于当前 brain/relations/people.json 的 blocked 布尔字段，按 aliases 解析后的内部用户 ID 匹配。旧历史不删除；只因被 @ 而登记的短 ID 不会自动获得权限。

模型工具统一为 set_user_blocked(who, blocked)，必须明确传布尔值 true（屏蔽）或 false（取消）；人工命令统一为 %set_user_blocked 昵称|#编号|内部ID on|off，需要 set_user_blocked 权限，all 拥有全部。昵称重复则拒绝猜测。旧的两套工具与命令已移除，不自动把旧权限升级为新权限。模型工具沿用现有工具执行能力，与人工命令权限为不同入口。

NapCat 的 %napcat 统一分派 status、help、block QQ号 on|off。入口需要 napcat 权限，设置屏蔽还检查 set_user_blocked；QQ 号先映射为 napcat:当前登录QQ:user:对方QQ，再解析 aliases，最终复用内核屏蔽命令。未绑定账号使用该渠道身份作为用户 ID；短 ID 由 IdBox 持久化分配。QQ 数字账号与官方机器人 OpenID 不按昵称自动合并。

NapCat、官方 QQ 渠道在下载、观察成员、命令日志和群日志前过滤；Web 输入、Scheduler 入队/缓冲和 Engine 批次处理进行通用过滤。屏蔽不会撤销已经发出的回复或清除正在运行会话此前已见的上下文。解除屏蔽不会补回丢弃消息。若唯一管理员被屏蔽，可人工修改 blocked=false 并重启。

群跟进仍使用低思考模式，单次生成预算默认 1000，可通过 `config/context.json.scenes.group_followup.generation_max_tokens` 调整。日志记录 finish、usage、正文长度和成功 action；预算超限、截断、空正文、JSON 错误和请求错误返回 failed，和模型主动 stop 分开。同一跟进最多连续三轮未继续；失败会按既有等待时间重试，第三轮明确记录结束，避免无限重试。

群跟进与正式会话复用核心人设组装：model.md、完整人物卡、core.md、行为及聊天策略，并调用群聊的动态模组提示入口获取自身账号和当前模式。实际请求仍不提供工具，最后的任务提示明确只输出决策 JSON，不执行台词或工具。房间清单、记忆整理指令及完整记忆库不加入该判断。

群聊上下文默认最多保留 12 条近期可见群消息及 2 条本群实际发送的角色发言，每条正文最多 320 字，可通过 `scenes.group_followup.prompt.group_chat/own_replies` 调整，详见 [上下文配置](context-configuration.md)。按时间合并排序，标明新消息/此前消息/角色已发送、消息 ID、是否真实 @ 角色，时间使用本地年月日时分秒。屏蔽用户不加入窗口，其他群的发言不混入；发言通过数据库按 say 类型先过滤再限量，避免大量输入挤掉角色上一句。输入沿用提示词更新时间、上下文起点和明确分隔。/prompts 页面新增群跟进预览；启用 save_prompts 后也记录该判断的实际模型输入。continue 后仍交给正式群聊任务重新组织完整执行上下文。
