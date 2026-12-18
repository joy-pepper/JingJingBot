"""具名模型配置：公共参数、协议能力、原生扩展与凭据分离。"""
from copy import deepcopy
from dataclasses import dataclass, field
import hashlib
import json
import math
from urllib.parse import urlsplit

from config import ConfigError

COMMON = {"reasoning_effort": "low", "stream": True}
TRANSPORT = {"proxy": None, "trust_env": False, "connect_timeout": 15,
             "read_timeout": 180, "write_timeout": 30, "pool_timeout": 15, "retries": 2}
CAPABILITIES = {"tools": True, "stream": True, "reasoning_efforts": ["low", "medium", "high"],
                "output_budget_scope": "total", "chat_token_parameter": "max_tokens",
                "chat_reasoning_content": False}
RESERVED = {"model", "messages", "input", "instructions", "tools", "tool_choice", "stream", "stream_options",
            "max_tokens", "max_completion_tokens", "max_output_tokens", "reasoning", "reasoning_effort",
            "temperature", "top_p", "previous_response_id", "background", "context_management",
            "api_key", "headers", "authorization"}


def native_options(value):
    if not isinstance(value, dict) or RESERVED.intersection(value):
        raise ConfigError("native_options 必须是对象，且不能覆盖统一输入、预算、工具或历史控制字段")
    if "store" in value and value["store"] is not False:
        raise ConfigError("Session 在本地拥有上下文，native_options.store 只能为 false")
    try:
        json.dumps(value, allow_nan=False)
    except (TypeError, ValueError):
        raise ConfigError("native_options 必须是有效 JSON") from None
    return deepcopy(value)


@dataclass
class ModelProfile:
    name: str
    protocol: str
    base_url: str
    model: str
    api_key: str = field(repr=False)
    common: dict = field(default_factory=lambda: deepcopy(COMMON))
    transport: dict = field(default_factory=lambda: deepcopy(TRANSPORT))
    capabilities: dict = field(default_factory=lambda: deepcopy(CAPABILITIES))
    native_options: dict = field(default_factory=dict)

    @property
    def url(self):
        suffix = "/responses" if self.protocol == "responses" else "/chat/completions"
        return self.base_url.rstrip("/") if self.base_url.rstrip("/").endswith(suffix) else self.base_url.rstrip("/")+suffix

    @property
    def context_key(self):
        # 模型、接口或凭据改变后，不能回传旧平台/旧团队的加密上下文；不泄露原密钥。
        raw = json.dumps([self.protocol, self.url, self.model, self.api_key], separators=(",", ":"))
        return hashlib.sha256(raw.encode()).hexdigest()


def _object(value, allowed, label):
    if not isinstance(value, dict) or set(value)-set(allowed):
        raise ConfigError(label+" 有未知字段或类型错误")
    return value


def _url(value, label):
    try:
        parsed = urlsplit(value) if isinstance(value, str) else None
        if parsed is None or parsed.scheme not in ("http", "https") or not parsed.hostname:
            raise ValueError()
        parsed.port
    except ValueError:
        raise ConfigError(label+" 应为有效 HTTP(S) 地址") from None
    return parsed


