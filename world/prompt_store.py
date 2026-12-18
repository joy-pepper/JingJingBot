"""一次校验并加载提示词快照，保留每段文字的来源。"""
from copy import deepcopy
from functools import lru_cache
import json
from pathlib import Path
import re

from config import ConfigError, ROOT

# 使用专用前缀，不把 JSON 的嵌套对象/数组闭合符误判成模板语法。
VARIABLE_PREFIX = "[[var:"
VARIABLE = re.compile(r"\[\[var:([A-Za-z_]\w*)\]\]")


def _json(path):
    try:
        return json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError) as exc:
        raise ConfigError(f"无法读取 {path}，{exc}") from exc


class PromptStore:
    def __init__(self, directory, mod_roots=None):
        self.directory = Path(directory)
        self.texts = {}
        self.sources = {}
        self.tools = {}
        self._load_set(self.directory, "")
        # 模组只声明自己的目录，内核不按模组名称分支。
        for name, root in (mod_roots or {}).items():
            root = Path(root)
            if (root / "manifest.json").is_file():
                self._load_set(root, f"mods/{name}/")

    def _load_set(self, directory, prefix):
        manifest = _json(directory / "manifest.json")
        if not isinstance(manifest, dict):
            raise ConfigError(f"{directory}/manifest.json 必须是对象")
        for relative, variables in manifest.items():
            if (not isinstance(relative, str) or Path(relative).is_absolute()
                    or ".." in Path(relative).parts
                    or not isinstance(variables, list)
                    or any(not isinstance(value, str) for value in variables)):
                raise ConfigError(f"{directory}/manifest.json 有无效条目")
            path = directory / relative
            if relative == "tools.json" and not prefix:
                data = _json(path)
                if (not isinstance(data, dict) or set(data) != set(variables)
                        or any(not isinstance(value, str) or not value.strip() for value in data.values())):
                    raise ConfigError(f"{path} 的工具说明条目不完整或无效")
                self.tools = data
                self.sources["tools.json"] = str(path)
                continue
            try:
                text = path.read_text(encoding="utf-8-sig").strip()
            except (OSError, UnicodeError) as exc:
                raise ConfigError(f"无法读取提示词 {path}，{exc}") from exc
            if set(VARIABLE.findall(text)) != set(variables):
                raise ConfigError(f"{path} 的占位符必须包含 {variables}")
            if VARIABLE_PREFIX in VARIABLE.sub("", text):
                raise ConfigError(f"{path} 存在无效占位符，应使用 [[var:变量名]]")
            self.texts[prefix + relative] = text
            self.sources[prefix + relative] = str(path)

    def render(self, key, **values):
        if key not in self.texts:
            raise ConfigError(f"提示词未注册 {key}")
        text = self.texts[key]
        missing = set(VARIABLE.findall(text)) - values.keys()
        if missing:
            raise ConfigError(f"{self.sources[key]} 缺少参数 {sorted(missing)}")
        return VARIABLE.sub(lambda match: str(values[match.group(1)]), text)


@lru_cache(maxsize=1)
def default_store():
    return PromptStore(ROOT / "prompts")


def get_store(cfg=None):
    return getattr(cfg, "_prompts", None) or default_store()


def tool_text(key):
    try:
        return default_store().tools[key]
    except KeyError:
        raise ConfigError(f"prompts/tools.json 缺少 {key}") from None


def describe_tools(schemas, store):
    result = deepcopy(schemas)

    def apply(value, key):
        if isinstance(value, dict):
            for name, child in value.items():
                if name == "description" and isinstance(child, str):
                    if key not in store.tools:
                        raise ConfigError(f"tools.json 缺少 {key}")
                    value[name] = store.tools[key]
                else:
                    apply(child, key + "." + name)
        elif isinstance(value, list):
            for index, child in enumerate(value):
                apply(child, key + "." + str(index))

    for schema in result:
        function = schema["function"]
        apply(function, function["name"])
    return result


def mod_text(mod_name, key, world=None, **values):
    store = get_store(getattr(world, "cfg", None))
    return store.render(f"mods/{mod_name}/{key}", **values)
