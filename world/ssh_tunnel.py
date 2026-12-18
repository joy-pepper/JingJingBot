"""随 World 生命周期维护的 SSH 反向转发。"""
import asyncio
import logging
import os
import re
import shutil
import subprocess
from pathlib import Path

from config import ConfigError, ROOT

log = logging.getLogger(__name__)


class ReverseTunnel:
    def __init__(self, command):
        self.command = command
        self.stopping = None
        self.task = None

    def start(self):
        # 配置在 asyncio.run 之前加载。Python 3.9 必须在运行中的事件循环里创建 Event。
        self.stopping = asyncio.Event()
        self.task = asyncio.create_task(self._run(), name="web-reverse-tunnel")

    async def close(self):
        if self.task is not None:
            self.stopping.set()
            await self.task

    async def _run(self):
        while not self.stopping.is_set():
            try:
                process = await asyncio.create_subprocess_exec(
                    *self.command, stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
                    creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
            except OSError as exc:
                log.warning("SSH 隧道无法启动：%s", exc)
            else:
                log.info("已启动 SSH 反向隧道进程")
                wait = asyncio.create_task(self._wait_for_exit(process))
                try:
                    # ssh 自己检测连接超时和断线，World 停止时主动终止进程。
                    stop = asyncio.create_task(self.stopping.wait())
                    try:
                        await asyncio.wait((wait, stop), return_when=asyncio.FIRST_COMPLETED)
                    finally:
                        stop.cancel()
                        await asyncio.gather(stop, return_exceptions=True)
                finally:
                    if process.returncode is None:
                        try:
                            process.terminate()
                        except ProcessLookupError:
                            pass
                        try:
                            await asyncio.wait_for(asyncio.shield(wait), timeout=3)
                        except asyncio.TimeoutError:
                            try:
                                process.kill()
                            except ProcessLookupError:
                                pass
                            await wait
                if not self.stopping.is_set():
                    log.warning("SSH 反向隧道已退出（%s），15 秒后重连", process.returncode)
            try:
                await asyncio.wait_for(self.stopping.wait(), timeout=15)
            except asyncio.TimeoutError:
                pass


    async def _wait_for_exit(self, process):
        # 持续读走 stderr，保留认证、主机密钥和转发失败的原始错误。
        while line := await process.stderr.readline():
            message = line.decode("utf-8", errors="replace").strip()
            if message:
                log.warning("SSH 客户端：%s", message)
        return await process.wait()


def load_tunnel(app, web_port):
    target = app.get("web.remote.ssh.host", "")
    if not target:
        return None
    if not isinstance(target, str) or not re.fullmatch(r"[a-zA-Z0-9_][a-zA-Z0-9_.-]*@[a-zA-Z0-9:][a-zA-Z0-9.:%_-]*", target):
        raise ConfigError("web.remote.ssh.host 必须使用 user@host 格式")
    ssh = None
    system_root = os.environ.get("SystemRoot") if os.name == "nt" else None
    if system_root:
        # Git Bash 的 PATH 会优先选中 MSYS 版 ssh，其命令行引号规则与 Windows Python 不同。
        native_ssh = Path(system_root) / "System32" / "OpenSSH" / "ssh.exe"
        if native_ssh.is_file():
            ssh = str(native_ssh)
    ssh = ssh or shutil.which("ssh")
    if not ssh:
        raise ConfigError("未找到 ssh 客户端，请安装 OpenSSH Client")

    def get_port(key, default):
        port = app.get("web.remote.ssh." + key, default)
        if type(port) is not int or not 1 <= port <= 65535:
            raise ConfigError(f"web.remote.ssh.{key} 必须是有效端口")
        return port

    def get_file(key, default=""):
        value = app.get("web.remote.ssh." + key, default)
        if not isinstance(value, str) or not value or '"' in value or ("\n" in value or "\r" in value):
            raise ConfigError(f"请设置 web.remote.ssh.{key}，路径可使用正斜杠")
        path = ROOT / Path(value).expanduser()
        if not path.is_file():
            raise ConfigError(f"web.remote.ssh.{key} 对应的文件不存在：{path}")
        return path

    ssh_port = get_port("port", 22)
    linux_port = get_port("listen_port", 18787)
    identity = get_file("identity_file")
    known_hosts = get_file("known_hosts_file", "~/.ssh/known_hosts")
    # 固定转发两端的回环地址，不读取用户 SSH 配置里的额外转发。
    command = [
        ssh, "-N", "-T", "-F", "none", "-p", str(ssh_port), "-i", str(identity),
        "-o", "BatchMode=yes", "-o", "IdentitiesOnly=yes",
        "-o", "StrictHostKeyChecking=yes",
        "-o", f'UserKnownHostsFile="{known_hosts.as_posix()}"',
        "-o", "ExitOnForwardFailure=yes", "-o", "ConnectTimeout=10",
        "-o", "ServerAliveInterval=30", "-o", "ServerAliveCountMax=3",
        "-R", f"127.0.0.1:{linux_port}:127.0.0.1:{web_port}", target,
    ]
    return ReverseTunnel(command)
