"""Offline workspace install, durable model settings and v5 research policy."""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from ag2_research.policy import PROJECT, TRACKS, profile
from ag2_research.queue import Queue, initialize
from ag2_research.start import seed

PKG = Path(__file__).resolve().parents[1] / "scripts/ag2_workspace"


class WorkspaceTests(unittest.TestCase):
    def setUp(self):
        home = tempfile.TemporaryDirectory()
        self.addCleanup(home.cleanup)
        self.home = Path(home.name).resolve()
        self.work = self.home / "95_genome_research"
        self.work.mkdir()
        self.review = self.work / ".codex/review"

    def command(self, *args, success=True):
        result = subprocess.run([sys.executable, "-I", "-B", *args], cwd=self.home,
                                env={**os.environ, "HOME": str(self.home)},
                                capture_output=True, text=True, timeout=15)
        self.assertEqual(not result.returncode, success, result.stderr)

    def test_dist_only_never_installs_shared_or_persistent_files(self):
        folder = self.work / "research" / PROJECT / "checkpoints"
        folder.mkdir(parents=True)
        self.command(PKG / "install.py", "--dist-only")
        self.command(PKG / "install.py", "--dist-only", "--check")
        self.assertEqual({p.name for p in folder.iterdir()}, {"audit-policy-v8.py", "attach_reporter.py"})
        self.assertEqual(list(self.work.iterdir()), [self.work / "research"])
        self.assertFalse((self.home / ".config").exists())
        (folder / "attach_reporter.py").write_text("local")
        self.command(PKG / "install.py", "--dist-only", success=False)
        self.assertEqual((folder / "attach_reporter.py").read_text(), "local")

    def test_install_preserves_local_data_and_separate_persistent_orders(self):
        self.assertEqual(len(TRACKS), 5)
        self.assertNotIn("priority_percent", profile())
        guide = self.work / "AGENTS.md"
        guide.write_text("Unrelated host restrictions\n")
        self.command(PKG / "install.py")
        self.assertIn("Unrelated host restrictions", guide.read_text())
        self.assertIn("AG2 persistent research", guide.read_text())
        self.assertFalse((self.work / "research/ag2_output_discovery").exists())
        self.assertTrue((self.work / ".codex/ag2-exchange/DIRECTION.md").is_file())
        self.assertTrue((self.work / "research" / PROJECT / "checkpoints/ag2-exchange").is_dir())
        stable = self.work / "daily_report/1227.md"
        stable.write_text("closed")
        orders = self.review / "user-model-orders.json"
        command = self.home / "model.json"
        user = {"id":"new-1", "effective_kst":"2026-12-28T00:00:00+09:00",
                "routes":{"direction.F":[["anthropic/claude-fable-5-2","xhigh"]]}}
        command.write_text(json.dumps(user))
        for _ in range(2):
            self.command(self.review / "user_orders.py", command)
        self.command(PKG / "install.py")
        self.command(PKG / "install.py","--check")
        self.assertEqual(len(json.loads(orders.read_text())), 2)
        current = json.loads((self.review / "reviewers.json").read_text())
        self.assertEqual(current["direction"]["F"]["reasoning_effort"],"xhigh")
        self.assertEqual(stable.read_text(),"closed")
        self.assertEqual(guide.read_text().count("## AG2 persistent research"),1)
        user["routes"]["direction.F"][0][1] = "high"
        command.write_text(json.dumps(user))
        self.command(self.review / "user_orders.py",command,success=False)
        self.assertEqual(len(json.loads(orders.read_text())),2)

    def test_predeclared_type_shows_up_in_the_12_hour_report(self):
        root = self.work / "research" / PROJECT
        initialize(root,"1"*40)
        q = Queue(root)
        job = dict(id="atlas", heads=["CAGE"], role="reading", question="offline")
        with self.assertRaisesRegex(ValueError,"track"):
            q.add([dict(job,track="new-label")])
        q.add([dict(job,track="resource")])
        with self.assertRaisesRegex(ValueError,"reused"):
            q.add([dict(job,track="model")])
        self.assertEqual(q.status()["jobs"][0]["track"],"resource")
        self.assertIn("Primary contribution: resource",q.claim()[0]["spawn"]["message"])
        self.assertIn("| 연구 자원 | 1 |", Path(q.report(force=True)["path"]).read_text())

    def test_legacy_assignment_is_never_replaced_by_the_new_brief(self):
        root = self.work / "research" / PROJECT
        initialize(root,"1"*40)
        q = Queue(root)
        q.add([dict(id="cs-methods",role="reading",question="old wording",heads=["CAGE"])])
        with q._transaction(write=True) as db:
            db.execute("INSERT INTO meta VALUES('v3_revision',?)", ("2"*40,))
        self.assertEqual(len(seed(q)["added"]),11)
        self.assertFalse(seed(q)["added"])
        old = next(job for job in q.records() if job["id"]=="cs-methods")
        self.assertEqual(json.loads(old["spec"])["question"],"old wording")

    def test_release_command_matches_active_routing(self):
        root = self.work / "research" / PROJECT
        initialize(root,"1"*40)
        q = Queue(root)
        order = json.loads((PKG / "model-orders/user-20261226-1727.json").read_text())
        q.record_order(order)
        q.add([dict(id=name,role=role,question="test",heads=["CAGE"]) for name,role in
               (("idea","hypothesis"),("parallel-opus-idea","hypothesis"),("read","reading"))])
        a, b, c = [q.claim(job_id=i)[0] for i in ("idea","parallel-opus-idea","read")]
        self.assertEqual(a["spawn"]["model"],"gpt-6.3-astra")
        self.assertEqual(b["spawn"]["model"],"anthropic/claude-opus-5-6")
        for x in (a,b):
            self.assertEqual(q.fail(x["ticket"],"failed","offline")["state"],"failed")
        self.assertEqual(q.fail(c["ticket"],"failed","offline")["state"],"queued")
        retry=q.claim()[0]["spawn"]
        self.assertEqual((retry["model"],retry["reasoning_effort"]),("gpt-6.3-astra","high"))