def make_profile(name, values, api_key=""):
    _object(values, {"protocol", "base_url", "model", "common", "transport", "capabilities", "native_options"}, "模型配置")
    protocol = values.get("protocol", "chat_completions")
    if protocol not in ("chat_completions", "responses"):
        raise ConfigError("模型 protocol 应为 chat_completions 或 responses")
    base, model = values.get("base_url", ""), values.get("model", "")
    address = _url(base, "模型 base_url")
    if address.username or address.password or address.query or address.fragment:
        raise ConfigError("模型 base_url 不能包含凭据、查询参数或片段")
    wrong_suffix = "/responses" if protocol == "chat_completions" else "/chat/completions"
    if base.rstrip("/").endswith(wrong_suffix):
        raise ConfigError("模型 base_url 的接口路径与 protocol 不一致")
    if not isinstance(model, str) or not model.strip() or not isinstance(api_key, str):
        raise ConfigError("模型名或凭据类型错误")
    common = dict(COMMON, **_object(values.get("common", {}), {*COMMON, "temperature", "top_p"}, "common"))
    transport = dict(TRANSPORT, **_object(values.get("transport", {}), TRANSPORT, "transport"))
    caps = dict(deepcopy(CAPABILITIES), **_object(values.get("capabilities", {}), CAPABILITIES, "capabilities"))
    for key in ("tools", "stream", "chat_reasoning_content"):
        if type(caps[key]) is not bool:
            raise ConfigError("capabilities."+key+" 必须是布尔值")
    levels = caps["reasoning_efforts"]
    if not isinstance(levels, list) or any(not isinstance(x, str) or not x for x in levels):
        raise ConfigError("reasoning_efforts 应为字符串列表；空列表表示不支持")
    if common["reasoning_effort"] is not None and common["reasoning_effort"] not in levels:
        raise ConfigError("common.reasoning_effort 不在模型能力声明中")
    if type(common["stream"]) is not bool or common["stream"] and not caps["stream"]:
        raise ConfigError("common.stream 类型错误或模型不支持流式")
    for key, upper in (("temperature", 2), ("top_p", 1)):
        if key in common and (type(common[key]) not in (int, float) or not math.isfinite(common[key]) or not 0 <= common[key] <= upper):
            raise ConfigError("common."+key+" 数值无效")
    if caps["output_budget_scope"] not in ("total", "visible") or caps["chat_token_parameter"] not in ("max_tokens", "max_completion_tokens"):
        raise ConfigError("模型生成预算范围或 Chat 预算参数无效")
    for key in ("connect_timeout", "read_timeout", "write_timeout", "pool_timeout"):
        if type(transport[key]) not in (int, float) or not 0 < transport[key] <= 3600:
            raise ConfigError("transport."+key+" 应在 0 至 3600 秒之间")
    if type(transport["retries"]) is not int or not 0 <= transport["retries"] <= 5 or type(transport["trust_env"]) is not bool:
        raise ConfigError("transport 重试次数或 trust_env 无效")
    proxy = transport["proxy"]
    if proxy is not None:
        _url(proxy, "transport.proxy")
    return ModelProfile(name, protocol, base, model, api_key, common, transport, caps, native_options(values.get("native_options", {})))


def load_profiles(app, secrets):
    raw = app.get("llm", {})
    if not isinstance(raw, dict):
        raise ConfigError("llm 必须为对象")
    if "profiles" not in raw:
        return {}, ""  # 保留旧配置及通过 WorldConfig 手工构造客户端的兼容入口。
    _object(raw, {"default", "defaults", "profiles", "routes"}, "llm")
    profiles = raw["profiles"]
    if not isinstance(profiles, dict) or not profiles:
        raise ConfigError("llm.profiles 必须为非空对象")
    defaults = _object(raw.get("defaults", {}), {"common", "transport", "native_options"}, "llm.defaults")
    secret_section = _object(secrets.get("llm", {}), {"profiles", "api_key"}, "llm 凭据")
    credentials = secret_section.get("profiles", {})
    if not isinstance(credentials, dict):
        raise ConfigError("llm.profiles 凭据应按模型配置名称保存")
    result = {}
    for name, value in profiles.items():
        if not isinstance(name, str) or not name or not isinstance(value, dict):
            raise ConfigError("模型配置名称或内容无效")
        merged = deepcopy(value)
        for section in ("common", "transport", "native_options"):
            base = defaults.get(section, {})
            extra = value.get(section, {})
            if not isinstance(base, dict) or not isinstance(extra, dict):
                raise ConfigError("模型默认值及覆盖必须为对象")
            merged[section] = dict(base, **extra)
        cred = credentials.get(name, {})
        _object(cred, {"api_key"}, "模型凭据")
        result[name] = make_profile(name, merged, cred.get("api_key", ""))
    selected = raw.get("default")
    if not isinstance(selected, str) or selected not in result:
        raise ConfigError("llm.default 必须指向已配置的模型")
    return result, selected


def load_routes(app, profiles):
    """场景名只作为配置索引，不在模型层加入游戏/渠道等业务特判。"""
    routes = app.get("llm", {}).get("routes", {})
    if not isinstance(routes, dict):
        raise ConfigError("llm.routes 必须为场景到模型配置名称的对象")
    for scene, name in routes.items():
        if not isinstance(scene, str) or not scene.strip() or not isinstance(name, str) or name not in profiles:
            raise ConfigError("llm.routes 含无效场景名或不存在的模型配置")
    return dict(routes)
