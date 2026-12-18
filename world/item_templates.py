"""汇总模组和本地物品模板，校验创建时需要的动作与图片。"""
from dataclasses import dataclass
import json
import re

from . import items
from .imagestore import ImageError


@dataclass
class ItemTemplate:
    data: dict
    source: str
    error: str = ""


def _validate(data, mods, images):
    if not isinstance(data, dict):
        raise ValueError("物品内容必须是 JSON 对象")
    if not isinstance(data.get("name"), str) or not data["name"].strip():
        raise ValueError("缺少物品名称 name")
    if "extraData" in data and not isinstance(data["extraData"], dict):
        raise ValueError("extraData 必须是 JSON 对象")
    effect = data.get("use_effect", {})
    if not isinstance(effect, (dict, str)):
        raise ValueError("use_effect 必须是对象或文本")
    item = items.normalize(data)
    effect = item["use_effect"]
    if "buff" in effect:
        from .buffs import definitions
        state = getattr(getattr(mods, "world", None), "state", None)
        definitions(effect["buff"], getattr(getattr(state, "buffs", None), "settings", None))
    if effect.get("mod"):
        name, action = effect["mod"], effect.get("action")
        if not isinstance(name, str) or not isinstance(action, str):
            raise ValueError("use_effect.mod 和 action 必须填写名称")
        if name in mods.disabled:
            raise ValueError(f"模组 {name} 已禁用")
        if name not in mods.mods:
            raise ValueError(f"模组 {name} 未加载")
        if not callable(mods.action(name, action)):
            raise ValueError(f"模组 {name} 未注册动作 {action}")
        if not isinstance(effect.get("params", {}), dict):
            raise ValueError("use_effect.params 必须是 JSON 对象")
    if item["image"]:
        try:
            images.resolve(item["image"], must_exist=True)
        except (ImageError, OSError) as exc:
            raise ValueError(f"图片不可用 {item['image']}，{exc}") from exc


def _load_file(path, prefix, source, mods, images):
    if not path.exists():
        return {}
    try:
        raw = json.loads(path.read_text(encoding="utf-8-sig"))
        if not isinstance(raw, dict):
            raise ValueError("模板文件必须是 ID 到物品对象的映射")
    except (OSError, ValueError) as exc:
        return {prefix + "*": ItemTemplate({}, source, f"模板文件读取失败，{exc}")}

    result = {}
    for key, data in raw.items():
        full_id = prefix + key
        try:
            if prefix and not re.fullmatch(r"[\w-]+", key):
                raise ValueError("模组模板名称只能使用字母、数字、下划线和连字符")
            _validate(data, mods, images)
            template = ItemTemplate(data, source)
        except (ValueError, TypeError, OverflowError) as exc:
            template = ItemTemplate({}, source, str(exc))
        result[full_id] = template
    return result


def load_catalog(cfg, mods, images):
    # 只读取注册器记录的已加载模组，动态读取使本地模板修改立即生效。
    catalog = {}
    for name, path in mods.item_template_files.items():
        catalog.update(_load_file(path, name + ":", f"mod/{name}/items.json", mods, images))
    # 本地自定义条目可覆盖模组模板，覆盖后仍使用相同校验。
    catalog.update(_load_file(cfg.brain_dir / "items.json", "", "brain/items.json", mods, images))
    return catalog
