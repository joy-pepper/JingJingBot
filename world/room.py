# -*- coding: utf-8 -*-
"""房间沙箱 + 家具/坐标。

安全：路径必须落在 room 下；名字以 . 开头的内部文件对模型不可见、不可操作。
"""
from __future__ import annotations

import json
import re
import shutil
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

MAX_FILENAME_LENGTH = 80
SAFE_NAME = re.compile(r"^[\w\u4e00-\u9fa5.\- ()（）\[\]]{1,%d}$" % MAX_FILENAME_LENGTH)
MAX_FILE_BYTES = 64 * 1024
MAX_TOTAL_BYTES = 5 * 1024 * 1024
MAX_FILES = 200

DEFAULT_ROOM = {"width": 1280, "height": 720, "background": "",
                "placeable": {"x": 0, "y": 0, "w": 1280, "h": 720}}
DEFAULT_CHARACTER = {"position": [640, 500], "icon": ""}
FURNITURE_DEFAULTS = {"position": [640, 360], "size": [100, 100],
                      "image": "", "is_show_contents": False}
MAX_CONTENTS_SHOWN = 10


class RoomError(Exception):
    pass


class Room:
    def __init__(self, root: Path):
        self.root = root
        self.root.mkdir(parents=True, exist_ok=True)
        self._budget = 0
        self.images = None
        from . import items as item_mod
        item_mod.ensure_ids(self.root)

    # ---------- 预算 ----------
    def begin_tick(self, budget_bytes: int) -> None:
        self._budget = budget_bytes

    @property
    def budget_left(self) -> int:
        return max(0, self._budget)

    # ---------- 路径 ----------
    @staticmethod
    def _parts(rel: str) -> List[str]:
        rel = (rel or "").strip().replace("\\", "/")
        return [p for p in rel.split("/") if p not in ("", ".")]

    @staticmethod
    def _hidden(parts: List[str]) -> bool:
        return any(p.startswith(".") for p in parts)

    def _safe(self, rel: str) -> Path:
        parts = self._parts(rel)
        if not parts:
            raise RoomError("路径不能为空")
        if self._hidden(parts):
            raise RoomError("这是房间的内部文件，不能碰")
        if len(parts) > 4:
            raise RoomError("目录最多四层")
        for part in parts:
            if not SAFE_NAME.match(part):
                raise RoomError("文件名里有不允许的字符：%s" % part)
        target = (self.root / Path(*parts)).resolve()
        root = self.root.resolve()
        if root != target and root not in target.parents:
            raise RoomError("越界了，那不是你的房间")
        return target

    def _internal(self, rel: str) -> Path:
        return (self.root / Path(*self._parts(rel))).resolve()

    # ---------- 读写 ----------
    def list_files(self) -> List[Dict[str, Any]]:
        out: List[Dict[str, Any]] = []
        for path in sorted(self.root.rglob("*")):
            rel = path.relative_to(self.root).as_posix()
            if self._hidden(rel.split("/")) or path.is_dir():
                continue
            try:
                stat = path.stat()
            except OSError:
                continue
            out.append({"path": rel, "size": stat.st_size,
                        "mtime": datetime.fromtimestamp(stat.st_mtime).strftime("%m-%d %H:%M")})
        return out

    def read(self, rel: str, limit: int = 6000) -> str:
        path = self._safe(rel)
        if path.suffix == ".item":
            raise RoomError("物品不能直接读，用 item_check 看")
        if not path.exists():
            raise RoomError("没有这个文件：%s" % rel)
        if path.is_dir():
            raise RoomError("那是目录")
        text = path.read_text(encoding="utf-8", errors="replace")
        if len(text) > limit:
            return text[:limit] + "\n……（后面还有，先看到这）"
        return text

    def write(self, rel: str, content: str, mode: str = "overwrite") -> str:
        path = self._safe(rel)
        if path.suffix == ".item":
            raise RoomError("不能自己造物品，也不能改物品文件")
        data = content or ""
        size = len(data.encode("utf-8"))
        if size > MAX_FILE_BYTES:
            raise RoomError("单个文件最多 64KB")
        if self._budget and size > self._budget:
            raise RoomError("这一轮写得够多了（还剩 %d 字节），先留着下次写" % self._budget)
        files = self.list_files()
        total = sum(int(f["size"]) for f in files)
        if not path.exists() and len(files) >= MAX_FILES:
            raise RoomError("房间里文件太多了（上限 %d）" % MAX_FILES)
        if total + size > MAX_TOTAL_BYTES:
            raise RoomError("房间装不下了（上限 5MB）")
        path.parent.mkdir(parents=True, exist_ok=True)
        if mode == "append" and path.exists():
            with path.open("a", encoding="utf-8") as fh:
                fh.write(data)
        else:
            path.write_text(data, encoding="utf-8")
        self._budget -= size
        return rel

    def delete(self, rel: str) -> str:
        path = self._safe(rel)
        self._guard_furniture(rel, "删")
        if not path.exists():
            raise RoomError("没有这个文件：%s" % rel)
        trash = self.root / ".trash" / datetime.now().strftime("%Y%m%d")
        trash.mkdir(parents=True, exist_ok=True)
        target = trash / (path.name + "." + datetime.now().strftime("%H%M%S"))
        shutil.move(str(path), str(target))
        return rel

    def mkdir(self, rel: str) -> str:
        path = self._safe(rel)
        path.mkdir(parents=True, exist_ok=True)
        return rel

    def move(self, src: str, dst: str) -> str:
        source = self._safe(src)
        target = self._safe(dst)
        self._guard_furniture(src, "移动")
        self._guard_furniture(dst, "移动")
        if (source.suffix == ".item") != (target.suffix == ".item"):
            raise RoomError("物品不能改成普通文件（会把内容露出来）")
        if not source.exists():
            raise RoomError("没有这个文件：%s" % src)
        # 物品文件各自保存独立实例，底层移动不能覆盖另一个物品。
        if source.suffix == ".item" and source != target and target.exists():
            raise RoomError("目标已存在物品：%s" % dst)
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.move(str(source), str(target))
        return dst

    def search(self, keyword: str, limit: int = 8) -> str:
        key = (keyword or "").strip()
        if not key:
            return "要说搜什么"
        hits = []
        for item in self.list_files():
            if str(item["path"]).endswith(".item"):
                continue
            path = self.root / str(item["path"])
            try:
                text = path.read_text(encoding="utf-8", errors="replace")
            except OSError:
                continue
            for number, line in enumerate(text.splitlines(), 1):
                if key in line:
                    hits.append("%s:%d  %s" % (item["path"], number, line.strip()[:100]))
                    if len(hits) >= limit:
                        return "\n".join(hits)
        return "\n".join(hits) if hits else "没找到"

    # ---------- 家具守卫 ----------
    def furniture_ancestor(self, rel: str) -> Optional[str]:
        """返回 rel 自己或最近的家具祖先。"""
        parts = self._parts(rel)
        for index in range(len(parts), 0, -1):
            candidate = "/".join(parts[:index])
            if (self.root / Path(*parts[:index]) / ".furniture").exists():
                return candidate
        return None

    def _guard_furniture(self, rel: str, action: str) -> None:
        rel_norm = "/".join(self._parts(rel))
        if self.furniture_ancestor(rel_norm) == rel_norm:
            raise RoomError("家具不能%s（%s）" % (action, rel_norm))
        prefix = rel_norm + "/"
        for furniture in self.furniture_dirs():
            if furniture.startswith(prefix):
                raise RoomError("这个目录里有家具，不能%s" % action)

    # ---------- 房间参数 ----------
    def room_info(self) -> Dict[str, Any]:
        info = dict(DEFAULT_ROOM)
        info["placeable"] = dict(DEFAULT_ROOM["placeable"])
        path = self.root / ".room"
        if path.exists():
            try:
                data = json.loads(path.read_text(encoding="utf-8"))
                if isinstance(data, dict):
                    info.update({k: data[k] for k in ("width", "height", "background")
                                 if k in data})
                    if isinstance(data.get("placeable"), dict):
                        info["placeable"] = data["placeable"]
            except (OSError, ValueError):
                pass
        if not info.get("placeable"):
            info["placeable"] = {"x": 0, "y": 0,
                                 "w": int(info["width"]), "h": int(info["height"])}
        return info

    def character_info(self) -> Dict[str, Any]:
        info = dict(DEFAULT_CHARACTER)
        info["position"] = list(DEFAULT_CHARACTER["position"])
        path = self.root / ".character"
        if path.exists():
            try:
                data = json.loads(path.read_text(encoding="utf-8"))
                if isinstance(data, dict):
                    info.update(data)
            except (OSError, ValueError):
                pass
        return info

    def save_room_info(self, info: Dict[str, Any]) -> None:
        (self.root / ".room").write_text(
            json.dumps(info, ensure_ascii=False, indent=2), encoding="utf-8")

    def save_character(self, info: Dict[str, Any]) -> None:
        (self.root / ".character").write_text(
            json.dumps(info, ensure_ascii=False, indent=2), encoding="utf-8")

    def ensure_scene_files(self) -> None:
        if not (self.root / ".room").exists():
            self.save_room_info(self.room_info())
        if not (self.root / ".character").exists():
            self.save_character(self.character_info())

    # ---------- 家具 ----------
    def furniture_dirs(self) -> List[str]:
        out = []
        for path in sorted(self.root.rglob(".furniture")):
            rel = path.parent.relative_to(self.root).as_posix()
            if self._hidden(rel.split("/")):
                continue
            out.append(rel)
        return out

    def _image_size(self, image: str) -> Optional[List[int]]:
        if not image or self.images is None:
            return None
        try:
            path = self.images.resolve(image, must_exist=True)
            from PIL import Image
            with Image.open(path) as img:
                return [int(img.width), int(img.height)]
        except Exception:
            return None

    def furniture_info(self, rel: str) -> Dict[str, Any]:
        info = dict(FURNITURE_DEFAULTS)
        info["position"] = list(FURNITURE_DEFAULTS["position"])
        info["size"] = list(FURNITURE_DEFAULTS["size"])
        path = self.root / Path(*self._parts(rel)) / ".furniture"
        explicit_size = False
        if path.exists():
            try:
                data = json.loads(path.read_text(encoding="utf-8"))
                if isinstance(data, dict):
                    info.update(data)
                    explicit_size = (isinstance(data.get("size"), list)
                                     and len(data.get("size") or []) == 2)
            except (OSError, ValueError):
                pass
        if not explicit_size:
            size = self._image_size(str(info.get("image") or ""))
            if size:
                info["size"] = size
        info["path"] = rel
        info["name"] = rel.split("/")[-1]
        return info

    def set_furniture_position(self, rel: str, x: float, y: float) -> Dict[str, Any]:
        info = self.furniture_info(rel)
        info["position"] = [x, y]
        data = {k: info[k] for k in ("position", "size", "image", "is_show_contents")
                if k in info}
        (self.root / Path(*self._parts(rel)) / ".furniture").write_text(
            json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
        return info

    # ---------- 坐标 ----------
    def placeable(self) -> Dict[str, float]:
        info = self.room_info()
        box = info.get("placeable") or {}
        return {"x": float(box.get("x", 0)), "y": float(box.get("y", 0)),
                "w": float(box.get("w", info["width"])),
                "h": float(box.get("h", info["height"]))}

    def clamp_character(self, x: float, y: float) -> Tuple[float, float]:
        """把角色中心限制在可放置区内，并留出半个身位。"""
        box = self.placeable()
        size = self.character_info().get("size") or [120, 120]
        hw, hh = float(size[0]) / 2, float(size[1]) / 2
        min_x, max_x = box["x"] + hw, box["x"] + box["w"] - hw
        min_y, max_y = box["y"] + hh, box["y"] + box["h"] - hh
        if min_x > max_x:
            min_x = max_x = (box["x"] + box["x"] + box["w"]) / 2
        if min_y > max_y:
            min_y = max_y = (box["y"] + box["y"] + box["h"]) / 2
        return (min(max(float(x), min_x), max_x),
                min(max(float(y), min_y), max_y))

    def _check_point(self, x: float, y: float) -> None:
        box = self.placeable()
        if not (box["x"] <= x <= box["x"] + box["w"]
                and box["y"] <= y <= box["y"] + box["h"]):
            raise RoomError("超出可放置范围：x %.0f-%.0f，y %.0f-%.0f" % (
                box["x"], box["x"] + box["w"], box["y"], box["y"] + box["h"]))

    def absolute_furniture(self, rel: str) -> Tuple[float, float]:
        info = self.furniture_info(rel)
        x, y = float(info["position"][0]), float(info["position"][1])
        parent = self.furniture_ancestor("/".join(self._parts(rel)[:-1]))
        if parent:
            px, py = self.absolute_furniture(parent)
            return px + x, py + y
        return x, y

    def item_absolute(self, item_rel: str, item_data: Dict[str, Any]) -> Optional[Tuple[float, float]]:
        pos = item_data.get("position")
        if not isinstance(pos, list) or len(pos) != 2:
            return None
        x, y = float(pos[0]), float(pos[1])
        parent = self.furniture_ancestor("/".join(self._parts(item_rel)[:-1]))
        if parent:
            px, py = self.absolute_furniture(parent)
            return px + x, py + y
        return x, y

    def set_item_position(self, item_rel: str, item_data: Dict[str, Any],
                          x: float, y: float) -> Tuple[float, float]:
        parent = self.furniture_ancestor("/".join(self._parts(item_rel)[:-1]))
        box = self.placeable()
        if parent:
            px, py = self.absolute_furniture(parent)
            abs_x, abs_y = px + x, py + y
            if not (box["x"] <= abs_x <= box["x"] + box["w"]
                    and box["y"] <= abs_y <= box["y"] + box["h"]):
                raise RoomError(
                    "超出可放置范围。注意：%s 里的物品坐标是相对家具中心 (%g,%g) 的，"
                    "允许 x %g~%g，y %g~%g" % (
                        parent, px, py,
                        box["x"] - px, box["x"] + box["w"] - px,
                        box["y"] - py, box["y"] + box["h"] - py))
        else:
            abs_x, abs_y = x, y
            self._check_point(abs_x, abs_y)
        item_data["position"] = [x, y]
        return abs_x, abs_y

    # ---------- 场景 ----------
    def scene(self) -> Dict[str, Any]:
        room = self.room_info()
        character = self.character_info()
        furniture = []
        for rel in self.furniture_dirs():
            info = self.furniture_info(rel)
            abs_x, abs_y = self.absolute_furniture(rel)
            contents = self._contents(rel, show_all=True)
            furniture.append({
                "path": rel,
                "name": info["name"],
                "position": [abs_x, abs_y],
                "local_position": info["position"],
                "size": info["size"],
                "image": info.get("image") or "",
                "show_contents": bool(info.get("is_show_contents")),
                "contents": contents["files"] + contents["dirs"],
            })
        furniture.sort(key=lambda f: (f["position"][1], f["position"][0]))

        items = []
        for row in self.list_files():
            rel = str(row["path"])
            if not rel.endswith(".item"):
                continue
            from . import items as item_mod
            data = item_mod.load(self.root / rel) or {}
            parent = self.furniture_ancestor("/".join(self._parts(rel)[:-1]))
            if parent and not self.furniture_info(parent).get("is_show_contents"):
                continue
            abs_pos = self.item_absolute(rel, data)
            if abs_pos is None:
                continue
            items.append({
                "path": rel,
                "name": data.get("name") or rel.rsplit("/", 1)[-1][:-5],
                "id": data.get("id"),
                "label": item_mod.label(data),
                "position": [abs_pos[0], abs_pos[1]],
                "local_position": data.get("position"),
                "image": data.get("image") or "",
                "size": data.get("size") or [100, 100],
                "parent": self.furniture_ancestor("/".join(self._parts(rel)[:-1])) or "",
            })
        return {"room": room, "character": character,
                "furniture": furniture, "items": items}

    def _contents(self, folder_rel: str, show_all: bool = False) -> Dict[str, Any]:
        root = self.root / Path(*self._parts(folder_rel)) if folder_rel else self.root
        files, dirs = [], []
        if not root.is_dir():
            return {"files": files, "dirs": dirs}
        for child in sorted(root.iterdir()):
            if child.name.startswith("."):
                continue
            rel = child.relative_to(self.root).as_posix()
            if child.is_dir():
                dirs.append(rel + "/")
            else:
                files.append(rel)
        if not show_all:
            files = files[:MAX_CONTENTS_SHOWN]
            dirs = dirs[:MAX_CONTENTS_SHOWN]
        return {"files": files, "dirs": dirs}

    def _direct(self, rel: str):
        root = self.root / Path(*self._parts(rel)) if rel else self.root
        if not root.is_dir():
            return []
        rows = []
        for child in sorted(root.iterdir()):
            if child.name.startswith("."):
                continue
            rows.append((child.name, child.is_dir()))
        return rows

    def _entry_line(self, rel: str, name: str, is_dir: bool,
                    indent: str = "", per_file: int = 40) -> str:
        if is_dir:
            count = len(self._direct(rel))
            kind = "家具" if self.furniture_ancestor(rel) == rel else "文件夹"
            return indent + "- %s/（%s，%d 项，可 check_room(\"%s\") 看）" % (
                name, kind, count, rel)
        if name.endswith(".item"):
            from . import items as item_mod
            data = item_mod.load(self.root / rel)
            if data is None:
                return indent + "- %s（物品损坏，无法读取短 ID）" % name
            desc = (data.get("description") or "（没有描述）").replace("\n", " ")[:per_file]
            bits = "%s（物品，%s）" % (item_mod.label(data), item_mod.describe(data))
            if name[:-5] != (data.get("name") or ""):
                bits += "｜文件：%s" % name
            pos = data.get("position")
            if isinstance(pos, list) and len(pos) == 2:
                bits += " (%g,%g)" % (pos[0], pos[1])
            else:
                bits += "（未摆放，可用 set_position 放进房间）"
            return indent + "- %s：%s" % (bits, desc)
        path = self.root / rel
        try:
            head = path.read_text(encoding="utf-8", errors="replace").splitlines()
            preview = (head[0][:per_file] if head else "").strip()
            size = path.stat().st_size
        except OSError:
            preview, size = "", 0
        return indent + "- %s（%dB）：%s" % (name, size, preview)

    def _children_text(self, rel: str, indent: str = "", per_file: int = 40) -> str:
        rows = self._direct(rel)
        shown = rows[:MAX_CONTENTS_SHOWN]
        lines = []
        for name, is_dir in shown:
            child_rel = rel + "/" + name if rel else name
            lines.append(self._entry_line(child_rel, name, is_dir, indent, per_file))
        if len(rows) > len(shown):
            lines.append(indent + "（共 %d 项，只显示前 %d 项，可 check_room(\"%s\") 看更多）" % (
                len(rows), MAX_CONTENTS_SHOWN, rel))
        return "\n".join(lines)

    def check_path(self, rel: str = "") -> str:
        from . import items as item_mod
        item_mod.ensure_ids(self.root)
        rel = (rel or "").strip()
        if not rel:
            return self.index_text()
        path = self._safe(rel)
        if not path.is_dir():
            raise RoomError("那是文件，用 read_room_file 看")
        if not path.exists():
            raise RoomError("没有这个目录：%s" % rel)
        norm = "/".join(self._parts(rel))
        lines = []
        if self.furniture_ancestor(norm) == norm:
            info = self.furniture_info(norm)
            lines.append("【家具】%s｜位置 %s｜尺寸 %s×%s｜图片：%s｜内容物可见：%s" % (
                norm, info["position"], info["size"][0], info["size"][1],
                info.get("image") or "（无）",
                "是" if info.get("is_show_contents") else "否"))
            lines.append("（里面物品的 position 是相对这家具中心的坐标，可以负）")
        else:
            lines.append("【目录】%s" % norm)
        children = self._children_text(norm)
        if children:
            lines.append(children)
        else:
            lines.append("（空目录）")
        return "\n".join(lines)

    def index_text(self, per_file: int = 40) -> str:
        from . import items as item_mod
        item_mod.ensure_ids(self.root)
        room = self.room_info()
        box = room.get("placeable") or {}
        lines = ["【房间】%s×%s，背景：%s，可放置区域：(%s,%s) %s×%s" % (
            room["width"], room["height"], room.get("background") or "（无）",
            box.get("x", 0), box.get("y", 0), box.get("w", room["width"]),
            box.get("h", room["height"]))]
        char = self.character_info()
        lines.append("【你】鲸鲸 (%s,%s)，图标：%s" % (
            char["position"][0], char["position"][1], char.get("icon") or "（无）"))

        furniture = sorted(
            self.furniture_dirs(),
            key=lambda rel: (self.absolute_furniture(rel)[1],
                             self.absolute_furniture(rel)[0]))
        if furniture:
            lines.append("【家具】")
            for rel in furniture:
                if self.furniture_ancestor("/".join(self._parts(rel)[:-1])):
                    continue
                info = self.furniture_info(rel)
                abs_x, abs_y = self.absolute_furniture(rel)
                line = "- %s (%g,%g)｜%s×%s" % (
                    info["name"], abs_x, abs_y, info["size"][0], info["size"][1])
                lines.append(line)
                if info.get("is_show_contents"):
                    children = self._children_text(rel, indent="  ", per_file=per_file)
                    lines.append(children if children else "  （空）")
                else:
                    lines.append("  （内容不可见，可 check_room(\"%s\") 看）" % rel)

        items = [row for row in self._direct("")
                 if not row[1] and row[0].endswith(".item")]
        if items:
            lines.append("【物品】")
            for name, _ in items:
                lines.append(self._entry_line(name, name, False, per_file=per_file))

        top_furniture = set(furniture)
        others = [(name, is_dir) for name, is_dir in self._direct("")
                  if not (not is_dir and name.endswith(".item"))
                  and name not in top_furniture]
        if others:
            lines.append("【其他】")
            for name, is_dir in others:
                if is_dir:
                    lines.append("- %s/" % name)
                    children = self._children_text(name, indent="  ", per_file=per_file)
                    if children:
                        lines.append(children)
                else:
                    lines.append(self._entry_line(name, name, False, per_file=per_file))

        lines.append("（内容不可见的家具、或者没展开的更深层内容，可以用 check_room(\"路径\") 继续看）")
        return "\n".join(lines)
