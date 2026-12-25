"""汇总模组和本地物品模板，校验创建时需要的动作与图片。"""
from dataclasses import dataclass
from copy import deepcopy
import json
import re

from . import items
from .imagestore import ImageError


@dataclass
class ItemTemplate:
    data: dict
    source: str
    error: str = ""


def validate_item(data, mods, images):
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
    if "spawn" in effect:
        _, _, _, embedded = spawn_spec(effect["spawn"])
        if embedded is not None:
            validate_item(embedded, mods, images)
    if "buff" in effect:
        from .buffs import definitions
        state = getattr(getattr(mods, "world", None), "state", None)
        definitions(effect["buff"], getattr(getattr(state, "buffs", None), "settings", None))
    if effect.get("mod"):
        name, action = effect["mod"], effect.get("action")
        if not isinstance(name, str) or not isinstance(action, str):
            raise ValueError("use_effect.mod 和 action 必须填写名称")
        if mods is None:
            raise ValueError("当前无法校验模组动作")
        if name in mods.disabled:
            raise ValueError(f"模组 {name} 已禁用")
        if name not in mods.mods:
            raise ValueError(f"模组 {name} 未加载")
        if not callable(mods.action(name, action)):
            raise ValueError(f"模组 {name} 未注册动作 {action}")
        if not isinstance(effect.get("params", {}), dict):
            raise ValueError("use_effect.params 必须是 JSON 对象")
    if item["image"]:
        if images is None:
            raise ValueError("当前无法校验物品图片")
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
            validate_item(data, mods, images)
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


def resolve_template(catalog, mods, key):
    template = catalog.get(key)
    if template is not None:
        if template.error:
            raise items.ItemError(f"模板 {key} 不可用，{template.error}")
        return template.data
    namespace, separator, _ = key.partition(":")
    if separator and namespace in mods.disabled:
        raise items.ItemError(f"模板不可用，模组 {namespace} 已禁用")
    if separator and namespace not in mods.mods:
        raise items.ItemError(f"模板不可用，模组 {namespace} 未加载")
    file_error = (catalog.get(namespace + ":*") if separator else None) or catalog.get("*")
    if file_error is not None:
        raise items.ItemError(f"无法查找模板 {key}，{file_error.source}，{file_error.error}")
    raise items.ItemError(f"未知物品模板 {key}")


def spawn_spec(value):
    if not isinstance(value, dict) or set(value) - {"template_id", "item", "count", "destination"}:
        raise ValueError("use_effect.spawn 必须是生成规则对象")
    if ("template_id" in value) == ("item" in value):
        raise ValueError("template_id 和 item 必须且只能填写一个")
    key, embedded = value.get("template_id", ""), value.get("item")
    if "template_id" in value and (not isinstance(key, str) or not key.strip()):
        raise ValueError("template_id 必须是非空字符串")
    if "item" in value and not isinstance(embedded, dict):
        raise ValueError("item 必须是物品 JSON 对象")
    count = value.get("count", 1)
    if type(count) is not int or count < 1:
        raise ValueError("count 必须是正整数")
    destination = value.get("destination", "same_folder")
    if destination not in ("same_folder", "mailbox"):
        raise ValueError("destination 必须为 same_folder 或 mailbox")
    return destination, count, key.strip(), embedded


def instance_payloads(data, count):
    # 模板和内嵌物品只定义初始内容，每份实例重新签发身份与来源。
    base = deepcopy(data)
    for field in ("id", "created_at", "seen", "from"):
        base.pop(field, None)
    item = items.normalize(base)
    if item["stackable"]:
        amount = item["amount"] + count - 1
        if amount > item["max_stack"]:
            raise items.ItemError("这个最多叠 %d 个" % item["max_stack"])
        base["amount"] = amount
        return [base], count
    count = min(count, 3)
    return [deepcopy(base) for _ in range(count)], count
