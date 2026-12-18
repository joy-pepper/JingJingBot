"""QQ 渠道自己的凭据、消息格式和访问配置。"""
from dataclasses import dataclass, field
from pathlib import Path
from typing import List, Optional

from config import load_app, load_secrets


@dataclass
class QQConfig:
    appid: str = ""
    appsecret: str = ""
    sandbox: bool = False
    max_chunks: int = 4
    chunk_chars: int = 1000
    markdown: bool = False
    typing: bool = False
    enable_group: bool = False
    allowed_openids: List[str] = field(default_factory=list)

    def problems(self) -> List[str]:
        out = []
        if not self.appid:
            out.append("缺少 app.json 中的 qq.appid（QQ 开放平台 → 开发设置）")
        elif not self.appid.isdigit():
            out.append("qq.appid 应该是一串数字，请检查是否复制错了")
        if not self.appsecret:
            out.append("缺少 secrets.local.json 中的 qq.appsecret（QQ 开放平台 → 开发设置）")
        elif len(self.appsecret) < 16:
            out.append("qq.appsecret 看起来太短，请确认完整复制")
        if not 1 <= self.max_chunks <= 4:
            out.append("qq.max_chunks 必须在 1~4 之间")
        if not 200 <= self.chunk_chars <= 4000:
            out.append("qq.chunk_chars 建议在 200~4000 之间")
        return out

    def allowed(self, openid: str) -> bool:
        return not self.allowed_openids or openid in self.allowed_openids


def load_config(config_file: Optional[Path] = None) -> QQConfig:
    app = load_app(config_file)
    secrets = load_secrets()
    return QQConfig(
        appid=app.get("qq.appid"), appsecret=secrets.get("qq.appsecret"),
        sandbox=app.get("qq.sandbox", False),
        max_chunks=min(4, max(1, app.get("qq.max_chunks", 4))),
        chunk_chars=max(200, min(4000, app.get("qq.chunk_chars", 1000))),
        markdown=app.get("qq.markdown", False), typing=app.get("qq.typing", False),
        enable_group=app.get("qq.enable_group", False),
        allowed_openids=app.get("qq.allowed_openids", []),
    )
