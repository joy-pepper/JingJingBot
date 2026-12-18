# -*- coding: utf-8 -*-
"""TTS：把 speak_out 的话变成音频。支持火山豆包语音 2.0 / edge-tts 兜底。"""
from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import logging
import re
import stat
import time
import uuid
from pathlib import Path

from config import Config, load_secrets
from typing import Optional

try:
    import edge_tts
except Exception:
    edge_tts = None

try:
    import httpx
except Exception:
    httpx = None

log = logging.getLogger("world.tts")
AUDIO_TTL_SECONDS = 10 * 60
AUDIO_CLEANUP_INTERVAL_SECONDS = 10 * 60
_TTS_FILENAME = re.compile(r"[0-9a-f]{16}\.mp3")

ROOT = Path(__file__).resolve().parent.parent
CONFIG = ROOT / "config" / "tts.json"

DEFAULT_EDGE_VOICE = "zh-CN-XiaoyiNeural"

# 年轻/可爱向音色，%voice 抽卡从这里选
VOICE_CHOICES = {
    "萌丫头": "zh_female_mengyatou_uranus_bigtts",
    "甜美桃子": "zh_female_tianmeitaozi_uranus_bigtts",
    "甜美小源": "zh_female_tianmeixiaoyuan_uranus_bigtts",
    "邻家女孩": "zh_female_linjianvhai_uranus_bigtts",
    "撒娇学妹": "zh_female_sajiaoxuemei_uranus_bigtts",
    "活泼刁蛮": "ICL_uranus_zh_female_huopodiaoman_tob",
    "樱桃丸子": "zh_female_yingtaowanzi_uranus_bigtts",
    "纯真少女": "ICL_uranus_zh_female_chunzhenshaonv_tob",
    "元气甜妹": "ICL_uranus_zh_female_yuanqitianmei_tob",
    "可爱女生": "ICL_uranus_zh_female_keainvsheng_tob",
    "甜美娇俏": "ICL_uranus_zh_female_tianmeijiaoqiao_tob",
}


EMOTION_SPEEDS = {
    "happy": 8,
    "excited": 15,
    "sad": -12,
    "angry": 10,
    "shy": -5,
    "calm": -3,
}

EMOTION_INSTRUCTIONS = {
    "happy": "用开心、轻快的语气说",
    "excited": "用兴奋、上扬的语气说",
    "sad": "用低落、难过的语气说",
    "angry": "用生气、压着火气的语气说",
    "shy": "用害羞、软一点的语气说",
    "calm": "用平静、放松的语气说",
}


_CREDENTIAL_FIELDS = ("appid", "token", "api_key")


def load_config(cfg=None) -> dict:
    data = Config(CONFIG).data
    secrets = load_secrets()
    for key in _CREDENTIAL_FIELDS:
        data[key] = secrets.get(f"tts.{key}")
    if not data.get("voice") and cfg is not None:
        data["voice"] = getattr(cfg, "tts_voice", "")
    data.setdefault("provider", "volc")
    data.setdefault("api", "v3")
    data.setdefault("cluster", "volcano_tts")
    data.setdefault("speed", 1.0)
    return data


def save_voice(voice: str) -> None:
    # 仅写回语音偏好，避免把运行时合并的凭据存入 tts.json。
    data = Config(CONFIG).data
    for key in _CREDENTIAL_FIELDS:
        data.pop(key, None)
    data.update(voice=voice, provider="volc")
    CONFIG.parent.mkdir(parents=True, exist_ok=True)
    CONFIG.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def voice_name(voice_type: str) -> str:
    for name, value in VOICE_CHOICES.items():
        if value == voice_type:
            return name
    return voice_type


