"""Offline and live policy upgrades preserve earlier work and active tickets."""

import fcntl
import hashlib
import json
import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch
from zipfile import ZipFile

from ag2_research.policy import FABLE, PROJECT, digest, profile, v5_profile
from ag2_research.queue import Queue, initialize
from ag2_research.upgrade import _replace, upgrade

OLD = "1" * 40
NEW = "2" * 40
PRIOR = b"prior session instructions\n"


def v3_profile():
    current = v5_profile()
    return {
        "schema": 3,
        "main": current["main"],
        "parallel_limit": 16,
        "pools": {"survey": 5, "analysis": 5, "discovery": 3, "review": 3},
        "borrow_unused_slots": True,
        "report_hours": 12,
        "heads": current["heads"],
        "paper_only": ["BULK_GENE_EXPRESSION"],
        "priority_percent": {"discovery": 50, "atlas": 25, "explanation": 15, "model": 10},
        "roles": current["roles"],
    }


class WheelTests(unittest.TestCase):
    def test_stale_v7_guide_is_absent_from_rebuilt_wheel(self):
        from setuptools import Distribution
        from setuptools.config.pyprojecttoml import read_configuration

        config = Path(__file__).resolve().parents[1] / "pyproject.toml"
        settings = read_configuration(config)["tool"]["setuptools"]
        # Setuptools requires project-relative source paths. Keep all build
        # products and metadata in a disposable fixture under the working directory.
        with tempfile.TemporaryDirectory(dir=".") as tmp:
            project = Path(tmp).resolve().relative_to(Path.cwd())
            source = project / "src"
            package = source / "ag2_research"
            package.mkdir(parents=True)
            (package / "__init__.py").touch()
            (package / "coordinator.md").write_text("current")
            (package / "session.md").write_text("previous")
            sources = source / "distributed_agents.egg-info/SOURCES.txt"
            sources.parent.mkdir()
            sources.write_text(f"{package}/session.md\n")
            build = project / "build"
            for stage in (build / "lib", build / "bdist/wheel"):
                stale = stage / "ag2_research/session.md"
                stale.parent.mkdir(parents=True)
                stale.write_text("obsolete")
            for skip in (False, True):
                dist = project / ("reused" if skip else "rebuilt")
                staging = build / ("reuse-bdist" if skip else "bdist")
                distribution = Distribution(dict(
                    name="distributed_agents", version="0.0.0", script_name="setup.py",
                    packages=["ag2_research"], package_dir={"": str(source)},
                    cmdclass=settings.get("cmdclass", {}),
                    include_package_data=settings["include-package-data"],
                    package_data=settings["package-data"],
                    exclude_package_data=settings.get("exclude-package-data", {}),
                    options={
                        "egg_info": dict(egg_base=str(source)),
                        "build": dict(build_base=str(build)),
                        "bdist": dict(bdist_base=str(staging), dist_dir=str(dist)),
                        "bdist_wheel": dict(skip_build=skip),
                    },
                ))
                distribution.run_command("bdist_wheel")
                with ZipFile(next(dist.glob("*.whl"))) as wheel:
                    self.assertEqual(wheel.read("ag2_research/coordinator.md"), b"current")
                    self.assertNotIn("ag2_research/session.md", wheel.namelist())
            self.assertEqual((build / "lib/ag2_research/session.md").read_text(), "obsolete")
            self.assertEqual((package / "session.md").read_text(), "previous")
            self.assertIn("scripts/smoke_wheel.py", sources.read_text().splitlines())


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
        self.new_guide = self.guide.read_bytes()
        self.new_profile = self.cfg.read_bytes()
        self.guide.write_bytes(PRIOR)
        self.install_profile(b'{"schema":1,"parallel_limit":12}\n')
        self.before = self.jobs.status()

    def install_profile(self, data):
        self.previous = data
        self.cfg.write_bytes(data)
        with sqlite3.connect(self.jobs.path) as db:
            db.execute("UPDATE meta SET value=? WHERE key='profile'", (digest(self.cfg),))

    def active_v3(self):
        previous = v3_profile()
        self.install_profile((json.dumps(previous, indent=2) + "\n").encode())
        with patch("ag2_research.queue.profile", return_value=previous):
            retry, fresh = self.jobs.claim(2)
        self.jobs.bind(retry["ticket"], "in-flight")
        return retry, fresh

    def contents(self, path=None):
        with closing(sqlite3.connect(path or self.jobs.path)) as db:
            return {
                "meta": dict(db.execute("SELECT key,value FROM meta")),
                "tasks": db.execute("SELECT rowid,* FROM tasks ORDER BY rowid").fetchall(),
                "attempts": db.execute("SELECT rowid,* FROM attempts ORDER BY rowid").fetchall(),
            }

    def migrate(self, *, live=False):
        return upgrade(self.root, OLD, NEW, PRIOR, live=live)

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
        previous = self.contents(backup / "jobs.sqlite3")
        current = self.contents()
        for table in ("tasks", "attempts"):
            self.assertEqual(previous[table], current[table])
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

    def test_preserves_approved_guide_edits_and_recovers_interrupted_rename(self):
        self.guide.write_text("local edits")

        def fail_once(path, data):
            if path == self.cfg and data != self.previous:
                raise OSError("injected rename failure")
            return _replace(path, data)

        with (
            patch("ag2_research.upgrade._replace", side_effect=fail_once),
            self.assertRaises(OSError),
        ):
            self.migrate()
        self.assertEqual(self.guide.read_text(), "local edits")
        self.assertEqual(self.jobs.status(), self.before)
        result = self.migrate()
        self.assertTrue(result["changed"])
        self.assertEqual((Path(result["backup"]) / "installed-guide.md").read_text(), "local edits")
        self.assertIn("settle TICKET", self.guide.read_text())

    def test_retry_preserves_edits_since_rollback_without_replacing_the_checkpoint(self):
        self.guide.write_bytes(b"first local guide")
        archive = self.root / "checkpoints" / f"policy-{OLD[:12]}-{NEW[:12]}"

        def fail_config(path, data):
            if path == self.cfg:
                raise OSError("configuration rename failed")
            _replace(path, data)

        def rollback():
            with (
                patch("ag2_research.upgrade._replace", side_effect=fail_config),
                self.assertRaisesRegex(OSError, "configuration rename"),
            ):
                self.migrate()

        rollback()
        snapshot = digest(archive / "jobs.sqlite3")
        edits = [b"edited after rollback", b"edited again"]
        self.guide.write_bytes(edits[0])
        rollback()
        self.assertEqual(self.guide.read_bytes(), edits[0])
        self.guide.write_bytes(edits[1])
        self.assertTrue(self.migrate()["changed"])
        self.assertEqual(self.guide.read_bytes(), self.new_guide)
        self.assertEqual(digest(archive / "jobs.sqlite3"), snapshot)
        self.assertEqual((archive / "AGENTS.md").read_bytes(), PRIOR)
        self.assertEqual((archive / "installed-guide.md").read_bytes(), b"first local guide")
        for contents in edits:
            name = f"installed-guide-{hashlib.sha256(contents).hexdigest()}.md"
            self.assertEqual((archive / name).read_bytes(), contents)

    def test_live_v2_preserves_existing_fable_and_retries_new_sonnet(self):
        previous = v3_profile()
        previous["schema"] = 2
        for role in ("survey", "inventory", "direction"):
            entry = previous["roles"][role]
            entry["fallback"] = entry.pop("second_fallback")
        self.install_profile(json.dumps(previous).encode())
        with sqlite3.connect(self.jobs.path) as db:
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

    def test_v6_missing_seal_fails_before_creating_an_archive(self):
        self.install_profile(json.dumps({**profile(), "schema": 6}).encode())
        manifest = self.root / "checkpoints/policy-v6.sha256"
        for missing in ("both", "pin", "manifest"):
            if missing == "pin":
                manifest.write_text(f"{digest(self.guide)}  AGENTS.md\n")
            if missing == "manifest":
                with self.jobs._transaction(write=True) as db:
                    db.execute("INSERT INTO meta VALUES('policy_v6_sha256', ?)", (digest(manifest),))
                manifest.unlink()
            before = self.contents()
            for live in (False, True):
                with self.subTest(missing=missing, live=live):
                    with self.assertRaisesRegex(ValueError, "v6 policy seal"):
                        self.migrate(live=live)
                    self.assertEqual(self.contents(), before)
                    self.assertEqual(self.guide.read_bytes(), PRIOR)
                    self.assertEqual(self.cfg.read_bytes(), self.previous)
                    self.assertFalse(any(manifest.parent.glob("policy-*-*")))

    def test_v6_migration_keeps_history_and_requires_prior_seal(self):
        old = {**profile(), "schema": 6}
        self.install_profile(json.dumps(old).encode())
        before = self.contents()
        host = self.root.parents[1] / "AGENTS.md"
        host.write_text("pinned host")
        manifest = self.root / "checkpoints/policy-v6.sha256"
        manifest.write_text(f"{digest(host)}  ../../AGENTS.md\n{digest(self.guide)}  AGENTS.md\n")
        with self.jobs._transaction(write=True) as db:
            db.execute("INSERT INTO meta VALUES('policy_v6_sha256', ?)", (digest(manifest),))
        host.write_text("unreviewed")
        with self.assertRaisesRegex(ValueError, "altered v6 policy"):
            self.migrate(live=True)
        host.write_text("pinned host")
        self.assertTrue(self.migrate(live=True)["changed"])
        self.assertEqual(self.contents()["meta"]["v6_revision"], OLD)
        for key in ("tasks", "attempts"):
            self.assertEqual(before[key], self.contents()[key])
        self.assertFalse(self.migrate(live=True)["changed"])

    def test_v5_guide_references_outside_inputs_without_a_correction(self):
        self.install_profile(json.dumps(v5_profile()).encode())
        host = self.root.parents[1] / "AGENTS.md"
        host.write_text("previous workspace")
        ref = "hypotheses/other.sha256"
        (self.root / ref).write_text(f"{digest(host)}  ../../AGENTS.md\n")
        backup = Path(self.migrate(live=True)["backup"])
        self.assertEqual(json.loads((backup / "workspace-refs.json").read_text()), {ref: digest(host)})
        self.assertEqual((backup / "workspace.md").read_bytes(), host.read_bytes())

    def test_live_v5_pins_prior_host_guide_and_preserves_holds(self):
        self.install_profile(json.dumps(v5_profile()).encode())
        self.jobs.hold(["fresh"], "decision")
        before = self.contents()
        host = self.root.parents[1] / "AGENTS.md"
        host.write_text("previous guide")
        ledger = self.root / "checkpoints/input-versions-v5.json"
        ledger.write_text(json.dumps([{"input": "../../AGENTS.md", "current": digest(host)}]))
        with self.jobs._transaction(write=True) as db:
            db.execute("INSERT INTO meta VALUES('input_versions_v5_sha256', ?)", (digest(ledger),))
        host.write_text("unreviewed")
        with self.assertRaisesRegex(ValueError, "unreviewed"):
            self.migrate(live=True)
        host.write_text("previous guide")
        result = self.migrate(live=True)
        self.assertEqual((Path(result["backup"]) / "workspace.md").read_bytes(), host.read_bytes())
        self.assertEqual(self.contents()["tasks"], before["tasks"])
        self.assertEqual(self.contents()["attempts"], before["attempts"])
        self.assertEqual(self.contents()["meta"]["v5_revision"], OLD)
        self.assertEqual(self.jobs.status()["counts"]["held"], 1)
        self.assertFalse(self.migrate(live=True)["changed"])

    def test_live_v4_preserves_claims_history_and_existing_model_orders(self):
        previous = {**v5_profile(), "schema": 4}
        self.install_profile(json.dumps(previous).encode())
        with patch("ag2_research.queue.profile", return_value=previous):
            item = self.jobs.claim()[0]
        self.jobs.bind(item["ticket"], "still-running")
        self.jobs.record_order({"id": "stable", "effective_kst": "2026-12-27T20:00:00+09:00",
                                "routes": {"analysis": [["gpt-6.3-astra", "high"]]}})
        orders = self.jobs.orders()
        before = self.contents()
        result = self.migrate(live=True)
        self.assertEqual(self.jobs.orders(), orders)
        self.assertEqual(self.contents()["meta"]["v4_revision"], OLD)
        self.assertEqual(self.contents()["tasks"], before["tasks"])
        self.assertEqual(self.contents()["attempts"], before["attempts"])
        self.assertEqual(self.contents(Path(result["backup"]) / "jobs.sqlite3"), before)
        self.assertFalse(self.migrate(live=True)["changed"])

    def test_live_v4_rejects_modified_policy(self):
        self.install_profile(json.dumps({**v5_profile(), "schema": 4, "parallel_limit": 18}).encode())
        with self.assertRaisesRegex(ValueError, "unchanged v4"):
            self.migrate(live=True)

    def test_live_v3_preserves_tickets_history_and_prior_migrations(self):
        retry, fresh = self.active_v3()
        legacy = {
            "v1_revision": "a" * 40,
            "v1_last_attempt_rowid": "0",
            "v2_revision": "b" * 40,
            "v2_last_attempt_rowid": "1",
            "last_report": "12345",
        }
        with sqlite3.connect(self.jobs.path) as db:
            db.executemany("INSERT INTO meta VALUES(?, ?)", legacy.items())
        earlier = self.root / "checkpoints" / f"policy-{'b' * 12}-{OLD[:12]}"
        earlier.mkdir()
        (earlier / "profile.json").write_bytes(b"earlier backup")
        before = self.contents()
        status = self.jobs.status()
        self.assertEqual(status["counts"], {"active": 2})
        with self.assertRaisesRegex(ValueError, "drain"):
            self.migrate()
        with (self.root / ".coordinator.lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            result = self.migrate(live=True)
            self.assertEqual(self.migrate(live=True), {"changed": False, "revision": NEW})

        self.assertEqual(result["previous_attempts_through"], 3)
        self.assertEqual(self.jobs.status(), {**status, "revision": NEW})
        backup = Path(result["backup"])
        self.assertEqual((earlier / "profile.json").read_bytes(), b"earlier backup")
        self.assertEqual((backup / "profile.json").read_bytes(), self.previous)
        self.assertEqual((backup / "AGENTS.md").read_bytes(), PRIOR)
        self.assertEqual(self.contents(backup / "jobs.sqlite3"), before)
        meta = {
            **before["meta"],
            "revision": NEW,
            "profile": digest(self.cfg),
            "v3_revision": OLD,
            "v3_last_attempt_rowid": "3",
        }
        self.assertEqual(self.contents(), {**before, "meta": meta})
        self.assertEqual(self.guide.read_bytes(), self.new_guide)
        self.assertEqual(self.cfg.read_bytes(), self.new_profile)
        current = json.loads(self.new_profile)
        self.assertEqual(current.pop("schema"), 7)
        self.assertCountEqual(
            current.pop("contribution_tracks"),
            ["discovery", "model", "method", "interpretation", "resource"],
        )
        prior = v3_profile()
        del prior["schema"], prior["priority_percent"]
        self.assertEqual(current["main"], prior["main"])
        self.assertEqual(current["parallel_limit"], 16)
        self.assertEqual(current["heads"], prior["heads"])
        self.assertEqual(current["report_hours"], prior["report_hours"])
        self.assertTrue(set(prior["roles"]) <= set(current["roles"]))

        self.jobs.bind(fresh["ticket"], "after-upgrade")
        self.assertEqual(self.jobs.fail(retry["ticket"], "failed", "mock")["state"], "queued")
        (last,) = self.jobs.claim()
        self.assertEqual(last["spawn"]["model"], FABLE)
        self.assertEqual(last["spawn"]["reasoning_effort"], "medium")
        self.assertFalse(self.migrate(live=True)["changed"])
        self.assertEqual(self.contents()["meta"], meta)
        self.assertEqual(self.contents(backup / "jobs.sqlite3"), before)

    def test_v3_rejects_altered_and_malformed_profiles_even_with_matching_digest(self):
        prior = v3_profile()
        changed = [
            {"priority_percent": {**prior["priority_percent"], "atlas": 24, "model": 11}},
            {"contribution_tracks": ["discovery"]},
            {"parallel_limit": 17},
            {"roles": {**prior["roles"], "survey": prior["roles"]["reading"]}},
            {"borrow_unused_slots": 1},
            {"schema": 3.0},
        ]
        invalid = [json.dumps({**prior, **fields}).encode() for fields in changed]
        invalid += [
            b'{"schema":2,' + json.dumps(prior).encode()[1:],
            b'{"schema":true}',
            b"[]",
            b"null",
            b"{",
        ]
        for data in invalid:
            with self.subTest(data=data[:80]):
                self.install_profile(data)
                before = self.contents()
                for live in (True, False):
                    with self.assertRaises(ValueError):
                        self.migrate(live=live)
                self.assertEqual(self.cfg.read_bytes(), data)
                self.assertEqual(self.guide.read_bytes(), PRIOR)
                self.assertEqual(self.contents(), before)
        self.assertFalse(any((self.root / "checkpoints").iterdir()))

    def test_v3_requires_pinned_profile_before_first_checkpoint(self):
        self.install_profile(json.dumps(v3_profile()).encode())
        self.cfg.write_bytes(self.previous + b"\n")
        with self.assertRaises(ValueError):
            self.migrate(live=True)
        self.assertEqual(self.cfg.read_bytes(), self.previous + b"\n")
        self.cfg.write_bytes(self.previous)
        self.assertFalse(any((self.root / "checkpoints").iterdir()))
        self.assertTrue(self.migrate()["changed"])

    def test_live_v3_rollback_holds_writer_lock_and_retry_keeps_later_work(self):
        _, fresh = self.active_v3()
        before = self.contents()
        writes = []

        def interrupt(path, data):
            with closing(sqlite3.connect(self.jobs.path, timeout=0)) as writer:
                with self.assertRaisesRegex(sqlite3.OperationalError, "locked"):
                    writer.execute("BEGIN IMMEDIATE")
            _replace(path, data)
            writes.append(path)
            if path == self.cfg and data == self.new_profile:
                raise OSError("interrupted after both renames")

        with (
            patch("ag2_research.upgrade._replace", side_effect=interrupt),
            self.assertRaisesRegex(OSError, "interrupted"),
        ):
            self.migrate(live=True)
        self.assertEqual(writes, [self.guide, self.cfg, self.cfg, self.guide])
        self.assertEqual(self.contents(), before)
        self.assertEqual(self.cfg.read_bytes(), self.previous)
        self.assertEqual(self.guide.read_bytes(), PRIOR)

        self.jobs.bind(fresh["ticket"], "bound-after-rollback")
        updated = self.jobs.status()
        # Reproduce a process exit just after the instructions were replaced.
        self.guide.write_bytes(self.new_guide)
        backup = Path(self.migrate(live=True)["backup"])
        self.assertEqual(self.contents(backup / "jobs.sqlite3"), before)
        self.assertEqual(self.jobs.status(), {**updated, "revision": NEW})

    def test_live_v3_interrupt_after_commit_leaves_new_files_and_allows_retry(self):
        self.active_v3()
        connect = sqlite3.connect

        class InterruptAfterCommit(sqlite3.Connection):
            def commit(self):
                super().commit()
                raise KeyboardInterrupt

        def interrupted_connection(path, **kwargs):
            if str(path).endswith("?mode=rw"):
                kwargs["factory"] = InterruptAfterCommit
            return connect(path, **kwargs)

        with (
            patch("ag2_research.upgrade.sqlite3.connect", side_effect=interrupted_connection),
            self.assertRaises(KeyboardInterrupt),
        ):
            self.migrate(live=True)
        self.assertEqual(self.migrate(live=True), {"changed": False, "revision": NEW})
        self.assertEqual(self.jobs.status()["counts"], {"active": 2})

    def test_live_v3_recovery_after_both_swaps_checks_original_checkpoint(self):
        self.active_v3()
        before = self.contents()
        with (
            patch("ag2_research.upgrade._replace", side_effect=OSError),
            self.assertRaises(OSError),
        ):
            self.migrate(live=True)
        (backup,) = (self.root / "checkpoints").iterdir()
        self.guide.write_bytes(self.new_guide)
        self.cfg.write_bytes(self.new_profile)
        for name in ("profile.json", "AGENTS.md", "jobs.sqlite3"):
            with self.subTest(name=name):
                path = backup / name
                saved = path.read_bytes()
                path.write_bytes(b"modified")
                with self.assertRaises((ValueError, sqlite3.DatabaseError)):
                    self.migrate(live=True)
                self.assertEqual(path.read_bytes(), b"modified")
                self.assertEqual(self.contents(), before)
                path.write_bytes(saved)
        self.assertTrue(self.migrate(live=True)["changed"])
        self.assertEqual(self.contents(backup / "jobs.sqlite3"), before)
        self.assertEqual(self.jobs.status()["counts"], {"active": 2})
