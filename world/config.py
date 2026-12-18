# -*- coding: utf-8 -*-
"""World 的强类型运行配置。"""
from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional

from config import ConfigError, ROOT, load_app, load_secrets
from .model_config import load_profiles, load_routes

DEFAULT_LOCK_PORT = 47831


@dataclass
class WorldConfig:
    brain_dir: Path
    room_dir: Path
    image_dir: Path
    audio_dir: Path
    # 模型
    api_key: str = field(repr=False)
    base_url: str
    model: str
    # 节奏
    tick_minutes: int = 60
    sleep_start: int = 23
    sleep_end: int = 8
    proactive_daily_max: int = 8
    room_tick_bytes: int = 5120          # 每个 tick 房间最多写多少字节
    max_reply_chars: int = 300
    # 杂项
    log_level: str = "INFO"
    save_prompts: bool = False
    web_enabled: bool = True
    web_host: str = "127.0.0.1"
    web_port: int = 8787
    web_token: str = ""
    owner_id: str = ""
    sleep_enabled: bool = True
    vlm_base_url: str = ""
    vlm_api_key: str = ""
    vlm_model: str = ""
    vlm_daily_limit: int = 50
    tts_enabled: bool = True
    tts_voice: str = "zh-CN-XiaoyiNeural"
    speech_max_ms: int = 40000
    prompts_dir: Path = ROOT / "prompts"
    model_profiles: object = field(default=None, repr=False)
    default_model_profile: str = ""
    model_routes: dict = field(default_factory=dict)
    buff_settings: dict = field(default_factory=dict)
    lock_port: int = DEFAULT_LOCK_PORT

    @property
    def chat_url(self) -> str:
        base = self.base_url.rstrip("/")
        return base if base.endswith("/chat/completions") else base + "/chat/completions"

    @property
    def persona_file(self) -> Path:
        return self.persona_dir / "persona.json"

    @property
    def persona_dir(self) -> Path:
        return self.brain_dir / "persona"

    @property
    def world_file(self) -> Path:
        return self.brain_dir / "world.json"

    @property
    def relations_file(self) -> Path:
        return self.brain_dir / "relations" / "people.json"

    @property
    def tasks_file(self) -> Path:
        return self.brain_dir / "memory" / "tasks.json"

    @property
    def room_index_file(self) -> Path:
        return self.brain_dir / "room_index.json"

    def ensure_dirs(self) -> None:
        (self.brain_dir / "memory" / "short").mkdir(parents=True, exist_ok=True)
        (self.brain_dir / "audit").mkdir(parents=True, exist_ok=True)
        self.room_dir.mkdir(parents=True, exist_ok=True)
        for sub in ("qq_temp", "items", "generated"):
            (self.image_dir / sub).mkdir(parents=True, exist_ok=True)
        self.audio_dir.mkdir(parents=True, exist_ok=True)


def load_config(config_file: Optional[Path] = None) -> WorldConfig:
    from .buffs import settings_of
    app = load_app(config_file)
    lock_port = app.get("world.lock_port", DEFAULT_LOCK_PORT)
    if not 1 <= lock_port <= 65535:
        raise ConfigError("world.lock_port 必须是 1 到 65535 之间的整数端口")
    secrets = load_secrets()
    profiles, selected = load_profiles(app.data, secrets.data)
    routes = load_routes(app.data, profiles)
    profile = profiles.get(selected)

    brain = Path(app.get("paths.brain", "brain"))
    room = Path(app.get("paths.room", "room"))
    if not brain.is_absolute():
        brain = ROOT / brain
    if not room.is_absolute():
        room = ROOT / room
    image = Path(app.get("paths.image", "image"))
    if not image.is_absolute():
        image = ROOT / image
    audio = Path(app.get("paths.audio", "audio"))
    if not audio.is_absolute():
        audio = ROOT / audio

    return WorldConfig(
        brain_dir=brain,
        room_dir=room,
        image_dir=image,
        audio_dir=audio,
        api_key=profile.api_key if profile else secrets.get("llm.api_key"),
        base_url=profile.base_url if profile else app.get("llm.base_url", "https://api.deepseek.com"),
        model=profile.model if profile else app.get("llm.world_model", app.get("llm.model", "deepseek-flash")),
        model_profiles=profiles, default_model_profile=selected, model_routes=routes,
        tick_minutes=app.get("world.tick_minutes", 60),
        sleep_start=app.get("world.sleep_start", 23),
        sleep_end=app.get("world.sleep_end", 8),
        proactive_daily_max=app.get("world.proactive_daily_max", 8),
        room_tick_bytes=app.get("world.room_tick_bytes", 5120),
        max_reply_chars=app.get("world.max_reply_chars", 300),
        log_level=app.get("logging.level", "INFO"),
        save_prompts=app.get("logging.save_prompts", False),
        web_enabled=app.get("web.enabled", True),
        web_host=app.get("web.host", "127.0.0.1"),
        web_port=app.get("web.port", 8787),
        web_token=secrets.get("web.token"),
        # 兼容已经写入配置的旧版主人 ID。
        owner_id=(app.get("world.owner_id") if "owner_id" in app.get("world", {})
                  else app.get("qq.owner_openid")),
        sleep_enabled=app.get("world.sleep_enabled", True),
        vlm_base_url=app.get("vlm.base_url"),
        vlm_api_key=secrets.get("vlm.api_key"),
        vlm_model=app.get("vlm.model"),
        vlm_daily_limit=app.get("vlm.daily_limit", 50),
        tts_enabled=app.get("world.tts_enabled", True),
        tts_voice=app.get("world.tts_voice", "zh-CN-XiaoyiNeural"),
        speech_max_ms=app.get("world.speech_max_ms", 40000),
        buff_settings=settings_of(app.get("world.buffs", {})),
        lock_port=lock_port,
    )
