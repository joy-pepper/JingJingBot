# -*- coding: utf-8 -*-
"""World 状态与 relations 下的联系人及群成员关系。"""
from __future__ import annotations

import json
import os
import tempfile
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Dict, List, Optional


def _atomic_write(path: Path, payload: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=str(path.parent), suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(payload, fh, ensure_ascii=False, indent=2)
        os.replace(tmp, str(path))
    except Exception:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def _clamp(value: Any, low: int = 0, high: int = 100) -> int:
    try:
        num = int(round(float(value)))
    except (TypeError, ValueError):
        return low
    return max(low, min(high, num))


DEFAULT_MOOD = {
    "valence": 55,
    "energy": 70,
    "irritation": 8,
    "curiosity": 55,
    "label": "还行",
    "reason": "",
}


def default_world(now: datetime) -> Dict[str, Any]:
    return {
        "clock": {"last_tick_at": now.isoformat(), "last_night": "", "tick_index": 0},
        "mood": dict(DEFAULT_MOOD),
        "buffs": [],
        "activity": {
            "current_task_id": "",
            "is_busy": False,
            "busy_until": "",
            "busy_note": "",
            "last_action": "",
        },
        "pending": {"deferred_replies": [], "deferred_tasks": []},
        "counters": {
            "ticks_today": 0,
            "proactive_today": 0,
            "last_proactive_at": "",
            "last_message_at": "",
            "day": now.strftime("%Y-%m-%d"),
        },
        "updated_at": now.isoformat(),
    }


class State:
    """世界状态：加载 / 保存 / 衰减。"""

    def __init__(self, path: Path, buff_settings=None):
        self.path = path
        self.data: Dict[str, Any] = {}
        from .buffs import Buffs
        self.buffs = Buffs(self, buff_settings)

    def load(self, now: Optional[datetime] = None) -> Dict[str, Any]:
        now = now or datetime.now().astimezone()
        if self.path.exists():
            try:
                self.data = json.loads(self.path.read_text(encoding="utf-8"))
            except (ValueError, OSError):
                self.data = default_world(now)
        else:
            self.data = default_world(now)

        # 补全缺失字段（向后兼容）
        base = default_world(now)
        for key, value in base.items():
            if key not in self.data:
                self.data[key] = value
            elif isinstance(value, dict):
                for sub, subval in value.items():
                    self.data[key].setdefault(sub, subval)
        self.buffs.prune(now)
        return self.data

    def save(self) -> None:
        _atomic_write(self.path, self.data)

    # ---------- 情绪 ----------
    @property
    def mood(self) -> Dict[str, Any]:
        return self.data.setdefault("mood", dict(DEFAULT_MOOD))

    def set_mood(self, force: bool = False, **kwargs: Any) -> Dict[str, Any]:
        mood = self.mood
        locked = set() if force else set(
            (self.data.get("settings") or {}).get("mood_lock") or [])
        for key in ("valence", "energy", "irritation", "curiosity"):
            if key in kwargs and kwargs[key] is not None and key not in locked:
                mood[key] = _clamp(kwargs[key])
        if kwargs.get("label"):
            mood["label"] = str(kwargs["label"])[:40]
        if kwargs.get("reason"):
            mood["reason"] = str(kwargs["reason"])[:80]
        mood["updated_at"] = datetime.now().astimezone().isoformat()
        return mood

    def decay(self, now: datetime, sleeping: Optional[bool] = None) -> None:
        """每小时调用一次：向基线回归。锁定的字段不动。"""
        mood = self.mood
        locked = set((self.data.get("settings") or {}).get("mood_lock") or [])
        if "valence" not in locked:
            mood["valence"] = _clamp(mood["valence"] + (55 - mood["valence"]) * 0.10)
        if "irritation" not in locked:
            mood["irritation"] = _clamp(mood["irritation"] - 20)
        if "curiosity" not in locked:
            mood["curiosity"] = _clamp(mood["curiosity"] + (55 - mood["curiosity"]) * 0.05)

        hour = now.hour
        if sleeping is None:
            sleeping = (hour >= 23 or hour < 8)
        if sleeping:
            # 睡着了：精力直接压到很低，别让她"深夜还精神"
            if "energy" not in locked:
                mood["energy"] = _clamp(min(mood["energy"], 20))
            mood["updated_at"] = now.isoformat()
            return
        if 5 <= hour < 12:
            target = 80
        elif 12 <= hour < 18:
            target = 60
        elif 18 <= hour < 23:
            target = 45
        else:
            target = 15
        if "energy" not in locked:
            mood["energy"] = _clamp(mood["energy"] + (target - mood["energy"]) * 0.25)
        mood["updated_at"] = now.isoformat()

    def mood_line(self) -> str:
        m = self.mood
        return "心情%d %s，精力%d，烦躁%d，好奇%d" % (
            m["valence"], m.get("label") or "", m["energy"],
            m["irritation"], m["curiosity"]
        )

    # ---------- 活动 ----------
    def set_busy(self, note: str, minutes: int = 0) -> None:
        activity = self.data.setdefault("activity", {})
        activity["is_busy"] = True
        activity["busy_note"] = note[:120]
        if minutes:
            from datetime import timedelta

            activity["busy_until"] = (
                datetime.now().astimezone() + timedelta(minutes=minutes)
            ).isoformat()

    def clear_busy(self) -> None:
        activity = self.data.setdefault("activity", {})
        activity["is_busy"] = False
        activity["busy_note"] = ""

    def bump(self, key: str, delta: int = 1) -> int:
        counters = self.data.setdefault("counters", {})
        counters[key] = int(counters.get(key, 0)) + delta
        return counters[key]


class Relationships:
    """通讯录：people（全局身份/私聊）+ groups/<gid>（群成员）。"""

    MEMBER_RETENTION_DAYS = 90
    MEMBER_LIMIT = 1000

    def __init__(self, path: Path):
        # 兼容直接构造时传入旧文件位置，所有实际读写只使用 relations。
        self.dir = path.parent if path.parent.name == "relations" else path.parent / "relations"
        self.people_path = self.dir / "people.json"
        self.path = self.people_path
        self.groups_dir = self.dir / "groups"
        self.items: List[Dict[str, Any]] = []
        self.members: Dict[str, Dict[str, Dict[str, Any]]] = {}
        self.owner = ""

    # ---------- 读写 ----------
    def load(self) -> List[Dict[str, Any]]:
        if self.people_path.exists():
            try:
                data = json.loads(self.people_path.read_text(encoding="utf-8"))
                self.items = data if isinstance(data, list) else []
            except (ValueError, OSError):
                self.items = []
            self._load_members()
        else:
            self.items = []
            self._load_members()
        return self.items

    def _load_members(self) -> None:
        self.members = {}
        if not self.groups_dir.exists():
            return
        for path in self.groups_dir.glob("*.json"):
            try:
                data = json.loads(path.read_text(encoding="utf-8"))
            except (ValueError, OSError):
                continue
            rows = data.get("members") if isinstance(data, dict) else None
            if isinstance(rows, dict):
                self.members[path.stem] = rows

    def save(self) -> None:
        _atomic_write(self.people_path, self.items)
        self.groups_dir.mkdir(parents=True, exist_ok=True)
        for gid, rows in self.members.items():
            self._prune(gid, rows)
            _atomic_write(self.groups_dir / (gid + ".json"), {"members": rows})

    # ---------- 查询 ----------
    def get(self, user_id: str) -> Optional[Dict[str, Any]]:
        for item in self.items:
            if item.get("user_id") == user_id:
                return item
        for gid, rows in self.members.items():
            if user_id in rows:
                item = dict(rows[user_id])
                item["is_member"] = True
                item["group_id"] = gid
                return item
        return None

    def get_member(self, gid: str, user_id: str) -> Optional[Dict[str, Any]]:
        return (self.members.get(gid) or {}).get(user_id)

    # ---------- 互动 ----------
    def touch(self, user_id: str, nickname: str = "", scene: str = "c2c",
              gid: str = "") -> Dict[str, Any]:
        if scene == "group" and gid:
            return self.touch_member(gid, user_id, nickname)
        now = datetime.now().astimezone().isoformat()
        item = self._person(user_id)
        if item is None:
            item = {
                "user_id": user_id, "nickname": nickname or "",
                "tags": ["新认识"], "closeness": 30, "trust": 0,
                "last_seen": now, "notes": [], "privacy": "private",
                "permissions": ["all"] if (self.owner and user_id == self.owner) else [],
                "dnd": False, "dnd_until": "", "last_read_at": "",
            }
            self.items.append(item)
        else:
            item["last_seen"] = now
            if nickname and not item.get("nickname"):
                item["nickname"] = nickname
        item["closeness"] = _clamp(int(item.get("closeness", 30)) + 1)
        item.setdefault("trust", 0)
        item.setdefault("permissions",
                        ["all"] if (self.owner and item.get("user_id") == self.owner) else [])
        item.setdefault("dnd", False)
        item.setdefault("dnd_until", "")
        item.setdefault("last_read_at", "")
        return item

    def _person(self, user_id: str) -> Optional[Dict[str, Any]]:
        for item in self.items:
            if item.get("user_id") == user_id:
                return item
        return None

    def touch_member(self, gid: str, user_id: str, nickname: str = "") -> Dict[str, Any]:
        now = datetime.now().astimezone().isoformat()
        rows = self.members.setdefault(gid, {})
        item = rows.get(user_id)
        if item is None:
            item = {"user_id": user_id, "nickname": nickname or "",
                    "first_seen": now, "last_seen": now,
                    "msg_count": 0, "familiarity": 0,
                    "notes": [], "role": ""}
            rows[user_id] = item
        item["nickname"] = nickname or item.get("nickname") or ""
        item["last_seen"] = now
        item["msg_count"] = int(item.get("msg_count") or 0) + 1
        item["familiarity"] = min(100, int(item.get("familiarity") or 0) + 1)
        out = dict(item)
        out["is_member"] = True
        out["group_id"] = gid
        out["group_nickname"] = out.get("nickname") or ""
        person = self._person(user_id)
        if person is not None:
            # 同一个人已有全局身份：保留全局昵称/标签/亲近度，只合并群内统计。
            merged = dict(person)
            merged["is_member"] = True
            merged["group_id"] = gid
            merged["group_nickname"] = out.get("nickname") or ""
            merged["familiarity"] = out.get("familiarity", 0)
            merged["msg_count"] = out.get("msg_count", 0)
            merged["last_seen"] = out.get("last_seen") or merged.get("last_seen", "")
            return merged
        return out

    def adjust(self, user_id: str, closeness_delta: int = 0, trust_delta: int = 0,
               note: str = "", gid: str = "") -> Dict[str, Any]:
        item = self._person(user_id)
        if item is None and gid:
            member = self.get_member(gid, user_id)
            if member is not None:
                member["familiarity"] = max(0, min(100, int(member.get("familiarity") or 0)
                                                   + int(closeness_delta or 0)))
                if note:
                    notes = member.setdefault("notes", [])
                    notes.append(note[:120])
                    member["notes"] = notes[-12:]
                member["is_member"] = True
                member["group_id"] = gid
                return member
        if item is None:
            if gid:
                return {}
            item = self.touch(user_id)
        item["closeness"] = _clamp(int(item.get("closeness", 30)) + int(closeness_delta or 0))
        item["trust"] = max(-100, min(100, int(item.get("trust", 0)) + int(trust_delta or 0)))
        if note:
            notes = item.setdefault("notes", [])
            notes.append(note[:120])
            item["notes"] = notes[-12:]
        return item

    def note(self, user_id: str, nickname: str = "", tags: Optional[List[str]] = None,
             text: str = "", gid: str = "") -> Dict[str, Any]:
        item = self._person(user_id)
        if item is None and gid:
            item = self.get_member(gid, user_id)
            if item is not None:
                if nickname:
                    item["nickname"] = nickname[:24]
                if tags:
                    item["tags"] = list(dict.fromkeys((item.get("tags") or []) + list(tags)))[:8]
                if text:
                    notes = item.setdefault("notes", [])
                    notes.append(text[:120])
                    item["notes"] = notes[-12:]
                item["is_member"] = True
                item["group_id"] = gid
                return item
        if item is None:
            if gid:
                return {}
            item = self.touch(user_id)
        if nickname:
            item["nickname"] = nickname[:24]
        if tags:
            item["tags"] = list(dict.fromkeys((item.get("tags") or []) + list(tags)))[:8]
        if text:
            notes = item.setdefault("notes", [])
            notes.append(text[:120])
            item["notes"] = notes[-12:]
        return item

    # ---------- 免打扰 / 已读 ----------
    def blocked(self, user_id: str) -> bool:
        return (self.get(user_id) or {}).get("blocked") is True

    def set_blocked(self, user_id: str, blocked: bool) -> str:
        # 群成员也可以屏蔽；只把身份和昵称提升为全局档案，不授予命令权限。
        known = self.get(user_id) or {}
        item = self._person(user_id)
        if item is None:
            if not blocked:
                return "该用户未被屏蔽"
            item = self.touch(user_id, known.get("nickname") or "")
            # 屏蔽建立档案不触发 owner 的首次接触授权，只保留此前明确存在的权限。
            permissions = known.get("permissions")
            item["permissions"] = list(permissions) if isinstance(permissions, list) else []
        item["blocked"] = bool(blocked)
        self.save()
        return "%s：%s" % (item.get("nickname") or user_id, "已屏蔽，后续消息直接丢弃、不记录" if blocked else "已取消屏蔽")

    def muted(self, user_id: str) -> bool:
        item = self.get(user_id) or {}
        until = item.get("dnd_until") or ""
        if not item.get("dnd"):
            return False
        if not until:
            return True
        try:
            return datetime.fromisoformat(until) > datetime.now().astimezone()
        except ValueError:
            return True

    def mute(self, user_id: str, hours: float = 0) -> str:
        item = self._person(user_id) or self.touch(user_id)
        item["dnd"] = True
        item["dnd_until"] = ("" if not hours else
                             (datetime.now().astimezone()
                              + timedelta(hours=float(hours))).isoformat())
        self.save()
        return "%s：%s" % (item.get("nickname") or user_id[:8],
                          "永久静音" if not hours else "静音 %.1f 小时" % hours)

    def unmute(self, user_id: str) -> str:
        item = self._person(user_id)
        if not item:
            return "不认识这个人"
        item["dnd"] = False
        item["dnd_until"] = ""
        self.save()
        return "%s：取消静音" % (item.get("nickname") or user_id[:8])

    def mark_read(self, user_id: str) -> None:
        item = self._person(user_id)
        if not item:
            return
        item["last_read_at"] = datetime.now().astimezone().isoformat()
        self.save()

    def daily_drift(self) -> None:
        for item in self.items:
            item["closeness"] = _clamp(int(item.get("closeness", 30)) - 2)
            item.setdefault("trust", 0)

    def describe(self, user_id: str) -> str:
        item = self.get(user_id)
        if not item:
            return "你还不认识这个人。"
        if item.get("is_member"):
            return "群友：%s；熟悉度：%d；群：%s" % (
                item.get("nickname") or "有人", item.get("familiarity", 0),
                item.get("group_id", "")[:8])
        bits = []
        if item.get("nickname"):
            bits.append("名字：%s" % item["nickname"])
        if item.get("tags"):
            bits.append("标签：%s" % "、".join(item["tags"]))
        bits.append("亲近度：%d" % item.get("closeness", 0))
        if item.get("notes"):
            bits.append("记得：" + "；".join(item["notes"][-4:]))
        bits.append("信任：%d" % item.get("trust", 0))
        return "；".join(bits)

    # ---------- 群成员清理 ----------
    def _prune(self, gid: str, rows: Dict[str, Dict[str, Any]]) -> None:
        now = datetime.now().astimezone()
        cutoff = now - timedelta(days=self.MEMBER_RETENTION_DAYS)
        keep = []
        for uid, item in rows.items():
            if item.get("notes") or item.get("role"):
                keep.append((uid, item)); continue
            try:
                seen = datetime.fromisoformat(item.get("last_seen") or "")
            except ValueError:
                seen = now
            if seen >= cutoff:
                keep.append((uid, item))
        if len(keep) > self.MEMBER_LIMIT:
            keep.sort(key=lambda pair: (pair[1].get("familiarity", 0),
                                        pair[1].get("last_seen", "")), reverse=True)
            keep = keep[:self.MEMBER_LIMIT]
        rows.clear()
        rows.update(dict(keep))
