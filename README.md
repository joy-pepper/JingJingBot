# JingJingBot

[![Python 3.9+](https://img.shields.io/badge/Python-3.9%2B-blue?logo=python)](#快速开始)
[![License: MIT](https://img.shields.io/badge/License-MIT-green)](LICENSE)
[![中文文档](https://img.shields.io/badge/Docs-%E4%B8%AD%E6%96%87-blue)](docs/open_source/README.md)
![鲸鲸今天没吃大米饭](https://img.shields.io/badge/鲸鲸-今天没吃大米饭-ff69b4)

<p align="center">
  <img src="image/avatar/proud.png" alt="鲸鲸" width="256">
</p>

JingJingBot 是一个可本地运行的 AI 角色引擎。角色拥有独立的人物卡、记忆和房间，可以在浏览器中聊天和进行语音对话。模组可以接入 QQ、直播和游戏，也可以注册新的工具、场景和聊天命令。引擎采用单线程的模式模拟角色的行为与注意力，以模仿人类的注意力切换、抢占、恢复的方式。

## 快速开始

首次安装准备 **uv** 或 **Python 3.9+（带 `venv` 和 `pip`）**，任选其一。已安装 uv 时，脚本会优先用它。找不到兼容的 Python 时，uv 会下载 Python 3.12 并创建项目环境。

Windows 用户可在 PowerShell 执行 `winget install --id astral-sh.uv -e`，安装后重新打开终端，用 `uv --version` 确认。其他系统的安装方式见 [uv 官方指南](https://docs.astral.sh/uv/getting-started/installation/)。

在项目根目录按下表操作。

| 步骤 | Windows PowerShell | Bash |
| --- | --- | --- |
| 安装依赖并生成本机配置 | `.\install.ps1` | `bash install.sh` |
| 启动 | `.\run-world.ps1` | `bash run-world.sh` |
| 查看状态和近期日志 | `.\status.ps1` | `bash status.sh` |
| 正常停止 | `.\stop.ps1` | `bash stop.sh` |

1. 执行安装命令。默认安装 Web 聊天需要的基础依赖，脚本会从 `config/` 下的模板生成缺失的配置。重复安装会保留已有配置，默认也不会清理额外安装的包。
2. 在 `config/secrets.local.json` 的 `llm.profiles.deepseek.api_key` 填入模型 API Key。配置模板默认选择 DeepSeek。其他模型的协议和参数见[模型配置指南](docs/open_source/model-api.md)。
3. 执行启动命令。在浏览器打开 `http://127.0.0.1:8787/?token=你的Web令牌`。启动日志中的「本机临时 Web Token」就是本次的令牌。也可以在 `config/secrets.local.json` 的 `web.token` 设置固定值。
4. 在聊天控制台发一条消息，等角色回复。模板默认开启本地 Web，QQ 和 NapCat 等外部渠道按需启用。

模型未回复时，先看终端或 `logs/world.log`。离线自检可运行 `.\check.ps1` 或 `bash check.sh`。验证模型凭据和连通性可运行 `.\check.ps1 -Online -ModelOnly` 或 `bash check.sh --online --model-only`。

## 安装可选功能

| 功能 | 安装选项 | 用途 |
| --- | --- | --- |
| 语音 `voice` | `-With voice` / `--with voice` | TTS、Avatar 播放、本机设备和语音对话 |
| 离线识别 `voice-local` | `-With voice-local` / `--with voice-local` | 语音功能与 Vosk，另需准备本地识别模型 |
| 向量记忆 `vectors` | `-With vectors` / `--with vectors` | SQLite 向量索引和本地嵌入模型，另需准备模型并启用配置 |
| 官方 QQ `qq` | `-With qq` / `--with qq` | QQ 开放平台 SDK。NapCat 可使用基础安装 |
| 直播 `live` | `-With live` / `--with live` | B 站弹幕的 Brotli 压缩包支持 |

可以同时安装多个功能，例如 `.\install.ps1 -With voice,vectors` 或 `bash install.sh --with voice --with vectors`。完整安装可用 `-AllFeatures` 或 `--all-features`。安装后按对应的功能指南启用配置。

有 uv 时也可用 `-Pip` 或 `--pip` 指定 pip。已安装的 Python 环境需要自定义依赖软件源时，可传 `-Mirror <地址>` 或 `--mirror <地址>`。启动、自检和停止命令直接使用安装好的项目环境。

## 定制角色

默认角色的数据保存在 `data/demo/`，首次启动会从 `config/persona.example/` 生成角色设定、聊天策略和行为偏好。仓库也提供了 [whale 的人物卡](characters/whale/brain/persona/persona.json)。可以把三个文件复制到自己的 `brain/persona/`，并在 `config/app.json` 设置 `paths.brain` 和 `paths.room`。不同角色使用各自的目录。[人物卡与提示词指南](docs/open_source/persona-prompts.md)

## 接入与扩展

- **QQ 聊天**支持官方机器人和基于 OneBot 11 的个人账号接入。[QQ 开放平台接入](docs/open_source/qq.md) · [NapCat 接入](docs/open_source/napcat.md)
- **语音对话**支持本机或浏览器麦克风、可打断播放和可选的本地语音识别。[语音对话指南](docs/open_source/voice-conversation.md)
- **远程控制台**可通过 SSH 反向隧道和 HTTPS 代理开放，支持绑定聊天身份的普通账号与管理员账号。[远程访问指南](docs/open_source/remote-chat.md)
- **游戏连接**通过 WebSocket 接收画面和外部事件，并发送角色的操作。[通用游戏连接协议](docs/open_source/game_protocol.md)

## 开发与贡献

从架构概览了解一条消息如何变成角色行动。开发模组时，可以从 `examples/mod_sample/` 的可运行示例开始，再按开发边界选择扩展入口。[架构概览](docs/open_source/architecture.md) · [Mod 与内核边界](docs/open_source/mod-boundaries.md) · [Mod 开发指南](docs/open_source/mod-development.md) · [开发路线图](docs/open_source/roadmap.md)

[完整文档索引](docs/open_source/README.md)

本地 Web 默认监听 `127.0.0.1`，远程入口默认关闭。API Key、Web Token 和渠道凭据保存在 `config/secrets.local.json`，请将该文件留在本机。

## 许可证

JingJingBot 发布的项目代码、文档、示例配置、人物卡和图片以 MIT 许可证发布。通过包管理器安装的依赖和独立接入的软件各自适用上游的许可证。[MIT 许可证](LICENSE)
