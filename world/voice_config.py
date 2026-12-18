"""语音配置只保存设备和行为参数，凭据留在 secrets.local.json。"""
from copy import deepcopy
import json
from pathlib import Path

from config import Config, ConfigError, ROOT

PATH = ROOT / "config" / "voice.json"
DEFAULTS = {
    "enabled": True, "user_id": "",
    "input": {"backend": "native", "device": None, "sample_rate": 16000,
              "mode": "push_to_talk", "hotkey": "F8", "hotkey_scope": "page"},
    "playback": {"backend": "avatar", "device": None, "start_timeout": 8,
                 "progress_timeout": 5, "stop_timeout": 1},
    "vad": {"mode": 2, "start_ms": 240, "end_ms": 700, "preroll_ms": 300,
            "min_ms": 300, "max_seconds": 30, "min_rms": 180},
    "asr": {"provider": "volc", "url": "wss://openspeech.bytedance.com/api/v3/sauc/bigmodel_async",
            "resource_id": "volc.seedasr.sauc.duration", "timeout": 20,
            "model_path": "models/asr/vosk-model-small-cn-0.22"},
    "dialogue": {"idle_seconds": 900},
}


def load(path=None):
    raw = Config(path or PATH).data
    if isinstance(raw.get("dialogue"), dict) and {"rounds", "max_tokens"} & set(raw["dialogue"]):
        raise ConfigError("语音生成参数已迁至 context.json 的 scenes.dialogue.max_rounds / generation_max_tokens")
    if set(raw) - set(DEFAULTS):
        raise ConfigError("voice.json 有未知顶层字段；凭据请放在 secrets.local.json")
    data = deepcopy(DEFAULTS)
    for key in data:
        if key not in raw:
            continue
        if isinstance(data[key], dict):
            if not isinstance(raw[key], dict):
                raise ConfigError("voice.json 的 %s 必须是对象" % key)
            if set(raw[key]) - set(data[key]):
                raise ConfigError("voice.json 的 %s 有未知字段；凭据请放在 secrets.local.json" % key)
            data[key].update(raw[key])
        else:
            data[key] = raw[key]
    if type(data["enabled"]) is not bool or not isinstance(data["user_id"], str):
        raise ConfigError("voice.json 的 enabled/user_id 类型错误")
    if data["input"]["backend"] not in ("native", "browser"):
        raise ConfigError("voice.json input.backend 应为 native/browser")
    if data["input"]["mode"] not in ("auto", "push_to_talk") or data["input"]["hotkey_scope"] not in ("page", "global"):
        raise ConfigError("voice.json 收音模式或快捷键范围无效")
    from .voice_hotkey import parse
    try:
        parse(data["input"]["hotkey"])
    except ValueError as exc:
        raise ConfigError(str(exc)) from None
    if data["input"]["backend"] == "browser" and data["input"]["hotkey_scope"] == "global":
        raise ConfigError("全局快捷键适用于本机麦克风；浏览器收音请选择页面快捷键")
    if data["playback"]["backend"] not in ("avatar", "speaker"):
        raise ConfigError("voice.json playback.backend 应为 avatar/speaker")
    if data["input"]["sample_rate"] != 16000:
        raise ConfigError("语音输入使用 16000Hz 单声道 PCM16")
    for section in ("input", "playback"):
        if data[section]["device"] is not None and type(data[section]["device"]) not in (int, str):
            raise ConfigError("voice.json 的设备应为编号、名称或 null")
    for section in ("vad", "dialogue"):
        for key, value in data[section].items():
            if type(value) not in (int, float) or not 0 < value <= 3600 * 24:
                raise ConfigError("voice.json 的 %s.%s 数值无效" % (section, key))
    if data["vad"]["mode"] not in (1, 2, 3):
        raise ConfigError("voice.json vad.mode 应为 1/2/3")
    for key in ("start_timeout", "progress_timeout", "stop_timeout"):
        if type(data["playback"][key]) not in (int, float) or not 0 < data["playback"][key] <= 120:
            raise ConfigError("voice.json playback.%s 数值无效" % key)
    if (data["asr"]["provider"] not in ("volc", "vosk") or type(data["asr"]["timeout"]) not in (int, float)
            or not 1 <= data["asr"]["timeout"] <= 120
            or not isinstance(data["asr"]["url"], str) or not data["asr"]["url"].startswith("wss://")):
        raise ConfigError("voice.json ASR 配置无效")
    if not isinstance(data["asr"]["model_path"], str) or not data["asr"]["model_path"].strip():
        raise ConfigError("voice.json asr.model_path 应为模型目录")
    return data


def save(data, path=None):
    target = Path(path or PATH)
    target.parent.mkdir(parents=True, exist_ok=True)
    temp = target.with_suffix(".tmp")
    temp.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    try:
        load(temp)
    except Exception:
        temp.unlink(missing_ok=True)
        raise
    temp.replace(target)
