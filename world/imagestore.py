# -*- coding: utf-8 -*-
"""图片仓库：image/ 下的统一管理；支持 mod 申请挂载自己的图片目录。"""
from __future__ import annotations

import asyncio
import hashlib
import json
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional

import httpx

ALLOWED_EXT = {".jpg", ".jpeg", ".png", ".gif", ".webp"}
MAX_BYTES = 10 * 1024 * 1024


class ImageError(RuntimeError):
    pass


def _now() -> str:
    return datetime.now().astimezone().isoformat()


class ImageStore:
    def __init__(self, root: Path, vlm=None, daily_limit: int = 50):
        self.root = Path(root).resolve()
        self.vlm = vlm
        self.daily_limit = daily_limit
        self.mounts: Dict[str, Path] = {}       # mod 名 → 它的图片目录
        self._hash_cache: Dict[tuple, str] = {}
        self._describing: Dict[Path, int] = {}
        self.revision = 0
        for sub in ("qq_temp", "items", "generated", ".meta"):
            (self.root / sub).mkdir(parents=True, exist_ok=True)

    # ---------- 挂载 ----------
    def mount(self, name: str, path: Path) -> None:
        path = Path(path).resolve()
        if path.is_dir():
            self.mounts[name] = path

    # ---------- 路径 ----------
    def resolve(self, rel: str, must_exist: bool = False) -> Path:
        rel = (rel or "").strip().replace("\\", "/")
        if not rel:
            raise ImageError("没有给图片路径")
        if ".." in rel.split("/"):
            raise ImageError("图片路径不能包含 ..")
        if rel.startswith("image/"):
            rel = rel[len("image/"):]

        if rel.startswith("mod:"):
            name, _, rest = rel[4:].partition("/")
            root = self.mounts.get(name)
            if root is None:
                raise ImageError("这个 mod 没有申请图片能力")
            if not rest:
                raise ImageError("没说是哪张图")
            path = (root / rest).resolve()
            try:
                path.relative_to(root)
            except ValueError:
                raise ImageError("图片路径越界了")
        else:
            path = (self.root / rel).resolve()
            try:
                path.relative_to(self.root)
            except ValueError:
                raise ImageError("图片路径必须在 image/ 里面")

        if path.suffix.lower() not in ALLOWED_EXT:
            raise ImageError("不支持的图片格式")
        if must_exist and not path.is_file():
            raise ImageError("图片不存在")
        return path

    def rel(self, path: Path) -> str:
        path = Path(path).resolve()
        try:
            return str(path.relative_to(self.root)).replace("\\", "/")
        except ValueError:
            for name, root in self.mounts.items():
                try:
                    rest = path.relative_to(root)
                except ValueError:
                    continue
                return "mod:%s/%s" % (name, str(rest).replace("\\", "/"))
        raise ImageError("图片不在 image/ 或已挂载的 mod 目录里")

    # ---------- hash 与 meta ----------
    def hash_of(self, path: Path) -> str:
        stat = path.stat()
        key = (str(path), stat.st_mtime_ns, stat.st_size)
        cached = self._hash_cache.get(key)
        if cached:
            return cached
        digest = hashlib.sha256(path.read_bytes()).hexdigest()
        self._hash_cache[key] = digest
        return digest

    def meta_path_for(self, path: Path) -> Path:
        return self.root / ".meta" / (self.hash_of(path) + ".meta")

    def meta_of(self, path: Path) -> Dict[str, Any]:
        legacy = path.with_suffix(path.suffix + ".meta")
        if legacy.exists():
            try:
                return json.loads(legacy.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                pass
        mp = self.meta_path_for(path)
        if mp.exists():
            try:
                return json.loads(mp.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                pass
        return {}

    def save_meta(self, path: Path, meta: Dict[str, Any]) -> None:
        meta["sha256"] = self.hash_of(path)
        mp = self.meta_path_for(path)
        mp.write_text(json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf-8")
        self.revision += 1
        legacy = path.with_suffix(path.suffix + ".meta")
        if legacy.exists():
            try:
                legacy.unlink()
            except OSError:
                pass

    # ---------- 入库 ----------
    def save_bytes(self, data: bytes, ext: str, kind: str = "qq_temp",
                   source: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        if not data:
            raise ImageError("空文件")
        if len(data) > MAX_BYTES:
            raise ImageError("图片太大")
        ext = ext.lower() if ext.startswith(".") else "." + ext.lower()
        if ext not in ALLOWED_EXT:
            ext = ".jpg"
        digest = hashlib.sha256(data).hexdigest()
        short = digest[:8]
        sub = "qq_temp" if kind == "qq" else ("items" if kind == "item" else "generated")
        name = ("%s-%s%s" % (datetime.now().strftime("%Y%m%d"), short, ext)
                if sub == "qq_temp" else "%s%s" % (short, ext))
        path = self.root / sub / name
        if not path.exists():
            path.write_bytes(data)
            self.revision += 1
        meta = self.meta_of(path) or {
            "id": short,
            "path": self.rel(path),
            "kind": kind,
            "mime": "image/" + ext.lstrip("."),
            "size": len(data),
            "sha256": digest,
            "created_at": _now(),
            "source": source or {},
            "vlm": {"status": "pending"},
            "public_url": None,
            "used_by": [],
        }
        if source:
            meta.setdefault("source", {}).update(source)
        self.save_meta(path, meta)
        return meta

    async def from_url(self, url: str, source: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        last = None
        for _ in range(2):
            try:
                async with httpx.AsyncClient(timeout=60, follow_redirects=True, trust_env=False,
                                             headers={"User-Agent": "Mozilla/5.0"}) as client:
                    resp = await client.get(url)
                if resp.status_code != 200:
                    raise ImageError("下载失败 HTTP %s" % resp.status_code)
                data = resp.content
                ctype = (resp.headers.get("content-type") or "").split(";")[0].strip().lower()
                ext = {"image/jpeg": ".jpg", "image/png": ".png", "image/gif": ".gif",
                       "image/webp": ".webp"}.get(ctype) or self._sniff(data)
                if not ext:
                    raise ImageError("不是图片：%s" % ctype)
                return self.save_bytes(data, ext, kind="qq", source=source)
            except Exception as exc:
                last = exc
                await asyncio.sleep(0.5)
        raise ImageError("%s %s" % (type(last).__name__, last))

    @staticmethod
    def _sniff(data: bytes) -> str:
        if data.startswith(b"\xff\xd8\xff"):
            return ".jpg"
        if data.startswith(b"\x89PNG"):
            return ".png"
        if data.startswith(b"GIF8"):
            return ".gif"
        if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
            return ".webp"
        return ""

    def import_path(self, src: Path, kind: str = "item",
                    source: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        src = Path(src)
        if not src.is_file():
            raise ImageError("文件不存在")
        return self.save_bytes(src.read_bytes(), src.suffix or ".jpg", kind=kind, source=source)

    # ---------- 找图 ----------
    def by_id(self, image_id: str) -> Optional[Path]:
        image_id = (image_id or "").lstrip("#").strip()
        for mp in (self.root / ".meta").glob("*.meta"):
            try:
                meta = json.loads(mp.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            if meta.get("id") != image_id:
                continue
            try:
                return self.resolve(meta.get("path") or "", must_exist=True)
            except ImageError:
                continue
        for mp in self.root.rglob("*.meta"):
            if mp.parent == self.root / ".meta":
                continue
            path = Path(str(mp)[:-5])
            if not path.is_file():
                continue
            meta = self.meta_of(path)
            if meta.get("id") == image_id:
                return path
        return None

    def recent(self, limit: int = 10) -> List[Path]:
        files = [p for p in self.root.rglob("*") if p.is_file()
                 and p.suffix.lower() in ALLOWED_EXT]
        files.sort(key=lambda p: p.stat().st_mtime, reverse=True)
        return files[:limit]

    def find(self, target: str) -> Path:
        target = (target or "").strip()
        if target in ("", "最近", "latest", "last"):
            rows = self.recent(1)
            if not rows:
                raise ImageError("还没有图片")
            return rows[0]
        if target.startswith("#"):
            path = self.by_id(target)
            if path is None:
                raise ImageError("没有这张图：%s" % target)
            return path
        return self.resolve(target, must_exist=True)

    # ---------- 识图 ----------
    def _usage(self) -> Dict[str, Any]:
        path = self.root / ".usage.json"
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}

    def _bump_usage(self) -> None:
        today = datetime.now().strftime("%Y-%m-%d")
        data = self._usage()
        data[today] = int(data.get(today, 0)) + 1
        (self.root / ".usage.json").write_text(
            json.dumps(data, ensure_ascii=False), encoding="utf-8")

    def used_today(self) -> int:
        return int(self._usage().get(datetime.now().strftime("%Y-%m-%d"), 0))

    def is_describing(self, path: Path) -> bool:
        return path in self._describing

    async def describe(self, path: Path, force: bool = False) -> Dict[str, Any]:
        path = Path(path).resolve()
        meta = self.meta_of(path)
        if meta.get("manual_desc") and not force:
            return {"status": "done", "desc": meta["manual_desc"], "manual": True,
                    "text": "", "is_sticker": False, "mood": "", "sensitive": False}
        current = (meta.get("vlm") or {})
        if current.get("status") == "done" and not force:
            return current
        if self.vlm is None or not getattr(self.vlm, "enabled", False):
            raise ImageError("视觉模型没配置")
        if self.used_today() >= self.daily_limit:
            raise ImageError("今天看得够多了（上限 %d）" % self.daily_limit)
        # 正在进行的识图还会写回元数据，任务结束后再允许删除原图。
        self._describing[path] = self._describing.get(path, 0) + 1
        try:
            result = await self.vlm.describe(path)
        finally:
            self._describing[path] -= 1
            if not self._describing[path]:
                self._describing.pop(path)
        self._bump_usage()
        meta["vlm"] = {
            "status": "done",
            "model": result.get("model"),
            "desc": result.get("desc", ""),
            "text": result.get("text", ""),
            "is_sticker": bool(result.get("is_sticker")),
            "mood": result.get("mood", ""),
            "sensitive": bool(result.get("sensitive")),
            "usage": result.get("usage", {}),
            "at": _now(),
        }
        meta.setdefault("id", self.hash_of(path)[:8])
        meta.setdefault("path", self.rel(path))
        self.save_meta(path, meta)
        return meta["vlm"]

    def link_item(self, image_path: Path, item_name: str) -> None:
        meta = self.meta_of(image_path)
        used = meta.setdefault("used_by", [])
        if item_name not in used:
            used.append(item_name)
            self.save_meta(image_path, meta)
