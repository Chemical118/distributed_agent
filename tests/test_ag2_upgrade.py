"""Offline upgrades and live v2 route changes preserve earlier work."""

import fcntl
import json
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from ag2_research.policy import FABLE, PROJECT, digest, profile
from ag2_research.queue import Queue, initialize
from ag2_research.upgrade import upgrade

OLD = "1" * 40
NEW = "2" * 40
PRIOR = b"prior session instructions\n"


class UpgradeTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name) / "research" / PROJECT
        initialize(self.root, OLD)
        self.jobs = Queue(self.root)
        self.jobs.add(
            [
                {"id": key, "heads": ["CAGE"], "question": "Mock", "role": "survey"}
                for key in ("retry", "fresh")
            ]
        )
        (first,) = self.jobs.claim()
        self.jobs.bind(first["ticket"], "mock")
        self.jobs.fail(first["ticket"], "failed", "mock")
        self.guide = self.root / "AGENTS.md"
        self.cfg = self.root / "config/profile.json"
        self.previous = b'{"schema":1,"parallel_limit":12}\n'
        self.cfg.write_bytes(self.previous)
        self.guide.write_bytes(PRIOR)
        with sqlite3.connect(self.jobs.path) as db:
            db.execute("UPDATE meta SET value=? WHERE key='profile'", (digest(self.cfg),))
        self.before = self.jobs.status()

    def migrate(self):
        return upgrade(self.root, OLD, NEW, PRIOR)

    def test_preserves_and_rebinds_only_new_receipts(self):
        with self.assertRaisesRegex(ValueError, "migrate"):
            self.jobs.claim()
        result = self.migrate()
        after = self.jobs.status()
        self.assertEqual(after, {**self.before, "revision": NEW})
        self.assertEqual(result["previous_attempts_through"], 1)
        backup = Path(result["backup"])
        self.assertEqual((backup / "profile.json").read_bytes(), self.previous)
        self.assertEqual((backup / "AGENTS.md").read_bytes(), PRIOR)
        for table in ("tasks", "attempts"):
            with (
                sqlite3.connect(backup / "jobs.sqlite3") as old,
                sqlite3.connect(self.jobs.path) as new,
            ):
                sql = f"select * from {table} order by rowid"
                self.assertEqual(old.execute(sql).fetchall(), new.execute(sql).fetchall())
        self.assertEqual(json.loads(self.cfg.read_bytes()), profile())
        self.assertFalse(self.migrate()["changed"])
        initialize(self.root, NEW)
        (again,) = self.jobs.claim()
        self.assertEqual(again["id"], "retry")
        self.assertEqual(again["spawn"]["model"], "anthropic/claude-sonnet-5-5")
        self.assertEqual(again["spawn"]["reasoning_effort"], "xhigh")
        self.jobs.fail(again["ticket"], "failed", "mock")
        (again,) = self.jobs.claim()
        self.assertEqual(again["spawn"]["model"], FABLE)
        self.assertEqual(again["spawn"]["reasoning_effort"], "medium")
        self.jobs.fail(again["ticket"], "failed", "mock")
        self.assertEqual(self.jobs.status()["counts"], {"failed": 1, "queued": 1})

    def test_busy_coordinator_and_unclosed_ticket(self):
        with (self.root / ".coordinator.lock").open("a") as f:
            fcntl.flock(f, fcntl.LOCK_EX)
            with self.assertRaisesRegex(ValueError, "coordinator"):
                self.migrate()
        with sqlite3.connect(self.jobs.path) as db:
            db.execute("UPDATE attempts SET ended=NULL")
        with self.assertRaisesRegex(ValueError, "drain"):
            self.migrate()
        self.assertEqual(self.guide.read_bytes(), PRIOR)
        self.assertEqual(self.cfg.read_bytes(), self.previous)

    def test_refuses_local_edits_and_recovers_interrupted_rename(self):
        self.guide.write_text("local edits")
        with self.assertRaises(ValueError):
            self.migrate()
        self.assertEqual(self.guide.read_text(), "local edits")
        self.guide.write_bytes(PRIOR)
        from ag2_research.upgrade import _replace

        def fail_once(path, data):
            if path == self.cfg and data != self.previous:
                raise OSError("injected rename failure")
            return _replace(path, data)

        with (
            patch("ag2_research.upgrade._replace", side_effect=fail_once),
            self.assertRaises(OSError),
        ):
            self.migrate()
        self.assertEqual(self.guide.read_bytes(), PRIOR)
        self.assertEqual(self.jobs.status(), self.before)
        self.assertTrue(self.migrate()["changed"])

    def test_live_v2_preserves_existing_fable_and_retries_new_sonnet(self):
        previous = profile()
        previous["schema"] = 2
        for role in ("survey", "inventory", "direction"):
            entry = previous["roles"][role]
            entry["fallback"] = entry.pop("second_fallback")
        self.cfg.write_text(json.dumps(previous))
        with sqlite3.connect(self.jobs.path) as db:
            db.execute("UPDATE meta SET value=? WHERE key='profile'", (digest(self.cfg),))
            db.execute("INSERT INTO meta VALUES('v1_revision','legacy')")
            db.execute("UPDATE tasks SET attempts=2,state='active' WHERE id='retry'")
            db.execute(
                "INSERT INTO attempts(ticket,task,number,model,effort,started) VALUES('prior','retry',2,?,'medium',100)",
                (FABLE,),
            )
        before = self.jobs.status()
        with (self.root / ".coordinator.lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            self.assertTrue(upgrade(self.root, OLD, NEW, PRIOR, live=True)["changed"])
            self.assertFalse(upgrade(self.root, OLD, NEW, PRIOR, live=True)["changed"])
        self.assertEqual(self.jobs.status(), {**before, "revision": NEW})
        self.assertEqual(self.jobs.fail("prior", "failed", "legacy")["state"], "failed")
        (first,) = self.jobs.claim()
        self.assertEqual(first["id"], "fresh")
        self.jobs.fail(first["ticket"], "failed", "test")
        (second,) = self.jobs.claim()
        self.assertEqual(second["spawn"]["model"], "anthropic/claude-sonnet-5-5")
        with sqlite3.connect(self.jobs.path) as db:
            meta = dict(db.execute("SELECT key,value FROM meta"))
            self.assertEqual(meta["v1_revision"], "legacy")
            self.assertEqual(meta["v2_revision"], OLD)

    def test_no_live_change_to_runtime_limits(self):
        with self.assertRaisesRegex(ValueError, "unchanged v2"):
            upgrade(self.root, OLD, NEW, PRIOR, live=True)
        self.assertEqual(self.jobs.status(), self.before)
