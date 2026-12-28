"""Closed historical references must not mask future changes."""
import importlib.util
import json
import tempfile
import unittest
from pathlib import Path

from ag2_research.policy import PROJECT, digest
from ag2_research.queue import Queue, initialize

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
        (self.root / "checkpoints/audit-policy-v7.py").write_bytes(src.read_bytes())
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

    def test_live_profile_instructions_and_seal(self):
        audit.init_policy(self.root)
        for name in ["config/profile.json", "AGENTS.md", audit.POLICY]:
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
