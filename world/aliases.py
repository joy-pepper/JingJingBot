# -*- coding: utf-8 -*-
"""把某个渠道里的身份绑到通讯录里的某个人。"""
from __future__ import annotations

import json
from pathlib import Path
from typing import Dict, Optional


class AliasBox:
    def __init__(self, brain: Path):
        self.path = brain / "aliases.json"
        self.data: Dict[str, str] = {}
        if self.path.exists():
            try:
                self.data = json.loads(self.path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                self.data = {}

    def save(self) -> None:
        self.path.write_text(json.dumps(self.data, ensure_ascii=False, indent=2),
                             encoding="utf-8")

    def resolve(self, identity: str) -> str:
        return self.data.get(identity) or identity

    def bind(self, identity: str, target: str) -> None:
        self.data[identity] = target
        self.save()

    def unbind(self, identity: str) -> None:
        self.data.pop(identity, None)
        self.save()
