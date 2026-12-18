"""共享上下文策略：默认值、场景覆盖与具体任务参数；先校验后发布。"""
from copy import deepcopy
from config import Config, ConfigError, ROOT

PATH = ROOT / "config" / "context.json"
DEFAULTS = {"window_tokens": 64000, "reserve_tokens": 2048, "trim_target_ratio": .75,
            "max_history_messages": 160, "speech_history_limit": 80,
            "generation_max_tokens": 2500, "max_rounds": 15, "max_seconds": 60}
PROMPT_DEFAULTS = {
    "chat": {"limit": 10, "max_chars": 120, "meaning_chars": 80}, "events": {"hours": 3, "limit": 18, "max_chars": 80},
    "mention_history": {"user_messages": 4, "role_replies": 4, "max_chars": 160,
                        "meaning_chars": 80, "max_total_chars": 1800},
    "long_memory": {"limit": 18, "max_chars": 0}, "mid_memory": {"limit": 50, "max_chars": 0},
    "hourly_summary": {"limit": 3, "max_chars": 0}, "group_chat": {"limit": 8, "max_chars": 40},
    "own_replies": {"limit": 2, "max_chars": 320},
    "related_memory": {"limit": 8, "max_chars": 160},
}
SCENE_DEFAULTS = {
    "group_followup": {"generation_max_tokens": 1000, "max_rounds": 1,
                       "prompt": {"group_chat": {"limit": 12, "max_chars": 320}}},
    "dialogue": {"generation_max_tokens": 1600, "max_rounds": 6},
    "effect": {"generation_max_tokens": 1200, "max_rounds": 4},
    "resume": {"generation_max_tokens": 1500, "max_rounds": 3},
    "defer": {"generation_max_tokens": 2000},
}


def merge(base, extra):
    result = deepcopy(base)
    for key, value in extra.items():
        result[key] = merge(result[key], value) if isinstance(value, dict) and isinstance(result.get(key), dict) else deepcopy(value)
    return result


def _prompt(raw, label):
    if not isinstance(raw, dict) or set(raw) - set(PROMPT_DEFAULTS):
        raise ConfigError(label + " 有无效提示词分区")
    for section, values in raw.items():
        if not isinstance(values, dict) or set(values) - set(PROMPT_DEFAULTS[section]):
            raise ConfigError(label + "." + section + " 有未知字段或类型错误")
        for key, value in values.items():
            if type(value) is not int or not 0 <= value <= 100000:
                raise ConfigError(label + "." + section + "." + key + " 必须是非负整数")
            if key == "hours" and value < 1:
                raise ConfigError(label + "." + section + ".hours 至少为 1")


def _execution(values, label):
    if not isinstance(values, dict) or set(values) - set(DEFAULTS):
        raise ConfigError(label + " 有未知执行字段")
    for key, value in values.items():
        if key == "trim_target_ratio":
            if type(value) not in (float, int) or not .3 <= value <= .9:
                raise ConfigError(label + ".trim_target_ratio 应为 0.3 至 0.9")
        elif type(value) is not int or not 1 <= value <= 1000000:
            raise ConfigError(label + "." + key + " 必须是正整数")


def resolve(settings, scene="", task=None):
    """场景按字段深合并；task 仅用于具体任务显式提供的执行参数。"""
    result = {k: settings.get(k, v) for k, v in DEFAULTS.items()}
    result["prompt"] = merge(PROMPT_DEFAULTS, settings.get("prompt", {}))
    sources = {k: "defaults" for k in DEFAULTS}
    sources.update({"prompt.%s.%s" % (section, key): "prompt" for section, values in result["prompt"].items() for key in values})
    override = settings.get("scenes", {}).get(scene, {})
    result = merge(result, override)
    sources.update({k: "scenes." + scene for k in override if k != "prompt"})
    sources.update({"prompt.%s.%s" % (section, key): "scenes." + scene + ".prompt"
                    for section, values in override.get("prompt", {}).items() for key in values})
    if task:
        _execution(task, "具体任务")
        result.update(task)
        sources.update({k: "task" for k in task})
    if result["window_tokens"] < 4000 or result["max_history_messages"] < 8:
        raise ConfigError("场景 %s 的窗口至少 4000，历史消息上限至少 8" % scene)
    if result["reserve_tokens"] + result["generation_max_tokens"] >= result["window_tokens"]:
        raise ConfigError("场景 %s 没有留出输入空间：预留加生成额度须小于窗口" % scene)
    result["sources"] = sources
    return result


def load(path=None):
    raw = Config(path or PATH).data
    if not isinstance(raw, dict) or set(raw) - (set(DEFAULTS) | {"defaults", "prompt", "scenes"}):
        raise ConfigError("context.json 有未知字段")
    legacy = {k: raw[k] for k in DEFAULTS if k in raw}
    if legacy and "defaults" in raw:
        raise ConfigError("context.json 不应同时使用旧顶层参数和 defaults")
    defaults = raw.get("defaults", legacy)
    _execution(defaults, "defaults")
    _prompt(raw.get("prompt", {}), "prompt")
    scenes = raw.get("scenes", {})
    if not isinstance(scenes, dict) or any(not isinstance(name, str) or not name.strip() for name in scenes):
        raise ConfigError("context.json scenes 必须是按场景名索引的对象")
    for name, values in scenes.items():
        if not isinstance(values, dict):
            raise ConfigError("scenes.%s 必须是对象" % name)
        _execution({k:v for k,v in values.items() if k != "prompt"}, "scenes." + name)
        _prompt(values.get("prompt", {}), "scenes." + name + ".prompt")
    # 内部保持平铺预算字段，兼容 Session 的现有滑动接口。
    settings = dict(DEFAULTS, **defaults)
    settings["prompt"] = merge(PROMPT_DEFAULTS, raw.get("prompt", {}))
    settings["scenes"] = merge(SCENE_DEFAULTS, scenes)
    for scene in ("", *settings["scenes"]):
        resolve(settings, scene)
    return settings


def for_config(cfg, scene="", task=None):
    settings = getattr(cfg, "_context_policy", None)
    return resolve(settings if settings is not None else load(), scene, task)


def clipped(text, maximum):
    text = str(text or "")
    return text[:maximum] + "…（截取）" if maximum and len(text) > maximum else text
