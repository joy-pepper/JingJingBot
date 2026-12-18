"""安装基础依赖和所选功能，并补齐缺失的本机配置。"""

import argparse
import os
from pathlib import Path
import shutil
import subprocess
import sys


ROOT = Path(__file__).resolve().parents[1]
FEATURES = ("voice", "voice-local", "vectors", "qq", "live")
TEMPLATES = {
    "app.example.json": "app.json",
    "secrets.example.json": "secrets.local.json",
    "voice.example.json": "voice.json",
    "tts.example.json": "tts.json",
    "memory_vectors.example.json": "memory_vectors.json",
    "mods/game.example.json": "mods/game.json",
    "mods/live.example.json": "mods/live.json",
    "mods/napcat.example.json": "mods/napcat.json",
    "mods/newspaper.example.json": "mods/newspaper.json",
}


def initialize_config(config_dir):
    # 排他创建保护已有配置，即使安装脚本同时运行也不覆盖本机值。
    created = []
    for template, name in TEMPLATES.items():
        target = config_dir / name
        if target.exists():
            continue
        content = (config_dir / template).read_bytes()
        target.parent.mkdir(parents=True, exist_ok=True)
        try:
            with target.open("xb") as stream:
                stream.write(content)
        except FileExistsError:
            continue
        created.append(name)
    return created


def install_dependencies(features, mirror, use_pip):
    venv = ROOT / ".venv"
    python = venv / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
    uv = None if use_pip else shutil.which("uv")
    environment = dict(os.environ, UV_PROJECT_ENVIRONMENT=str(venv))
    if uv and not mirror:
        # 保留已有环境中的可选功能和用户自行安装的包。
        command = [uv, "sync", "--locked", "--inexact", "--no-dev"]
        if not python.is_file():
            command += ["--python", sys.executable]
        for feature in features:
            command += ["--extra", feature]
        print("使用 uv 同步依赖。", flush=True)
        subprocess.run(command, cwd=ROOT, env=environment, check=True)
        return

    requirements = ["-r", "requirements.txt"]
    for feature in features:
        requirements += ["-r", f"requirements-{feature}.txt"]

    if uv:
        # 镜像路径使用导出的锁定清单，允许从其他索引下载同一组版本。
        print("使用 uv 从指定软件源安装锁定依赖。", flush=True)
        if not python.is_file():
            subprocess.run([uv, "venv", "--python", sys.executable, str(venv)], cwd=ROOT, check=True)
        subprocess.run([uv, "pip", "install", "--python", str(python), "--default-index", mirror,
                        *requirements], cwd=ROOT, check=True)
        return

    print("使用 Python + pip 安装锁定依赖。", flush=True)
    if not python.is_file():
        subprocess.run([sys.executable, "-m", "venv", str(venv)], cwd=ROOT, check=True)
    subprocess.run([str(python), "-c", "import sys; sys.exit(sys.version_info < (3, 9))"],
                   cwd=ROOT, check=True)
    # uv 创建的环境可能未预装 pip，因此切换安装方式时按需补齐。
    has_pip = subprocess.run([str(python), "-c", "import pip"], cwd=ROOT,
                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL).returncode == 0
    if not has_pip:
        subprocess.run([str(python), "-m", "ensurepip"], cwd=ROOT, check=True)
    command = [str(python), "-m", "pip", "install", *requirements]
    if mirror:
        command += ["--index-url", mirror]
    subprocess.run(command, cwd=ROOT, check=True)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--mirror", help="可选的 Python 依赖软件源地址")
    parser.add_argument("--pip", action="store_true", help="使用已有 Python 和 pip 安装")
    parser.add_argument("--with", dest="features", action="append", choices=FEATURES, default=[],
                        help="附加功能，可重复指定")
    parser.add_argument("--all-features", action="store_true", help="安装全部可选依赖")
    parser.add_argument("--config-only", action="store_true", help="仅补齐缺失的本机配置")
    args = parser.parse_args(argv)
    if sys.version_info < (3, 9):
        print("请使用 Python 3.9 或更高版本。", file=sys.stderr)
        return 1

    try:
        if not args.config_only:
            selected = FEATURES if args.all_features else tuple(dict.fromkeys(args.features))
            install_dependencies(selected, args.mirror, args.pip)
        created = initialize_config(ROOT / "config")
    except subprocess.CalledProcessError as exc:
        print("环境准备失败。请检查上方的安装错误、Python 版本和软件源。", file=sys.stderr)
        return exc.returncode
    except OSError as exc:
        print(f"无法准备本机配置或虚拟环境：{exc}", file=sys.stderr)
        return 1

    for name in created:
        print(f"已创建 config/{name}")
    if not created:
        print("配置已齐全，保留现有文件。")
    print("在 config/secrets.local.json 填入所选模型的密钥，即可进行联网自检。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
