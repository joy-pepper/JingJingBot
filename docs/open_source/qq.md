# QQ 开放平台接入

本指南适用于 QQ 开放平台的机器人应用。个人 QQ 账号使用 [NapCat 接入](napcat.md)。先完成 [本地快速开始](../../README.md)，确认网页聊天能正常使用。

1. 运行 `.\install.ps1 -With qq` 或 `bash install.sh --with qq` 安装官方 QQ SDK。登录 [QQ 开放平台](https://q.qq.com/#/app/bot)，创建机器人并取得 AppID 与 AppSecret。主体认证、开发体验账号及权限以开放平台控制台为准。
2. 在 `config/app.json` 填写 `qq.appid`，把 `"qq"` 加入 `channels.enabled`。在 `config/secrets.local.json` 填写 `qq.appsecret`。
3. 在开放平台控制台确认体验账号和使用场景已开通。群聊需要同时开启本机的 `qq.enable_group`。
4. 运行 `.\check.ps1 -Online` 或 `bash check.sh --online` 验证模型与已启用的官方 QQ 凭据。重启 World，再用体验账号发送一条消息。

AppID 和 `qq.allowed_openids` 中的 ID 使用字符串。聊天命令权限保存在当前角色的 `brain/relations/people.json`。具备 `help` 或 `all` 权限的用户可用 `%help` 查看自己的命令。QQ 的会话入口及消息限制见 [QQ 机器人文档](https://bot.q.qq.com/wiki/develop/api-v2/dev-prepare/getting-started.html)。
