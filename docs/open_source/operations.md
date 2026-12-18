# 运行与排查

安装、启动、状态和停止命令见 [快速开始](../../README.md)。安装参数 `-ConfigOnly`（PowerShell）或 `--config-only`（Bash）只补齐缺失配置。通过 `-Mirror URL` 或 `--mirror URL` 可指定 pip 软件源。

- PowerShell 启动脚本默认在异常退出后重启，可加 `-Once` 单次启动。Bash 默认单次启动，可加 `--restart`。
- 临时只运行 World 和已配置的 Web 服务时，用 `.\run-world.ps1 -NoChannels` 或 `bash run-world.sh --no-channels`。
- 普通日志在 `logs/world.log`，交互轨迹在 `logs/trace.log`。需要完整工具参数时使用 `-Trace full`（PowerShell）或环境变量 `TRACE=full`（Bash）。
- Windows 登录自启用 `.\autostart.ps1` 配置，`-Status` 查看，`-Remove` 移除。

同一台机器运行两份实例时，每份使用独立的角色目录，分别设置 `world.lock_port` 和 `web.port`。锁端口默认是 `47831`。同时启用远程聊天的实例也需要不同的远程监听和反向转发端口。

报纸模组默认关闭。可以在 `config/mods/newspaper.json` 配置 `enabled`、`output_path`、`title` 和 `feeds`，然后重启。模组每天本地时间午夜提交前一天的报纸任务，午前启动也会补交，已投递的日期会跳过。输出路径相对于当前角色的房间目录，审核复用 World 的默认模型配置，包括接口类型及代理。用 `python -m mod.newspaper.service --dry` 可以预览。手动投递用 `python -m mod.newspaper.service`，执行前先停止内核，两者使用同一个 World 运行锁。

## 开发自检

安装依赖后，用项目虚拟环境的 Python 运行以下命令。联网自检使用填入的模型凭据，将发出一次真实模型请求。

```text
python -m unittest discover -s tests -p "test_*.py"
python -m tools.check --online --model-only
```
