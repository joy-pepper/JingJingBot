"""报纸模组的本机开关、房间投递位置和 RSS 清单。"""

from dataclasses import dataclass
from pathlib import PurePosixPath
from urllib.parse import urlsplit

from config import Config, ConfigError, DIRECTORY
from world.room import SAFE_NAME

PATH = DIRECTORY / "mods" / "newspaper.json"


@dataclass(frozen=True)
class NewspaperConfig:
    enabled: bool
    output_path: PurePosixPath
    title: str
    feeds: tuple


def load_config(path=None):
    source = Config(path or PATH)
    enabled = source.get("enabled", False)
    output = PurePosixPath(source.get("output_path", "报纸").strip().replace("\\", "/"))
    if (output.is_absolute() or not 1 <= len(output.parts) <= 4 or output.suffix.lower() == ".item"
            or any(part.startswith(".") or not SAFE_NAME.fullmatch(part) for part in output.parts)):
        raise ConfigError("newspaper.json 的 output_path 必须是房间内的相对文本文件路径")
    title = source.get("title", "日报").strip()
    if not title or len(title.splitlines()) != 1:
        raise ConfigError("newspaper.json 的 title 必须是非空单行文字")
    feeds = source.get("feeds", {})
    for name, url in feeds.items():
        if not name.strip() or not isinstance(url, str):
            raise ConfigError("newspaper.json 的 feeds 应为 RSS 名称到 URL 的对象")
        try:
            parsed = urlsplit(url)
            valid = parsed.scheme in ("http", "https") and parsed.hostname and not parsed.username and not parsed.password
        except ValueError:
            valid = False
        if not valid:
            raise ConfigError("newspaper.json 的 feeds 必须填写无凭据的 HTTP(S) URL")
    if enabled and not feeds:
        raise ConfigError("启用报纸时需要在 newspaper.json 的 feeds 填写 RSS 来源")
    return NewspaperConfig(enabled, output, title, tuple(feeds.items()))
