# -*- coding: utf-8 -*-
"""控制原语测试。"""
import sys
import unittest
import types
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from world.stack import (HANG, MAX_SESSION_DEPTH, MAX_WAIT, RETURN, WAIT,  # noqa: E402
                         Control, Session)


class TestControl(unittest.TestCase):
    def test_wait_clamps(self):
        c = Control()
        c.wait(999)
        self.assertEqual(c.signal, WAIT)
        self.assertEqual(c.seconds, MAX_WAIT)

    def test_hang_and_return(self):
        c = Control()
        c.hang("等人说话", "conv:1")
        self.assertEqual((c.signal, c.conv), (HANG, "conv:1"))
        c.reset()
        self.assertEqual(c.signal, "")
        c.return_(42)
        self.assertEqual((c.signal, c.value), (RETURN, 42))


class TestSessionTree(unittest.TestCase):
    def _session(self, kind="test"):
        job = types.SimpleNamespace(kind=kind)
        return Session(job=job)

    def test_finish_is_idempotent(self):
        s = self._session()
        s.finish(1)
        s.finish(2)
        self.assertEqual(s.phase, "finished")
        self.assertEqual(s.result, 1)

    def test_child_depth_limit(self):
        root = self._session()
        node = root
        for _ in range(MAX_SESSION_DEPTH - 1):
            child = self._session()
            node.spawn_child(child)
            node = child
        with self.assertRaises(RuntimeError):
            node.spawn_child(self._session())

    def test_child_finish_returns_to_parent(self):
        root = self._session()
        child = self._session()
        root.spawn_child(child)
        self.assertEqual(root.phase, "waiting_child")
        child.finish("ok")
        self.assertEqual(root.phase, "ready")
        self.assertEqual(root.result, "ok")
        self.assertIsNone(root.active_child)

    def test_name(self):
        s = self._session("game")
        s.scene = "group"
        self.assertEqual(s.name, "group")

    def test_accepts_job_id(self):
        s = self._session()
        s.job_id = "job-1"
        self.assertTrue(s.accepts(""))
        self.assertTrue(s.accepts("job-1"))
        self.assertFalse(s.accepts("job-2"))
