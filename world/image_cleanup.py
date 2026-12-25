"""清理 QQ 临时图片及已无原图的元数据。"""
import asyncio
import json
import logging
import os
import re
import stat
import threading
import time
from collections import defaultdict
from pathlib import Path

from .imagestore import ALLOWED_EXT, ImageError

log = logging.getLogger("world.images")
CHECK_INTERVAL = 24 * 60 * 60
QQ_RETENTION = 7 * CHECK_INTERVAL
SHA256 = re.compile(r"[0-9a-f]{64}")
ROOM_FIELDS = {".room": "background", ".character": "icon", ".furniture": "image"}


def _walk_error(error):
    raise error


def _files(root):
    for directory, _, names in os.walk(root, onerror=_walk_error):
        for name in names:
            path = Path(directory) / name
            if not path.is_symlink():
                yield path


def project_rooms(project, active):
    # 同一个图片仓可能被多个角色房间使用，扫描时重新发现房间。
    candidates = (active, project / "room", project / "data" / "demo" / "room",
                  *(folder / "room" for folder in (project / "characters").glob("*")))
    return tuple(dict.fromkeys(path.resolve() for path in candidates if path.is_dir()))


def _item_images(item):
    while isinstance(item, dict):
        yield item.get("image")
        effect = item.get("use_effect")
        spawn = effect.get("spawn") if isinstance(effect, dict) else None
        item = spawn.get("item") if isinstance(spawn, dict) else None


def _room_images(store, rooms):
    protected = set()
    for room in rooms:
        for path in _files(room):
            field = ROOM_FIELDS.get(path.name) or ("image" if path.suffix == ".item" else "")
            if not field:
                continue
            try:
                data = json.loads(path.read_text(encoding="utf-8-sig"))
                if not isinstance(data, dict):
                    raise ValueError("应为 JSON 对象")
            except (OSError, ValueError) as exc:
                raise ImageError("无法检查房间图片引用：%s（%s）" % (path, exc)) from exc
            values = _item_images(data) if path.suffix == ".item" else (data.get(field),)
            for value in values:
                if isinstance(value, str) and value.strip():
                    try:
                        protected.add(store.resolve(value))
                    except ImageError:
                        continue
    return protected


def scan_images(store, stopped=None):
    """在后台线程计算内容哈希；删除前再核对当前房间引用。"""
    originals = defaultdict(list)
    files = {}
    metadata = []
    for root in dict.fromkeys((store.root, *store.mounts.values())):
        for path in _files(root):
            if stopped is not None and stopped.is_set():
                return {}, {}, []
            if root == store.root and path.suffix == ".meta":
                metadata.append(path)
            if path.suffix.lower() not in ALLOWED_EXT:
                continue
            info = path.stat()
            if not stat.S_ISREG(info.st_mode):
                continue
            files[path] = info
            originals[store.hash_of(path)].append(path)
    return files, originals, metadata


def _stored_path(store, meta):
    value = meta.get("path")
    if isinstance(value, str):
        try:
            return store.resolve(value)
        except ImageError:
            pass
    return None


def _cleanup_meta(store, originals, removed, metadata):
    deleted = repaired = 0
    central = store.root / ".meta"
    if central.is_symlink():
        return deleted, repaired
    for path in metadata:
        legacy_image = path.with_suffix("")
        if path.parent == central:
            digest = path.stem
            if not SHA256.fullmatch(digest):
                continue
        elif legacy_image.suffix.lower() not in ALLOWED_EXT or legacy_image.is_file():
            continue
        else:
            digest = ""
        try:
            meta = json.loads(path.read_text(encoding="utf-8-sig"))
            if not isinstance(meta, dict):
                continue
            stored = _stored_path(store, meta)
            digest = digest or meta.get("sha256")
            if stored is not None and stored.is_file():
                # 新收到的图片可能在后台扫描之后才写入。
                if not digest or store.hash_of(stored) == digest:
                    continue
            if isinstance(digest, str):
                alternate = next((p for p in originals.get(digest, ())
                                  if p not in removed and p.is_file()
                                  and store.hash_of(p) == digest), None)
            else:
                alternate = None
            if alternate is not None:
                meta["path"] = store.rel(alternate)
                canonical = central / (digest + ".meta")
                if canonical.is_symlink() or (path != canonical and canonical.exists()):
                    continue
                meta["sha256"] = digest
                canonical.write_text(json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf-8")
                repaired += 1
                if path == canonical:
                    continue
            elif isinstance(meta.get("path"), str) and meta["path"].startswith("mod:") and stored is None:
                # 模组未挂载时无法确认资产是否存在，保留记录。
                continue
            path.unlink(missing_ok=True)
            deleted += 1
        except (OSError, ValueError):
            log.warning("图片元数据清理跳过：%s", path.name)
    return deleted, repaired


def cleanup_expired(store, rooms, scanned, *, now=None):
    # 此阶段在事件循环内执行，与物品和房间写入保持同步。
    files, originals, metadata = scanned
    protected = _room_images(store, rooms)
    cutoff = (time.time() if now is None else now) - QQ_RETENTION
    removed = set()
    for path, info in files.items():
        if (path.parent != store.root / "qq_temp" or info.st_mtime >= cutoff
                or path in protected or store.is_describing(path)):
            continue
        try:
            current = path.lstat()
            if (not stat.S_ISREG(current.st_mode)
                    or (current.st_mtime_ns, current.st_size, current.st_ino)
                    != (info.st_mtime_ns, info.st_size, info.st_ino)):
                continue
            path.unlink()
            removed.add(path)
            # 旧版元数据可能保存在图片旁边，统一交给下面的元数据扫描。
        except OSError:
            log.warning("QQ 临时图片清理跳过：%s", path.name)
    deleted, repaired = _cleanup_meta(store, originals, removed, metadata)
    return len(removed), deleted, repaired, sum(files[path].st_size for path in removed)


async def cleanup_loop(store, project, active_room):
    stopped = threading.Event()
    try:
        while True:
            try:
                revision = store.revision
                scanned = await asyncio.to_thread(scan_images, store, stopped)
                if revision != store.revision:
                    # 后台扫描时有新图或元数据入库，重新建立快照再决定孤立记录。
                    await asyncio.sleep(60)
                    continue
                images, meta, repaired, size = cleanup_expired(
                    store, project_rooms(project, active_room), scanned)
                if images or meta or repaired:
                    log.info("图片清理完成：QQ 临时图片 %d 张，孤立元数据 %d 份，恢复关联 %d 份，释放图片 %d 字节",
                             images, meta, repaired, size)
            except (OSError, ImageError):
                log.exception("图片清理跳过")
            await asyncio.sleep(CHECK_INTERVAL)
    finally:
        stopped.set()
