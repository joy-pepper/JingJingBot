import asyncio
import json
import os
from pathlib import Path
import tempfile
import time
import unittest
from unittest.mock import AsyncMock

from world.image_cleanup import QQ_RETENTION, cleanup_expired, project_rooms, scan_images
from world.imagestore import ImageError, ImageStore


class ImageCleanupTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.store = ImageStore(self.root / "image")
        self.room = self.root / "characters" / "whale" / "room"
        self.room.mkdir(parents=True)
        self.now = time.time()

    def temp_image(self, data, *, expired=True):
        meta = self.store.save_bytes(data, ".png", kind="qq")
        path = self.store.resolve(meta["path"])
        if expired:
            old = self.now - QQ_RETENTION - 60
            os.utime(path, (old, old))
        return path, meta

    def clean(self):
        return cleanup_expired(self.store, project_rooms(self.root, self.room),
                               scan_images(self.store), now=self.now)

    async def test_expiration_protects_room_references_but_ignores_history(self):
        history, meta = self.temp_image(b"history")
        recent, _ = self.temp_image(b"recent", expired=False)
        item, _ = self.temp_image(b"item")
        nested, _ = self.temp_image(b"nested")
        layout, _ = self.temp_image(b"layout")
        another_room = self.root / "characters" / "other" / "room"
        another_room.mkdir(parents=True)
        (another_room / "gift.item").write_text(json.dumps({
            "image": self.store.rel(item),
            "use_effect": {"spawn": {"item": {"image": self.store.rel(nested)}}},
        }), encoding="utf-8")
        (self.room / ".room").write_text(json.dumps({"background": self.store.rel(layout)}), encoding="utf-8")
        (self.room.parent / "history.txt").write_text("[图片 #%s]" % meta["id"], encoding="utf-8")
        self.assertEqual(self.clean()[:3], (1, 1, 0))
        self.assertFalse(history.exists())
        self.assertTrue(all(path.is_file() for path in (recent, item, nested, layout)))
        with self.assertRaisesRegex(ImageError, "没有这张图"):
            self.store.find("#" + meta["id"])

    async def test_same_hash_repairs_metadata_without_losing_caption(self):
        expired, meta = self.temp_image(b"duplicate")
        permanent = self.store.root / "items" / "copy.png"
        permanent.write_bytes(expired.read_bytes())
        meta["manual_desc"] = "缓存说明"
        self.store.save_meta(expired, meta)
        orphan, _ = self.temp_image(b"manually removed", expired=False)
        orphan.unlink()
        self.assertEqual(self.clean()[:3], (1, 1, 1))
        self.assertEqual(self.store.find("#" + meta["id"]), permanent)
        self.assertEqual(self.store.meta_of(permanent)["manual_desc"], "缓存说明")

    async def test_unreadable_room_file_skips_deletion(self):
        path, _ = self.temp_image(b"reserved")
        (self.room / "bad.item").write_text("{", encoding="utf-8")
        with self.assertRaisesRegex(ImageError, "无法检查房间图片引用"):
            self.clean()
        self.assertTrue(path.is_file())

    async def test_active_image_description_is_protected_until_it_finishes(self):
        path, _ = self.temp_image(b"describing")
        entered = asyncio.Event()
        finish = asyncio.Event()

        async def describe(_):
            entered.set()
            await finish.wait()
            return {"desc": "已识图"}

        self.store.vlm = AsyncMock(enabled=True, describe=describe)
        task = asyncio.create_task(self.store.describe(path))
        try:
            await asyncio.wait_for(entered.wait(), 1)
            self.assertEqual(self.clean()[:3], (0, 0, 0))
        finally:
            finish.set()
            await task
        self.assertEqual(self.clean()[:3], (1, 1, 0))
