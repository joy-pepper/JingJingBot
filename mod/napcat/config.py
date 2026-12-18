"""配置归模组所有，凭据复用统一 secrets 文件。"""
from dataclasses import dataclass, field
from typing import List
from urllib.parse import urlsplit

from config import Config, ConfigError, DIRECTORY, load_secrets


def qq_number(value):
    """协议里的 QQ 号统一成十进制字符串，拒绝布尔值及路径字符。"""
    text = str(value) if type(value) in (str, int) else ""
    return text if text.isascii() and text.isdecimal() and 0 < len(text) <= 20 and int(text) > 0 else ""


@dataclass
class NapCatConfig:
    enabled: bool = False
    ws_url: str = "ws://127.0.0.1:3001/"
    self_id: str = ""
    token: str = ""
    enable_private: bool = True
    enable_group: bool = False
    group_requires_mention: bool = True
    allowed_users: List[str] = field(default_factory=list)
    allowed_groups: List[str] = field(default_factory=list)
    request_timeout: float = 15.0
    reconnect_seconds: float = 5.0
    media_timeout_seconds: float = 12.0
    max_images_per_message: int = 4
    quote_max_chars: int = 1200

    def validate(self):
        try:
            url = urlsplit(self.ws_url)
            valid = (url.scheme in ("ws", "wss") and url.hostname and url.port != 0
                     and not url.username and not url.password and not url.query and not url.fragment)
        except ValueError:
            valid = False
        if not valid:
            raise ConfigError("napcat.ws_url 必须是无凭据、无查询参数的 ws/wss 地址；token 放在 secrets.local.json")
        if self.enabled and not qq_number(self.self_id):
            raise ConfigError("启用 NapCat 时必须填写 config/mods/napcat.json 的 self_id（登录的 QQ 号）")
        if not 1 <= self.request_timeout <= 120 or not 0.1 <= self.reconnect_seconds <= 300:
            raise ConfigError("NapCat request_timeout 应为 1~120 秒，reconnect_seconds 应为 0.1~300 秒")
        if any(not qq_number(value) for value in self.allowed_users + self.allowed_groups):
            raise ConfigError("NapCat 白名单必须填写字符串形式的 QQ 号或群号")
        if "\r" in self.token or "\n" in self.token:
            raise ConfigError("napcat.access_token 不能包含换行")
        if (type(self.media_timeout_seconds) not in (int, float) or not 0 < self.media_timeout_seconds <= 60
                or type(self.max_images_per_message) is not int or not 1 <= self.max_images_per_message <= 20
                or type(self.quote_max_chars) is not int or not 100 <= self.quote_max_chars <= 4000):
            raise ConfigError("NapCat 媒体预算应为 0~60 秒（不含 0）、图片上限 1~20、引用字数 100~4000")


def load_config(path=None):
    cfg = Config(path or DIRECTORY / "mods" / "napcat.json")
    settings = NapCatConfig(
        enabled=cfg.get("enabled", False), ws_url=cfg.get("ws_url", "ws://127.0.0.1:3001/"),
        self_id=cfg.get("self_id", ""), token=load_secrets().get("napcat.access_token", ""),
        enable_private=cfg.get("enable_private", True), enable_group=cfg.get("enable_group", False),
        group_requires_mention=cfg.get("group_requires_mention", True),
        allowed_users=cfg.get("allowed_users", []), allowed_groups=cfg.get("allowed_groups", []),
        request_timeout=cfg.get("request_timeout", 15.0),
        reconnect_seconds=cfg.get("reconnect_seconds", 5.0),
        media_timeout_seconds=cfg.get("media_timeout_seconds", 12.0),
        max_images_per_message=cfg.get("max_images_per_message", 4),
        quote_max_chars=cfg.get("quote_max_chars", 1200),
    )
    settings.validate()
    return settings
