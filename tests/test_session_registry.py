# -*- coding: utf-8 -*-
"""SessionRegistry：token 路由、pending resume、stale 丢弃。"""
from __future__ import annotations

import sys
import types
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from world.session_registry import SessionRegistry  # noqa: E402
from world.stack import Session  # noqa: E402


def make_session(job_id="j1"):
    job = types.SimpleNamespace(kind="game", coalesce="game")
    s = Session(job=job)
    s.job_id = job_id
    return s


class TestSessionRegistry(unittest.TestCase):
    def test_resume_wakes_registered_session(self):
        reg = SessionRegistry()
        s = make_session()
        reg.register("t1", s)
        self.assertTrue(reg.resume("t1", "note", "j1"))
        self.assertEqual(s.note, "note")
        self.assertTrue(s.wait_event.is_set())

    def test_pending_resume_before_register(self):
        reg = SessionRegistry()
        self.assertFalse(reg.resume("t1", "early", "j1"))
        s = make_session()
        reg.register("t1", s)
        pending = reg.take_pending("t1")
        self.assertTrue(pending.pop("at"))
        self.assertEqual(pending, {"note": "early", "job_id": "j1"})

    def test_stale_early_resume_cannot_replace_matching_resume(self):
        reg = SessionRegistry()
        reg.resume("t1", "fresh", "j1")
        reg.resume("t1", "stale", "j2")
        pending = reg.take_pending("t1", "j1")
        self.assertTrue(pending.pop("at"))
        self.assertEqual(pending, {"note": "fresh", "job_id": "j1"})
        self.assertIsNone(reg.take_pending("t1", "j2"))

    def test_stale_resume_does_not_wake(self):
        reg = SessionRegistry()
        s = make_session("j1")
        reg.register("t1", s)
        self.assertFalse(reg.resume("t1", "bad", "j2"))
        self.assertFalse(s.wait_event.is_set())

    def test_unregister(self):
        reg = SessionRegistry()
        s = make_session()
        reg.register("t1", s)
        reg.unregister("t1", s)
        self.assertFalse(reg.resume("t1", "late", "j1"))

    def test_discard_session_removes_only_its_routes_and_early_resumes(self):
        reg = SessionRegistry()
        session = make_session("j1")
        session.control.wait_for_event("early")
        reg.register("registered", session)
        reg.resume("early", "mine", "j1")
        reg.resume("early", "another job", "j2")
        reg.resume("early", "legacy untagged")
        reg.resume("already-delivered", "mine too", "j1")
        reg.discard_session(session)
        self.assertNotIn("registered", reg.waiting)
        self.assertNotIn("already-delivered", reg.pending)
        self.assertEqual(reg.pending, {"early": {"j2": "another job"}})

    def test_finished_session_cannot_be_woken(self):
        reg = SessionRegistry()
        session = make_session()
        reg.register("t1", session)
        session.abort("closed")
        self.assertFalse(reg.resume("t1", "late", "j1"))
        self.assertFalse(session.wait_event.is_set())


if __name__ == "__main__":
    unittest.main(verbosity=2)
