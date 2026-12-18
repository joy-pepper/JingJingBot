# 远程聊天控制台

远程聊天默认关闭。Windows 上的 World 仍负责模型、聊天和账号验证。启用后，World 会另外监听 `127.0.0.1:8788`。配置 SSH 后，World 启动时建立反向隧道，断线自动重连，关闭时回收 SSH 进程。Linux 跳板机只需要 SSH 和 HTTPS 反向代理。

## 1. 创建账号

在 Windows 仓库目录中运行以下命令，按提示输入密码。

```powershell
.\.venv\Scripts\python.exe -m tools.web_account set admin --admin
.\.venv\Scripts\python.exe -m tools.web_account set alice --user-id <内部身份ID>
```

`--user-id` 填写原版聊天控制台身份选择器对应的完整 ID。普通账号只能使用该身份发起私聊、查看该身份的私聊历史，并接收该远程回复线路的实时消息。拥有同一绑定身份的账号共用历史和回复线路。普通账号不能执行 `%` 聊天命令或打开调试面板。

管理员登录后使用原版聊天控制台，可以切换或手动输入任何身份与称呼，查看历史、轨迹、房间文件和状态，并按原来的命令规则使用所选身份。网页账号权限和聊天身份各自独立。 管理员每次打开控制台时优先使用账号配置的 `user_id`，省略时使用 `config/app.json` 的 `world.owner_id`。两处身份值都可以填写 `brain/relations/people.json` 中的完整 `user_id`。若要为单个管理员设置不同的默认身份，可在创建时同时传入 `--admin --user-id <内部身份ID>`，已有账号也可直接在 `web.remote_accounts` 对应条目下加入 `user_id`。远程入口只开放聊天控制台，其他页面仍从本机入口访问。

账号密码用 scrypt 哈希后存放在 Windows 的 `config/secrets.local.json`，浏览器登录会话有效期为八小时。重置密码可再次运行 `set`，删除账号用 `remove <账号>`。重启 World 后账号修改生效，现有网页登录会话会失效。本机 `web.token` 继续用于原来的入口。

网页只限制登录身份、历史查询和实时事件。所有人共用同一个 World，因此角色仍使用现有的共享记忆、提示词和工具。给账号授权时请按这一范围考虑。

## 2. 配置 Windows World

保留原有 `web` 配置，在 `config/app.json` 的 `web` 下添加 `remote`。

```json
{
  "enabled": true,
  "origin": "https://chat.example.com",
  "port": 8788,
  "ssh": {
    "host": "qqbot-tunnel@203.0.113.10",
    "port": 22,
    "identity_file": "C:/Users/YourName/.ssh/qqbot_tunnel",
    "known_hosts_file": "C:/Users/YourName/.ssh/known_hosts",
    "listen_port": 18787
  }
}
```

`origin` 必须和访客访问的 HTTPS 源相同，有非默认端口时一起填写。Windows `8788` 端口只监听回环。Windows 需要有可用的 OpenSSH Client，且运行 World 的账号必须能读到私钥和已经核对指纹的跳板机主机公钥。隧道在后台进行非交互式认证，带口令的私钥需提前加载到同一 Windows 账号可用的 SSH agent。留空 `ssh.host` 可以单独启动远程监听端口。

## 3. 配置 Linux 跳板机

为隧道创建专用 SSH 用户，例如 `qqbot-tunnel`，将 Windows 客户端公钥添加到该账号的 `authorized_keys`。在 SSH 服务端限制该账号只做指定回环端口的反向转发。将以下 `Match` 块放在合适的 SSH 服务端配置位置，验证配置后重载 sshd。

```text
Match User qqbot-tunnel
    AllowTcpForwarding remote
    PermitListen 127.0.0.1:18787
    GatewayPorts no
    AllowAgentForwarding no
    X11Forwarding no
    MaxSessions 0
```

让域名解析到 Linux 跳板机。在跳板机上使用 Caddy 时，可以将该站点代理到反向隧道的 Linux 端口。

```caddyfile
chat.example.com {
    reverse_proxy 127.0.0.1:18787
}
```

访客通过 HTTPS 地址打开登录页。对访客开放的是 HTTPS 入口，跳板机的 `18787` 只由代理访问。Windows 本机 Token 入口通常使用 `8787`，不要把这个端口接到反向代理。
