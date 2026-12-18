"""World 启动、状态和正常退出的共用入口。"""

import argparse
from collections import deque
import os
from pathlib import Path
import subprocess
import sys
import time


ROOT = Path(__file__).resolve().parents[1]


def _recorded_pid(root):
    try:
        pid = int((root / "data/world.pid").read_text(encoding="ascii"))
    except (FileNotFoundError, ValueError):
        return None
    return pid if pid > 0 else None


def running_pid(root):
    pid = _recorded_pid(root)
    if pid is None:
        return None
    if os.name == "nt":
        # 沿用 Windows 入口原来的 CIM 检查，避免把过期 PID 认成当前 World。
        result = subprocess.run([
            "powershell.exe", "-NoProfile", "-NonInteractive", "-Command",
            ". ./world-process.ps1; (Get-WorldProcess -Root (Get-Location).Path).ProcessId",
        ], cwd=root, capture_output=True, text=True, timeout=10, check=True)
        return pid if result.stdout.strip() == str(pid) else None

    proc = Path("/proc") / str(pid)
    try:
        argv = (proc / "cmdline").read_bytes().split(b"\0")
        cwd = (proc / "cwd").resolve(strict=True)
    except (FileNotFoundError, ProcessLookupError):
        return None
    if cwd == root and (b"-m", b"world.runtime") in zip(argv, argv[1:]):
        return pid
    return None


def stop(root):
    pid = running_pid(root)
    if pid is None:
        print("此目录没有运行中的 World。")
        return 0
    # World 在结束清理后移除运行记录。只发送与当前 PID 匹配的退出请求。
    (root / "data" / f"world.stop.{pid}").touch()
    deadline = time.monotonic() + 15
    while time.monotonic() < deadline:
        if _recorded_pid(root) != pid:
            print("World 已退出。")
            return 0
        time.sleep(0.25)
    if running_pid(root) != pid:
        print("World 已退出。")
        return 0
    print("停止请求已发送，World 尚未完成退出。", file=sys.stderr)
    return 1


def status(root, *, details=False):
    pid = running_pid(root)
    print(f"World 正在运行（PID {pid}）。" if pid else "此目录没有运行中的 World。", flush=True)
    if details:
        result = subprocess.run([sys.executable, "-m", "world.cli", "status"], cwd=root)
        if result.returncode:
            return result.returncode
    logfile = root / "logs/world.log"
    if logfile.is_file():
        with logfile.open(encoding="utf-8", errors="replace") as stream:
            tail = deque(stream, maxlen=12)
        print("最近日志：")
        sys.stdout.writelines(tail)
    return 0


def start(root, args):
    command = [sys.executable, "-u", "-m", "world.runtime", "--record-trace",
               "--trace", args.trace, "--reasoning-chars", str(args.reasoning_chars)]
    if args.no_channels:
        command.append("--no-channels")
    attempt = 0
    while True:
        attempt += 1
        result = subprocess.run(command, cwd=root)
        if not args.restart or result.returncode in (0, 2, 3, 130) or result.returncode < 0:
            return result.returncode
        delay = min(attempt * 5, 60)
        print(f"World 退出码 {result.returncode}，{delay} 秒后重启。", flush=True)
        time.sleep(delay)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    launcher = commands.add_parser("start", help="前台启动 World")
    mode = launcher.add_mutually_exclusive_group()
    mode.add_argument("--restart", action="store_true", help="异常退出后重启")
    mode.add_argument("--once", dest="restart", action="store_false", help="只启动一次")
    launcher.set_defaults(restart=False)
    launcher.add_argument("--trace", choices=("all", "full", "tools", "off"), default="all")
    launcher.add_argument("--reasoning-chars", type=int, default=0)
    launcher.add_argument("--no-channels", action="store_true")
    commands.add_parser("status", help="显示本机实例和最近日志").add_argument("--details", action="store_true")
    commands.add_parser("stop", help="请求 World 正常退出")
    args = parser.parse_args(argv)
    try:
        if args.command == "start":
            return start(ROOT, args)
        if args.command == "status":
            return status(ROOT, details=args.details)
        return stop(ROOT)
    except KeyboardInterrupt:
        return 130
    except (OSError, subprocess.SubprocessError) as exc:
        print(f"World 运维操作失败：{exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
