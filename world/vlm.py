# -*- coding: utf-8 -*-
"""视觉模型：给一张图，换回一段描述。"""
from __future__ import annotations

from .prompt_store import get_store

import base64
import json
import re
from pathlib import Path
from typing import Any, Dict

import httpx

try:
    from PIL import Image
except Exception:      # 没装 Pillow 也能跑，只是不压缩
    Image = None



class VLMError(RuntimeError):
    pass


class VLM:
    def __init__(self, cfg):
        self.cfg = cfg
        self.base_url = (cfg.vlm_base_url or "").rstrip("/")
        self.api_key = cfg.vlm_api_key or ""
        self.model = cfg.vlm_model or ""
        self.timeout = 90

    @property
    def enabled(self) -> bool:
        return bool(self.base_url and self.api_key and self.model)

    async def describe(self, path: Path) -> Dict[str, Any]:
        if not self.enabled:
            raise VLMError("视觉模型没配置")
        data, mime = self._prepare(path)
        body = {
            "model": self.model,
            "messages": [{"role": "user", "content": [
                {"type": "image_url",
                 "image_url": {"url": "data:%s;base64,%s" % (mime, data)}},
                {"type": "text", "text": get_store(self.cfg).render("vision.md")},
            ]}],
            "max_tokens": 300,
            "temperature": 0.2,
        }
        async with httpx.AsyncClient(timeout=self.timeout, trust_env=False) as client:
            resp = await client.post(
                self.base_url + "/chat/completions", json=body,
                headers={"Authorization": "Bearer " + self.api_key})
        if resp.status_code != 200:
            raise VLMError("HTTP %s %s" % (resp.status_code, resp.text[:160]))
        payload = resp.json()
        choice = (payload.get("choices") or [{}])[0]
        content = (choice.get("message") or {}).get("content") or ""
        result = self._parse(content)
        result["model"] = self.model
        result["usage"] = payload.get("usage") or {}
        return result

    # ---------- 内部 ----------
    def _prepare(self, path: Path):
        raw = path.read_bytes()
        if len(raw) > 10 * 1024 * 1024:
            raise VLMError("图片太大")
        if Image is None:
            mime = "image/png" if path.suffix.lower() == ".png" else "image/jpeg"
            return base64.b64encode(raw).decode(), mime
        try:
            img = Image.open(path)
            if getattr(img, "n_frames", 1) > 1:      # GIF 取第一帧
                img.seek(0)
            img = img.convert("RGB")
            img.thumbnail((1568, 1568))
            import io as _io
            buf = _io.BytesIO()
            img.save(buf, "JPEG", quality=85)
            return base64.b64encode(buf.getvalue()).decode(), "image/jpeg"
        except Exception:
            mime = "image/png" if path.suffix.lower() == ".png" else "image/jpeg"
            return base64.b64encode(raw).decode(), mime

    @staticmethod
    def _parse(content: str) -> Dict[str, Any]:
        text = (content or "").strip()
        text = re.sub(r"^```[a-zA-Z]*\n?", "", text)
        text = re.sub(r"\n?```$", "", text).strip()
        try:
            obj = json.loads(text)
        except ValueError:
            start, end = text.find("{"), text.rfind("}")
            obj = None
            if start >= 0 and end > start:
                try:
                    obj = json.loads(text[start:end + 1])
                except ValueError:
                    obj = None
            if obj is None:
                return {"desc": text[:200], "text": "", "is_sticker": False,
                        "mood": "", "sensitive": False}
        if not isinstance(obj, dict):
            return {"desc": text[:200], "text": "", "is_sticker": False,
                    "mood": "", "sensitive": False}
        return {
            "desc": str(obj.get("desc") or "")[:200],
            "text": str(obj.get("text") or "")[:120],
            "is_sticker": bool(obj.get("is_sticker")),
            "mood": str(obj.get("mood") or "")[:40],
            "sensitive": bool(obj.get("sensitive")),
        }