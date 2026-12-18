"""记忆整理预算与活跃集合目标；容量是给模型的整理目标，不自动删记忆。"""
from config import Config, ConfigError, ROOT

DEFAULTS = {
    "generation_max_tokens": 6000, "input_budget_tokens": 24000,
    "hourly_generation_max_tokens": 6000, "hourly_source_unit_limit": 40,
    "source_batch_limit": 80, "source_unit_limit": 6, "candidate_limit": 20,
    "maintenance_batch_limit": 1, "maintenance_reference_limit": 10,
    "maintenance_calls_per_day": 3,
    "max_operations": 24, "max_text_chars": 200,
    "active_target_count": 300, "active_target_chars": 60000,
}


def load(path=None):
    raw = Config(path or ROOT / "config" / "memory.json").data
    if set(raw) - set(DEFAULTS):
        raise ConfigError("memory.json 有未知字段")
    settings = dict(DEFAULTS, **raw)
    for key, value in settings.items():
        if type(value) is not int or not 1 <= value <= 1000000:
            raise ConfigError("memory.json 的 %s 必须是正整数" % key)
    if settings["input_budget_tokens"] < 4000:
        raise ConfigError("memory.json input_budget_tokens 至少为 4000")
    return settings
