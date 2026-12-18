"""从 uv.lock 重新生成 pip 安装使用的依赖清单。"""

import subprocess

from tools.bootstrap import FEATURES, ROOT


def main():
    export = ["uv", "export", "--locked", "--no-dev", "--no-emit-project", "--no-hashes",
              "--no-annotate", "--no-header", "--format", "requirements.txt"]
    for feature in (None, *FEATURES):
        command = export if feature is None else [*export, "--extra", feature]
        result = subprocess.run(command, cwd=ROOT, check=True, capture_output=True,
                                text=True, encoding="utf-8")
        name = "requirements.txt" if feature is None else f"requirements-{feature}.txt"
        header = "# Generated from uv.lock by python -m tools.export_requirements.\n"
        (ROOT / name).write_bytes((header + result.stdout).encode("utf-8"))


if __name__ == "__main__":
    main()
