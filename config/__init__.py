"""读取 QQBot 的 JSON 配置。"""
import json
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DIRECTORY = ROOT / "config"


class ConfigError(ValueError):
    pass


class Config:
    """按字段读取 JSON，报错只包含文件名和字段路径。"""

    def __init__(self, path):
        self.path = Path(path)
        try:
            self.data = json.loads(self.path.read_text(encoding="utf-8-sig"))
        except FileNotFoundError:
            self.data = {}
        except json.JSONDecodeError as exc:
            raise ConfigError(f"{self.path.name} 第 {exc.lineno} 行不是有效的 JSON") from None
        except (OSError, UnicodeError):
            raise ConfigError(f"无法读取 {self.path.name}") from None
        if not isinstance(self.data, dict):
            raise ConfigError(f"{self.path.name} 必须是 JSON 对象")

    def get(self, field, default=""):
        value = self.data
        for part in field.split("."):
            if not isinstance(value, dict):
                raise ConfigError(f"{self.path.name} 中 {field} 的上级必须是 JSON 对象")
            if part not in value:
                return default
            value = value[part]
        expected = type(default)
        valid = type(value) is expected
        if expected is float:
            valid = type(value) in (int, float)
        if expected is list:
            valid = valid and all(isinstance(item, str) for item in value)
        if not valid:
            raise ConfigError(f"{self.path.name} 中 {field} 类型错误，应为 {expected.__name__}")
        return value


def load_app(path=None):
    if path is not None and not Path(path).is_file():
        raise ConfigError(f"找不到指定的配置文件 {Path(path).name}")
    return Config(DIRECTORY / "app.json" if path is None else path)


def load_secrets():
    return Config(DIRECTORY / "secrets.local.json")
