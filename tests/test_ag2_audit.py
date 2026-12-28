"""Closed historical references must not mask future changes."""
import importlib.util
import json
import tempfile
import unittest
from pathlib import Path

from ag2_research.policy import PROJECT, digest
from ag2_research.queue import Queue, initialize
from ag2_research.upgrade import upgrade

src = Path(__file__).resolve().parents[1] / "scripts/ag2_workspace/audit_policy.py"
spec = importlib.util.spec_from_file_location("audit_policy", src)
audit = importlib.util.module_from_spec(spec)
spec.loader.exec_module(audit)


class AuditTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve() / "research" / PROJECT
        initialize(self.root, "a" * 40)
        self.q = Queue(self.root)
        (self.root / "checkpoints/audit-policy-v8.py").write_bytes(src.read_bytes())
        audit.init_policy(self.root)
        self.rel = "findings/input.md"
        self.live = self.root / self.rel
        self.original = self.root / "checkpoints/previous.md"
        self.original.write_text("registered")
        self.live.write_text("registered")
        self.complete("first")
        self.live.write_text("corrected")
        self.complete("later")
        self.versions = self.root / audit.VERSIONS
        self.rule = dict(references=["first"], input=self.rel, snapshot="checkpoints/previous.md",
                         registered=digest(self.original), current=digest(self.live), reason="errata")

    def complete(self, key):
        self.q.add([dict(id=key, role="analysis", question="test", heads=["CAGE"], inputs=[self.rel])])
        job = self.q.claim(job_id=key)[0]
        self.q.bind(job["ticket"], key)
        folder = Path(job["directory"])
        (folder / "report.md").write_text("receipt")
        (folder / "result.json").write_text(json.dumps(
            dict(summary="checked", disposition="report", sources=["local fixture"])))
        self.q.complete(job["ticket"])

    def register(self, *rules):
        self.versions.write_text(json.dumps(rules))
        return audit.audit(self.root, pin=digest(self.versions))

    def test_two_versions_and_unchanged_receipts(self):
        before = self.q.records()
        self.assertEqual(audit.audit(self.root), (2, [["first", self.rel]], []))
        ok = (2, [], [["first", self.rel]])
        self.assertEqual(self.register(self.rule), ok)
        self.assertEqual(audit.audit(self.root), ok)
        self.assertEqual(self.register(self.rule), ok)
        self.assertEqual(before, self.q.records())
        self.original.write_text("damaged")
        self.assertIn(["first", self.rel, "registered input"], audit.audit(self.root)[1])
        self.original.write_text("registered")
        self.live.write_text("unapproved")
        bad = audit.audit(self.root)[1]
        self.assertIn(["first", self.rel, "current input"], bad)
        self.assertIn(["later", self.rel], bad)
        self.live.write_text("corrected")
        (self.root / "experiments/first/1/report.md").write_text("changed")
        self.assertEqual(audit.audit(self.root)[1], [["first", "output"]])

    def test_editable_guide_does_not_change_profile_or_evidence_seal(self):
        (self.root / "AGENTS.md").write_text("Approved instructions")
        audit.init_policy(self.root)
        self.assertEqual(audit.audit(self.root)[0], 2)
        for name in ["config/profile.json", audit.POLICY]:
            path = self.root / name
            initial = path.read_bytes()
            path.write_bytes(initial + b" ")
            with self.assertRaises(ValueError):
                audit.audit(self.root)
            path.write_bytes(initial)
        (self.root / audit.POLICY).unlink()
        with self.assertRaisesRegex(ValueError, "missing"):
            audit.audit(self.root)

    def test_both_damaged_versions_raise_independent_alerts(self):
        self.register(self.rule)
        self.original.write_text("new")
        self.live.write_text("new")
        errors = audit.audit(self.root)[1]
        for kind in ("registered input", "current input"):
            self.assertIn(["first", self.rel, kind], errors)

    def test_only_pin_exact_reviewed_rules(self):
        self.versions.write_text(json.dumps([self.rule]))
        with self.assertRaises(ValueError):
            audit.audit(self.root)
        self.assertTrue(self.register(dict(self.rule, references=["other"]))[1])
        self.assertFalse(self.register(self.rule)[1])
        with self.assertRaises(ValueError):
            self.register(dict(self.rule, reason="new"))
        with self.assertRaises(ValueError):
            audit.audit(self.root)

    def test_reject_duplicate_and_linked_snapshots(self):
        with self.assertRaises(ValueError):
            self.register(self.rule, self.rule)
        with self.assertRaises(ValueError):
            self.register(dict(self.rule, snapshot="../other"))
        (self.root / "checkpoints/link").symlink_to(self.original)
        with self.assertRaises(ValueError):
            self.register(dict(self.rule, snapshot="checkpoints/link"))

    def test_previous_root_instructions_checked_in_both_locations(self):
        doc = self.root.parents[1] / "AGENTS.md"
        doc.write_text("updated")
        name = "checkpoints/inputs.sha256"
        (self.root / name).write_text(f"{digest(self.original)}  ../../AGENTS.md\n")
        rule = dict(self.rule, input="../../AGENTS.md", references=[name], current=digest(doc))
        self.assertFalse(self.register(self.rule, rule)[1])
        doc.write_text("unreviewed")
        self.assertEqual(audit.audit(self.root)[1], [[name, "../../AGENTS.md", "current input"]])

    def test_archive_chain_uses_the_next_known_revision(self):
        meta = {"v1_revision": "a"*40, "v4_revision": "b"*40, "revision": "c"*40}
        names = audit.snapshots(self.root, meta)
        self.assertEqual(names["inputs.sha256"].name, "policy-" + "a"*12 + "-" + "b"*12)
        self.assertEqual(names["policy-v4.sha256"].name, "policy-" + "b"*12 + "-" + "c"*12)

    def test_historical_guide_checks_are_limited_to_recorded_editions(self):
        root = self.root.parents[1] / "history" / "research" / PROJECT
        earlier, old, new = ("c" * 40, "d" * 40, "e" * 40)
        initialize(root, old)
        guide = root / "AGENTS.md"
        previous = root / "checkpoints" / f"policy-{earlier[:12]}-{old[:12]}"
        previous.mkdir()
        prior = previous / "AGENTS.md"
        prior.write_text("earlier release")
        guide.write_text("v7 release")
        released = guide.read_bytes()
        seal = root / "checkpoints/policy-v7.sha256"
        seal.write_text(f"{digest(guide)}  AGENTS.md\n")
        with Queue(root)._transaction(write=True) as db:
            db.executemany("INSERT INTO meta VALUES(?,?)", (
                ("v6_revision", earlier), ("policy_v7_sha256", digest(seal)),
            ))
        artifact = root / "findings/fixture.md"
        artifact.write_text("fixture")
        ref = "hypotheses/freeze.sha256"
        (root / ref).write_text(f"{digest(prior)}  AGENTS.md\n{digest(artifact)}  findings/fixture.md\n")
        guide.write_text("local v7")
        local = "checkpoints/other.sha256"
        (root / local).write_text(f"{digest(guide)}  AGENTS.md\n")
        backup = Path(upgrade(root, old, new, released, live=True)["backup"])
        (root / "checkpoints/audit-policy-v8.py").write_bytes(src.read_bytes())
        audit.init_policy(root)
        guide.write_text("edited v8")
        self.assertEqual(audit.audit(root), (0, [], []))

        artifact.write_text("changed")
        self.assertEqual(audit.audit(root)[1], [[ref, "findings/fixture.md"]])
        artifact.write_text("fixture")
        installed = backup / "installed-guide.md"
        fake = root / "checkpoints/policy-111111111111-222222222222"
        fake.mkdir()
        installed.rename(fake / "AGENTS.md")
        self.assertEqual(audit.audit(root)[1], [[local, "AGENTS.md"]])
        installed.symlink_to(fake / "AGENTS.md")
        self.assertEqual(audit.audit(root)[1], [[local, "AGENTS.md"]])
        installed.unlink()
        (fake / "AGENTS.md").rename(installed)
        prior.write_text("corrupted")
        self.assertEqual(audit.audit(root)[1], [[ref, "AGENTS.md"]])

    def test_fresh_guide_upgrade_preserves_ordinary_manifest_without_a_predecessor(self):
        root = self.root.parents[1] / "fresh" / "research" / PROJECT
        old, new = "d" * 40, "e" * 40
        initialize(root, old)
        guide = root / "AGENTS.md"
        released = guide.read_bytes()
        (root / "checkpoints/audit-policy-v8.py").write_bytes(src.read_bytes())
        pin = audit.init_policy(root)
        guide.write_text("local instructions")
        ref = "hypotheses/inputs.sha256"
        (root / ref).write_text(f"{digest(guide)}  AGENTS.md\n")
        upgrade(root, old, new, released)
        guide.write_text("new local instructions")
        self.assertEqual(audit.init_policy(root), pin)
        self.assertEqual(audit.audit(root), (0, [], []))
        (root / ref).write_text(f"{'0' * 64}  AGENTS.md\n")
        self.assertEqual(audit.audit(root)[1], [[ref, "AGENTS.md"]])

    def test_approved_v7_guide_upgrade_keeps_earlier_seal_and_active_receipts(self):
        root = self.root.parents[1] / "other" / "research" / PROJECT
        old, new = "a" * 40, "b" * 40
        initialize(root, old)
        guide = root / "AGENTS.md"
        guide.write_text("old guide")
        released = guide.read_bytes()
        queue = Queue(root)
        queue.add([dict(id="live", role="analysis", question="fixture", heads=["CAGE"])])
        queue.claim()
        original = queue.status()
        seal = root / "checkpoints/policy-v7.sha256"
        seal.write_text(f"{digest(guide)}  AGENTS.md\n{digest(root / 'config/profile.json')}  config/profile.json\n")
        with queue._transaction(write=True) as db:
            db.execute("INSERT INTO meta VALUES('policy_v7_sha256',?)", (digest(seal),))
        guide.write_text("approved local update")
        result = upgrade(root, old, new, released, live=True)
        self.assertEqual((Path(result["backup"]) / "installed-guide.md").read_text(), "approved local update")
        self.assertEqual(queue.status(), {**original, "revision": new})
        self.assertIn("settle TICKET", guide.read_text())
        current = guide.read_bytes()
        (root / "checkpoints/audit-policy-v8.py").write_bytes(src.read_bytes())
        audit.init_policy(root)
        guide.write_text("another approved local edit")
        self.assertFalse(upgrade(root, old, new, released, live=True)["changed"])
        self.assertEqual(guide.read_text(), "another approved local edit")
        self.assertEqual(audit.audit(root)[1], [])
        upgrade(root, new, "c" * 40, current, live=True)
        self.assertEqual(audit.audit(root)[1], [])
        (Path(result["backup"]) / "AGENTS.md").write_text("altered archive")
        self.assertIn(["checkpoints/policy-v7.sha256", "AGENTS.md"], audit.audit(root)[1])
