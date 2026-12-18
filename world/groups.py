# -*- coding: utf-8 -*-
"""群档案：名字、标签、笔记、免打扰、未读游标，以及群消息流水。"""
from __future__ import annotations

import json
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Dict, List, Optional

from .clock import format_time

MAX_KEEP = 2000


def _now() -> datetime:
    return datetime.now().astimezone()


class GroupBox:
    def __init__(self, brain: Path):
        self.brain = brain
        self.path = brain / "relations" / "groups.json"
        self.msg_dir = brain / "memory" / "group"
        self.data: Dict[str, Dict[str, Any]] = {}
        self.load()

    # ---------- 档案 ----------
    def load(self) -> None:
        if not self.path.exists():
            self.data = {}
            return
        try:
            self.data = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            self.data = {}

    def save(self) -> None:
        from .state import _atomic_write
        _atomic_write(self.path, self.data)

    def ensure(self, gid: str, name: str = "") -> Dict[str, Any]:
        if not gid:
            return {}
        item = self.data.setdefault(gid, {})
        item.setdefault("name", name or gid[:8])
        item.setdefault("tags", [])
        item.setdefault("notes", [])
        item.setdefault("dnd", False)
        item.setdefault("dnd_until", "")
        item.setdefault("last_read_at", "")
        item.setdefault("last_reply_at", "")
        item.setdefault("members", {})
        item.setdefault("bot_member_openid", "")
        item.setdefault("privacy", "private")
        if name and not item.get("name"):
            item["name"] = name
        return item

    def get(self, gid: str) -> Optional[Dict[str, Any]]:
        return self.data.get(gid)

    def name_of(self, gid: str) -> str:
        item = self.data.get(gid) or {}
        return item.get("name") or (gid[:8] if gid else "")

    def find(self, text: str) -> Optional[str]:
        text = (text or "").strip()
        if text.startswith("group:"):
            text = text[6:]
        if text in self.data:
            return text
        for gid, item in self.data.items():
            if (item.get("name") or "") == text:
                return gid
        return None

    # ---------- 免打扰 ----------
    def muted(self, gid: str) -> bool:
        item = self.data.get(gid) or {}
        until = item.get("dnd_until") or ""
        if item.get("dnd"):
            if not until:
                return True
            try:
                return datetime.fromisoformat(until) > _now()
            except ValueError:
                return True
        return False

    def mute(self, gid: str, hours: float = 0) -> str:
        item = self.ensure(gid)
        item["dnd"] = True
        item["dnd_until"] = ("" if not hours else
                             (_now() + timedelta(hours=float(hours))).isoformat())
        self.save()
        return "%s：%s" % (self.name_of(gid), "永久静音" if not hours else "静音 %.1f 小时" % hours)

    def unmute(self, gid: str) -> str:
        item = self.ensure(gid)
        item["dnd"] = False
        item["dnd_until"] = ""
        self.save()
        return "%s：取消静音" % self.name_of(gid)

    # ---------- 消息 ----------
    def _log_path(self, gid: str) -> Path:
        return self.msg_dir / ("%s.jsonl" % gid)

    def log(self, gid: str, member: str, name: str, text: str,
            mention: bool = False, msg_id: str = "") -> Dict[str, Any]:
        item = {
            "ts": _now().isoformat(),
            "id": msg_id,
            "member": member,
            "name": name or (member[:6] if member else "有人"),
            "text": (text or "")[:500],
            "mention": bool(mention),
        }
        path = self._log_path(gid)
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(item, ensure_ascii=False) + "\n")
        self._trim(path)
        return item

    def _trim(self, path: Path) -> None:
        try:
            lines = path.read_text(encoding="utf-8").splitlines()
        except OSError:
            return
        if len(lines) > MAX_KEEP:
            path.write_text("\n".join(lines[-MAX_KEEP:]) + "\n", encoding="utf-8")

    def messages(self, gid: str, limit: int = 50) -> List[Dict[str, Any]]:
        path = self._log_path(gid)
        if not path.exists():
            return []
        try:
            rows = [json.loads(l) for l in path.read_text(encoding="utf-8").splitlines() if l.strip()]
        except (OSError, ValueError):
            return []
        return rows[-limit:]

    def unread(self, gid: str, limit: int = 50) -> List[Dict[str, Any]]:
        item = self.data.get(gid) or {}
        since = item.get("last_read_at") or ""
        rows = self.messages(gid, limit=MAX_KEEP)
        if since:
            rows = [r for r in rows if (r.get("ts") or "") > since]
        return rows[-limit:]

    def mark_reply(self, gid: str) -> None:
        item = self.ensure(gid)
        item["last_reply_at"] = _now().isoformat()
        self.save()

    def since_reply(self, gid: str, limit: int = 20) -> List[Dict[str, Any]]:
        item = self.data.get(gid) or {}
        since = item.get("last_reply_at") or ""
        rows = self.messages(gid, limit=MAX_KEEP)
        if since:
            rows = [r for r in rows if (r.get("ts") or "") > since]
        return rows[-limit:]

    def mark_read(self, gid: str, ts: str = "") -> None:
        item = self.ensure(gid)
        rows = self.messages(gid, limit=1)
        item["last_read_at"] = ts or ((rows[-1].get("ts") if rows else _now().isoformat()))
        self.save()

    def format(self, gid: str, limit: int = 3, name_of=None, max_chars=40) -> str:
        rows = self.messages(gid, limit=limit)
        if not rows:
            return "（还没说过话）"
        def show(row):
            if name_of is not None:
                return name_of(row)
            return row.get("name") or "有人"
        from .faces import render as render_faces
        return "；".join("%s %s：%s" % (
            format_time(r.get("ts")), show(r), render_faces(r.get("text") or "")[:max_chars or None])
            for r in rows)

    def summary(self) -> str:
        lines = []
        for gid, item in self.data.items():
            unread = len(self.unread(gid, limit=999))
            flag = "静音中" if self.muted(gid) else "未读 %d 条" % unread if unread else "已读"
            lines.append("%s（%s，%s）" % (item.get("name") or gid[:8], gid[:8], flag))
        return "；".join(lines)
