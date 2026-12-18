"""本地语义检索配置独立于聊天模型和记忆整理预算。"""
import math
from config import Config, ConfigError, ROOT

DEFAULTS = dict(enabled=True, model="BAAI/bge-small-zh-v1.5", dimensions=512,
                cache_dir="models/embeddings", threads=2, batch_size=16,
                poll_seconds=30.0, query_timeout_seconds=3.0, min_similarity=0.50,
                max_query_chars=500, lexical_weight=1.0, semantic_weight=1.0, prompt_wait_seconds=1.0)


def load(path=None):
    raw = Config(path or ROOT / "config" / "memory_vectors.json").data
    if set(raw) - set(DEFAULTS):
        raise ConfigError("memory_vectors.json 有未知字段")
    result = dict(DEFAULTS, **raw)
    if type(result["enabled"]) is not bool:
        raise ConfigError("memory_vectors.enabled 必须为布尔值")
    for key in ("model", "cache_dir"):
        if not isinstance(result[key], str) or not result[key].strip():
            raise ConfigError("memory_vectors.%s 不能为空" % key)
    for key, low, high in (("dimensions", 1, 4096), ("threads", 1, 16), ("batch_size", 1, 128), ("max_query_chars", 50, 2000)):
        if type(result[key]) is not int or not low <= result[key] <= high:
            raise ConfigError("memory_vectors.%s 范围应为 %s~%s" % (key, low, high))
    for key, low, high in (("poll_seconds", 1, 3600), ("query_timeout_seconds", .05, 30),
                           ("prompt_wait_seconds", .05, 1),
                           ("min_similarity", 0, 1), ("lexical_weight", .1, 10), ("semantic_weight", .1, 10)):
        v = result[key]
        if type(v) not in (int, float) or not math.isfinite(v) or not low <= v <= high:
            raise ConfigError("memory_vectors.%s 范围应为 %s~%s" % (key, low, high))
    return result
