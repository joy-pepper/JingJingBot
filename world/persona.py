# -*- coding: utf-8 -*-
"""人格卡与初始世界（房间种子）。"""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Dict

DEFAULT_INJECTED = """# 人工注入记忆：只能由人来改。# 开头是注释，不进上下文；每行一条，总计不超过 1200 字。
"""

from config import ConfigError, ROOT

EXAMPLE_CARD = ROOT / "config" / "persona.example"
UNKNOWN_NAME = "<|未知|>"


def _read_json(path):
    try:
        data = json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError) as exc:
        raise ConfigError(f"无法读取人物卡 {path}，{exc}") from exc
    if not isinstance(data, dict):
        raise ConfigError(f"{path} 必须是 JSON 对象")
    return data


DAD_NOTE = """鲸鲸：

箱子里每天会有一份报纸，是爸爸给你放的，只有前一天的事。

早上起来先读一遍。读到什么、想到什么，就写下来——写哪儿都行，箱子里的日记本、房间里的纸，你自己定。

不用每一条都写，写你真正有感觉的那几条。

——爸爸
"""

ROOM_SEED: Dict[str, str] = {
    "爸爸的箱子/爸爸留的话": DAD_NOTE,
}


def _validate_text_list(path, field, value, *, allow_text=False):
    """统一校验人物卡的文本条目，只有明确声明的字段允许单段文本。"""
    if value is None or (allow_text and isinstance(value, str)):
        return
    if not isinstance(value, list) or any(not isinstance(item, str) for item in value):
        expected = "文本或文本列表" if allow_text else "文本列表"
        raise ConfigError(f"{path} 的 {field} 必须是{expected}")


def load_persona(path: Path) -> Dict[str, Any]:
    # 已有卡只读取实际填写的内容。示例卡只用于初始化文件。
    data = _read_json(path)
    name = data.get("name")
    if name is not None and not isinstance(name, str):
        raise ConfigError(f"{path} 的 name 必须是文本")
    if not (name or "").strip():
        data["name"] = UNKNOWN_NAME
    _validate_text_list(path, "speech_style", data.get("speech_style"), allow_text=True)
    for field in ("traits", "boundaries"):
        _validate_text_list(path, field, data.get(field))
    for field in ("trust", "relationship_style", "live"):
        value = data.get(field)
        if value is not None and not isinstance(value, dict):
            raise ConfigError(f"{path} 的 {field} 必须是对象")
    for field, keys in (("trust", ("gain", "loss", "neutral")),
                        ("relationship_style", ("notes",)), ("live", ("boundaries",))):
        for key in keys:
            value = (data.get(field) or {}).get(key, [])
            _validate_text_list(path, f"{field}.{key}", value)
    for filename, key in (("interaction.md", "_interaction"), ("behavior.md", "_behavior")):
        source = path.parent / filename
        try:
            data[key] = source.read_text(encoding="utf-8-sig").strip()
        except (OSError, UnicodeError) as exc:
            raise ConfigError(f"无法读取人物策略 {source}，{exc}") from exc
    data["_sources"] = [str(path), str(path.parent / "interaction.md"), str(path.parent / "behavior.md")]
    return data


def ensure_card(cfg):
    # 一个 brain 只拥有一套平铺在 persona 下的设定；部分缺失时报错，不覆盖人工配置。
    if cfg.persona_file.exists():
        return
    if (cfg.persona_dir.exists() and any(cfg.persona_dir.iterdir())) or any(
            (cfg.brain_dir / name).exists() for name in ("persona.json", "interaction.md", "behavior.md")):
        raise ConfigError(f"缺少 {cfg.persona_file}，请将三个设定文件直接放在 brain/persona 下，不再嵌套人物卡目录")
    cfg.persona_dir.mkdir(parents=True, exist_ok=True)
    for filename in ("persona.json", "interaction.md", "behavior.md"):
        (cfg.persona_dir / filename).write_bytes((EXAMPLE_CARD / filename).read_bytes())


def seed(cfg) -> str:
    """首次启动：写人格卡、房间种子、世界状态。已存在则不动。"""
    cfg.ensure_dirs()
    created = []

    injected = cfg.brain_dir / "memory" / "injected.md"
    if not injected.exists():
        injected.parent.mkdir(parents=True, exist_ok=True)
        injected.write_text(DEFAULT_INJECTED, encoding="utf-8")
        created.append("memory/injected.md")

    if not cfg.persona_file.exists():
        ensure_card(cfg)
        created.extend(("persona/persona.json", "persona/interaction.md", "persona/behavior.md"))

    for rel, content in ROOM_SEED.items():
        path = cfg.room_dir / rel
        if not path.exists():
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(content, encoding="utf-8")
            created.append("room/" + rel)

    from .state import default_world
    from datetime import datetime

    if not cfg.world_file.exists():
        cfg.world_file.write_text(
            json.dumps(default_world(datetime.now().astimezone()), ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        created.append("world.json")

    from .state import _atomic_write
    if not cfg.relations_file.exists():
        _atomic_write(cfg.relations_file, [])
    return "初始化完成，新增 %d 个文件" % len(created) if created else "已经初始化过了，什么都没改"
