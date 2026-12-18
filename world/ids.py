# -*- coding: utf-8 -*-
"""给人和群发自增短 ID：人 #0007，群 #g0003。永不回收。"""
from __future__ import annotations

import json
from pathlib import Path
from typing import Dict, Optional, Tuple


class IdBox:
    def __init__(self, brain: Path):
        self.path = brain / "ids.json"
        self.people: Dict[str, int] = {}
        self.groups: Dict[str, int] = {}
        self.next_person = 1
        self.next_group = 1
        self.aliases: Dict[str, int] = {}
        self.load()

    def load(self) -> None:
        if not self.path.exists():
            return
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return
        self.people = {k: int(v) for k, v in (data.get("people") or {}).items()}
        self.groups = {k: int(v) for k, v in (data.get("groups") or {}).items()}
        self.next_person = int(data.get("next_person") or 1)
        self.next_group = int(data.get("next_group") or 1)
        self.aliases = {k: int(v) for k, v in (data.get("aliases") or {}).items()}
        self._repair()

    def _repair(self) -> None:
        if self.people:
            self.next_person = max(self.next_person, max(self.people.values()) + 1)
        if self.groups:
            self.next_group = max(self.next_group, max(self.groups.values()) + 1)

    def save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.path.write_text(json.dumps({
            "people": self.people,
            "groups": self.groups,
            "next_person": self.next_person,
            "next_group": self.next_group,
            "aliases": self.aliases,
        }, ensure_ascii=False, indent=2), encoding="utf-8")

    # ---------- 人 ----------
    def person_no(self, user_id: str) -> int:
        if not user_id:
            return 0
        if user_id in self.people:
            return self.people[user_id]
        if user_id in self.aliases:
            return self.aliases[user_id]
        number = self.next_person
        self.next_person += 1
        self.people[user_id] = number
        self.save()
        return number

    def person_code(self, user_id: str) -> str:
        return "#%04d" % self.person_no(user_id)

    def user_of(self, code: str) -> Optional[str]:
        code = (code or "").strip()
        if not code.startswith("#"):
            return None
        try:
            number = int(code[1:])
        except ValueError:
            return None
        for uid, num in self.people.items():
            if num == number:
                return uid
        return None

    # ---------- 群 ----------
    def group_no(self, gid: str) -> int:
        if not gid:
            return 0
        if gid in self.groups:
            return self.groups[gid]
        number = self.next_group
        self.next_group += 1
        self.groups[gid] = number
        self.save()
        return number

    def group_code(self, gid: str) -> str:
        return "#g%04d" % self.group_no(gid)

    def group_of(self, code: str) -> Optional[str]:
        code = (code or "").strip().lower()
        if not code.startswith("#g"):
            return None
        try:
            number = int(code[2:])
        except ValueError:
            return None
        for gid, num in self.groups.items():
            if num == number:
                return gid
        return None

    def bind_alias(self, old_id: str, new_id: str) -> None:
        if old_id in self.people:
            self.aliases[old_id] = self.people.pop(old_id)
        self.people[new_id] = self.aliases.get(old_id) or self.person_no(new_id)
        self.save()