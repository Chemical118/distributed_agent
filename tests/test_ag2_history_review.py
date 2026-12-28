"""Exercise historical disposition accounting and selective review with an offline queue."""
from contextlib import redirect_stdout, redirect_stderr
from io import StringIO
from pathlib import Path
import json
import sys
import tempfile
import unittest

from ag2_research.cli import main
from ag2_research.policy import PROJECT
from ag2_research.queue import Queue, initialize

TOOLS = Path(__file__).resolve().parents[1] / "scripts/ag2_workspace"
sys.path.insert(0, str(TOOLS))
import history_review


def job(key, role="analysis", **extra):
    return dict(id=key, role=role, heads=["CAGE"], question="One decision?", **extra)


class HistoryTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name) / "research" / PROJECT
        initialize(self.root, "1" * 40)
        self.q = Queue(self.root)
        self.q.record_order(json.loads((TOOLS / "model-orders/user-20261228-0109.json").read_text()))

    def finish(self, item):
        self.q.bind(item["ticket"], "test-" + item["id"])
        path = Path(item["directory"])
        (path / "report.md").write_text("fixture")
        (path / "result.json").write_text(json.dumps(dict(
            disposition="report", summary="no private content", sources=["table"])))
        self.q.complete(item["ticket"])

    def test_duplicate_panels_and_distinct_decisions(self):
        batch = [job("x", "challenge"), job("y", "direction"), job("z", "methods")]
        path = self.root / "config/fixture.json"
        path.write_text(json.dumps(batch))
        out = StringIO()
        with redirect_stderr(out), redirect_stdout(out):
            self.assertEqual(main(["--root", str(self.root), "add", "config/fixture.json"]), 1)
        self.assertIn("same decision", out.getvalue())
        self.assertFalse(self.q.records())
        for item, intent in zip(batch, ("leakage", "investment", "denominator"), strict=True):
            item["decision_impact"] = intent
        self.assertEqual(len(self.q.add(batch)["added"]), 3)
        self.assertEqual(self.q.add(batch, select_reviews=True)["added"], [])
        with self.assertRaisesRegex(ValueError, "same decision"):
            self.q.add([dict(batch[0], id="another", role="methods")])
        self.q.add([job("legacy1", "direction"), job("legacy2", "methods")])
        self.assertFalse(self.q.add([job("legacy1", "direction"), job("legacy2", "methods")],
                                    select_reviews=True)["added"])
        self.q.add([job("standalone", "verification")], select_reviews=True)

    def test_read_only_scan_and_no_replay(self):
        self.q.add([job("joined", "challenge"), job("kept"), job("paused"),
                    job("technical"), job("child", after=["joined"]), job("restricted")])
        self.q.hold(["paused"], "fixture")
        first, second, third = self.q.claim_group("joined")
        self.finish(second)
        self.q.fail(first["ticket"], "failed", "HTTP 529")
        self.q.fail(third["ticket"], "timeout", "timeout")
        kept, = self.q.claim(job_id="kept")
        self.q.fail(kept["ticket"], "failed", "overloaded")
        self.finish(self.q.claim(job_id="kept")[0])
        for i in range(2):
            item, = self.q.claim(job_id="technical")
            self.q.fail(item["ticket"], "failed", "HTTP 529")
        item, = self.q.claim(job_id="restricted")
        self.q.bind(item["ticket"], "secret-fixture")
        self.q.fail(item["ticket"], "access", "private detail")
        before = self.q.status()
        result = history_review.scan(self.root)
        self.assertEqual(before, self.q.status())
        self.assertEqual(result["originals"], 6)
        self.assertEqual(result["tasks"], 8)
        self.assertEqual(result["attempts"], 8)
        for action in ("partial", "settled_after_failure", "held", "technical_review", "blocked"):
            self.assertEqual(result["by_original"][action], 1)
        self.assertNotIn("secret-fixture", str(result))
        self.assertNotIn("private detail", str(result))
        self.finish(self.q.claim(job_id="child")[0])
        self.assertEqual(history_review.scan(self.root)["by_original"]["partial_already_used"], 1)