class TTS:
    def __init__(self, cfg):
        self.cfg = cfg
        self.dir = Path(getattr(cfg, "audio_dir", "audio"))
        self.dir.mkdir(parents=True, exist_ok=True)
        self.reload()
        self._assets = {}

    def reload(self) -> None:
        data = load_config(self.cfg)
        self.data = data
        self.provider = (data.get("provider") or "volc").lower()
        self.voice = data.get("voice") or DEFAULT_EDGE_VOICE
        self.speed = float(data.get("speed") or 1.0)
        self.api = (data.get("api") or "v3").lower()
        self.appid = str(data.get("appid") or "")
        self.token = str(data.get("token") or "")
        self.cluster = str(data.get("cluster") or "volcano_tts")
        self.api_key = str(data.get("api_key") or "")
        self.emotion_speeds = dict(EMOTION_SPEEDS)
        for key, value in (data.get("emotion_speeds") or {}).items():
            try:
                self.emotion_speeds[str(key).lower()] = int(value)
            except (TypeError, ValueError):
                continue
        if self.provider == "volc":
            self.enabled = bool(httpx and (self.api_key or (self.appid and self.token)))
            if not self.enabled:
                log.warning("火山 TTS 未配置 appid/token，暂时用 edge-tts 兜底")
                self.provider = "edge"
                self.voice = DEFAULT_EDGE_VOICE
                self.enabled = edge_tts is not None
        else:
            self.enabled = edge_tts is not None

    def set_voice(self, voice: str) -> None:
        save_voice(voice)
        self.reload()

    def cleanup_expired(self) -> None:
        cutoff = time.time() - AUDIO_TTL_SECONDS
        try:
            for path in self.dir.iterdir():
                if not _TTS_FILENAME.fullmatch(path.name):
                    continue
                try:
                    # 只清理 synth 写出的哈希命名音频，不跟随符号链接。
                    info = path.lstat()
                    if stat.S_ISREG(info.st_mode) and info.st_mtime < cutoff:
                        path.unlink()
                        self._assets.pop(path.name, None)
                        path.with_suffix(".timings.json").unlink(missing_ok=True)
                except FileNotFoundError:
                    continue
                except OSError as exc:
                    log.warning("清理临时语音失败：%s：%s", path.name, exc)
        except OSError as exc:
            log.warning("扫描临时语音目录失败：%s", exc)

    async def cleanup_loop(self) -> None:
        while True:
            await asyncio.to_thread(self.cleanup_expired)
            await asyncio.sleep(AUDIO_CLEANUP_INTERVAL_SECONDS)

    async def synth(self, text: str, voice: str = "", emotion: str = "") -> Optional[str]:
        text = (text or "").strip()
        if not text or not self.enabled:
            return None
        use_voice = voice or self.voice
        emotion = (emotion or "").lower().strip()
        base = int(round((self.speed - 1) * 100))
        rate = max(-50, min(100, base + int(self.emotion_speeds.get(emotion, 0))))
        key = "%s|%s|%s|%s|%s" % (self.provider, use_voice, rate, emotion, text)
        digest = hashlib.sha256(key.encode("utf-8")).hexdigest()[:16]
        path = self.dir / (digest + ".mp3")
        if path.exists():
            path.touch()
            return path.name
        try:
            if self.provider == "volc":
                await self._volc(text, path, emotion, rate, use_voice)
            else:
                await self._edge(text, path, use_voice)
        except asyncio.CancelledError:
            path.unlink(missing_ok=True)
            path.with_suffix(".timings.json").unlink(missing_ok=True)
            raise
        except Exception as exc:
            log.warning("TTS 合成失败（%s）：%s", self.provider, exc)
            try:
                if path.exists():
                    path.unlink()
            except OSError:
                pass
            return None
        return path.name if path.exists() and path.stat().st_size > 0 else None

    async def synth_asset(self, text: str, voice: str = "", emotion: str = ""):
        name = await self.synth(text, voice, emotion)
        if not name:
            return None
        path = self.dir / name
        words = self._assets.get(name)
        if words is None:
            try:
                words = json.loads(path.with_suffix(".timings.json").read_text(encoding="utf-8"))
            except (OSError, ValueError):
                words = []
        # 原始文本偏移由内核统一生成，避免数字读法/标点变化导致虚假的单字精度。
        timings = []
        cursor = 0
        for row in words:
            word = str(row.get("word") or "")
            at = text.find(word, cursor) if word else -1
            if at < 0:
                # 读法归一化等导致无法对应原文时，降级为音频时间，不能跳过词再伪造已播前缀。
                timings = []
                break
            end = at + len(word)
            timings.append({"word": word, "start": float(row["start"]),
                            "end": float(row["end"]), "text_start": at, "text_end": end})
            cursor = end
        from .audio_io import audio_info
        info = await asyncio.to_thread(audio_info, path)
        return dict(info, audio=name, timings=timings)

    async def _edge(self, text: str, path: Path, voice="") -> None:
        if edge_tts is None:
            raise RuntimeError("edge-tts 不可用")
        communicate = edge_tts.Communicate(text, voice or self.voice, boundary="WordBoundary")
        words = []
        with path.open("wb") as output:
            async for item in communicate.stream():
                if item["type"] == "audio":
                    output.write(item["data"])
                elif item["type"] == "WordBoundary":
                    words.append({"word": item["text"], "start": item["offset"] / 10**7,
                                  "end": (item["offset"] + item["duration"]) / 10**7})
        self._save_timings(path, words)

    def _save_timings(self, path, words):
        self._assets[path.name] = words
        path.with_suffix(".timings.json").write_text(json.dumps(words, ensure_ascii=False), encoding="utf-8")

    async def _volc(self, text: str, path: Path, emotion: str = "", rate: int = 0, voice="") -> None:
        if self.api == "v1":
            await self._volc_v1(text, path, emotion, rate, voice)
        else:
            await self._volc_v3(text, path, emotion, rate, voice)

    async def _volc_v1(self, text: str, path: Path, emotion: str = "", rate: int = 0, voice="") -> None:
        url = "https://openspeech.bytedance.com/api/v1/tts"
        headers = {"Authorization": "Bearer;%s" % self.token}
        payload = {
            "app": {"appid": self.appid, "token": self.token,
                    "cluster": self.cluster},
            "user": {"uid": "qqbot"},
            "audio": {"voice_type": voice or self.voice, "encoding": "mp3",
                      "rate": 24000, "speed_ratio": round(1 + rate / 100.0, 2),
                      **({"emotion": emotion} if emotion else {})},
            "request": {"reqid": str(uuid.uuid4()), "text": text,
                        "operation": "query"},
        }
        async with httpx.AsyncClient(timeout=40, trust_env=False) as client:
            resp = await client.post(url, json=payload, headers=headers)
        data = resp.json()
        if data.get("code") not in (3000, 0):
            raise RuntimeError("volc v1 code=%s msg=%s" % (data.get("code"), data.get("message")))
        raw = data.get("data") or ""
        if not raw:
            raise RuntimeError("volc v1 返回空音频")
        path.write_bytes(base64.b64decode(raw))

    async def _volc_v3(self, text: str, path: Path, emotion: str = "", rate: int = 0, voice="") -> None:
        voice = voice or self.voice
        url = "https://openspeech.bytedance.com/api/v3/tts/unidirectional"
        resource = "volc.service_type.10029" if self.api == "v1" else "seed-tts-2.0"
        if not voice.startswith(("zh_", "ICL_", "S_")):
            resource = "volc.service_type.10029"
        headers = {
            "X-Api-Resource-Id": resource,
            "X-Api-Request-Id": str(uuid.uuid4()),
            "Content-Type": "application/json",
            "Accept": "application/json",
        }
        if self.api_key:
            headers["X-Api-Key"] = self.api_key
        else:
            headers["X-Api-App-Id"] = self.appid
            headers["X-Api-Access-Key"] = self.token
        req = {
            "text": text,
            "speaker": voice,
            "audio_params": {"format": "mp3", "sample_rate": 24000,
                             "speech_rate": rate},
        }
        req["audio_params"]["enable_subtitle" if resource == "seed-tts-2.0" else "enable_timestamp"] = True
        instruction = EMOTION_INSTRUCTIONS.get(emotion)
        if instruction:
            req["context_texts"] = [instruction]
        payload = {"user": {"uid": "qqbot"}, "req_params": req}
        chunks = []
        words = []
        async with httpx.AsyncClient(timeout=60, trust_env=False) as client:
            async with client.stream("POST", url, json=payload, headers=headers) as resp:
                if resp.status_code != 200:
                    body = (await resp.aread()).decode("utf-8", "ignore")
                    raise RuntimeError("volc v3 HTTP %s: %s" % (resp.status_code, body[:200]))
                async for line in resp.aiter_lines():
                    line = (line or "").strip()
                    if not line:
                        continue
                    try:
                        item = json.loads(line)
                    except ValueError:
                        continue
                    if item.get("data"):
                        chunks.append(base64.b64decode(item["data"]))
                    sentence = item.get("sentence") or {}
                    if isinstance(sentence, dict):
                        for word in sentence.get("words") or []:
                            if "startTime" in word and "endTime" in word:
                                words.append({"word": word.get("word", ""),
                                              "start": word["startTime"], "end": word["endTime"]})
                    code = item.get("code")
                    if code not in (None, 0, 20000000):
                        raise RuntimeError("volc v3 code=%s msg=%s" % (code, item.get("message")))
        if not chunks:
            raise RuntimeError("volc v3 返回空音频")
        path.write_bytes(b"".join(chunks))
        self._save_timings(path, words)
