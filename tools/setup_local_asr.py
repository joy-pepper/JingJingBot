"""下载官方 Vosk 小型中文模型；依赖另用 requirements-voice-local.txt 安装。"""
import argparse
from pathlib import Path
import shutil
import tempfile
import urllib.request
import zipfile

ROOT = Path(__file__).resolve().parent.parent
URL = "https://alphacephei.com/vosk/models/vosk-model-small-cn-0.22.zip"
NAME = "vosk-model-small-cn-0.22"


def install(destination):
    destination = Path(destination).resolve()
    if destination.exists():
        if (destination / "am" / "final.mdl").is_file() and (destination / "conf" / "model.conf").is_file():
            print("Vosk 中文模型已就绪：", destination)
            return
        raise ValueError("目标目录已存在但模型不完整，请另选目录或先人工清理")
    destination.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="vosk-download-", dir=destination.parent) as temp:
        temp = Path(temp)
        archive = temp / "model.zip"
        print("正在下载官方小型中文模型（约 42MB）……", flush=True)
        with urllib.request.urlopen(URL, timeout=60) as source, archive.open("wb") as output:
            shutil.copyfileobj(source, output)
        with zipfile.ZipFile(archive) as model:
            # 解压前逐项验证，拒绝越界路径、符号链接和异常尺寸。
            total = 0
            for member in model.infolist():
                target = (temp / member.filename).resolve()
                if temp not in target.parents or (member.external_attr >> 16) & 0o170000 == 0o120000:
                    raise ValueError("模型压缩包包含不安全的路径")
                total += member.file_size
                if total > 512 * 1024 * 1024:
                    raise ValueError("模型解压尺寸超过预期上限")
            model.extractall(temp)
        source = temp / NAME
        if not (source / "am" / "final.mdl").is_file() or not (source / "conf" / "model.conf").is_file():
            raise ValueError("下载的模型结构不完整")
        # 同一模型目录内原子改名，不覆盖既有模型。
        source.rename(destination)
    print("Vosk 中文模型已就绪：", destination)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--model-dir", default=str(ROOT / "models" / "asr" / NAME))
    install(parser.parse_args().model_dir)
