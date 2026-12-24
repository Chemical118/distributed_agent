"""An offline campaign with mock native-agent messages and synthetic sources."""

import json
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from importlib.util import find_spec
from pathlib import Path
from unittest.mock import patch

from ag2_research.corpus import snapshot
from ag2_research.policy import ASTRA, HEAD_SET, PROJECT, profile
from ag2_research.queue import Queue, initialize
from ag2_research.start import initial_tasks


def spec(name="a", role="reading", **extra):
    return {
        "id": name,
        "role": role,
        "question": "Synthetic comparison",
        "heads": ["CAGE"],
        **extra,
    }


class QueueTests(unittest.TestCase):
    def setUp(self):
        sandbox = tempfile.TemporaryDirectory()
        self.addCleanup(sandbox.cleanup)
        self.root = Path(sandbox.name) / "research" / PROJECT
        initialize(self.root, "1" * 40)
        self.queue = Queue(self.root)

    def finish(self, claim, **fields):
        self.queue.bind(claim["ticket"], "agent-" + claim["id"])
        folder = Path(claim["directory"])
        (folder / "report.md").write_text("Mock evidence")
        result = {
            "disposition": "report",
            "sources": ["mock table 1"],
            "summary": "checked",
            **fields,
        }
        (folder / "result.json").write_text(json.dumps(result))
        return self.queue.complete(claim["ticket"])

    def test_all_heads_and_idempotent_seed(self):
        jobs = initial_tasks()
        self.assertEqual({h for j in jobs for h in j["heads"]}, HEAD_SET)
        self.assertEqual(15, len(HEAD_SET))
        self.assertEqual(len(self.queue.add(jobs)["added"]), 12)
        self.assertEqual(self.queue.add(jobs)["added"], [])
        self.assertEqual(len(self.queue.claim(12)), 8)
        self.assertEqual(self.queue.claim(), [])
        self.assertEqual(profile()["main"], {"model": ASTRA, "reasoning_effort": "max"})

    def test_seed_privately_stages_only_named_primaries(self):
        from ag2_research.start import seed

        docs = self.root.parents[1] / "docs"
        docs.mkdir()
        (docs / "AG2.pdf").write_bytes(b"synthetic fixture")
        (docs / "something-else.pdf").write_bytes(b"other fixture")
        self.assertEqual(len(seed(self.queue)["added"]), 12)
        packet = self.root / "literature/primary.json"
        papers = json.loads(packet.read_text())
        self.assertEqual(len(papers), 1)
        self.assertIn("requires_private_index", papers[0])
        self.assertEqual(seed(self.queue)["added"], [])
        self.assertIn(str(packet), self.queue.claim()[0]["spawn"]["message"])

    def test_panel_and_verify_use_distinct_contexts(self):
        self.queue.add([spec(name, name) for name in ("methods", "challenge", "direction")])
        assignments = self.queue.claim(12)
        self.assertEqual(len({a["spawn"]["model"] for a in assignments}), 3)
        self.assertTrue(all(not a["spawn"]["fork_context"] for a in assignments))

    def test_protect_instructions_and_database(self):
        guide = self.root / "AGENTS.md"
        guide.write_text("local edits")
        with self.assertRaisesRegex(ValueError, "local project instructions"):
            initialize(self.root, "1" * 40)
        self.assertEqual(guide.read_text(), "local edits")
        target = self.root.parent / "unexpected"
        target.write_text("original")
        (self.root / "database/jobs.sqlite3-journal").symlink_to(target)
        with self.assertRaises(ValueError):
            Queue(self.root)
        self.assertEqual(target.read_text(), "original")

    def test_cross_process_lock_and_quota(self):
        self.queue.add(
            [
                spec(str(i), role)
                for i, role in enumerate(
                    ["survey"] * 5 + ["reading"] * 5 + ["hypothesis"] * 3 + ["verification"] * 3
                )
            ]
        )
        with ThreadPoolExecutor(max_workers=6) as pool:
            batches = list(pool.map(lambda _: Queue(self.root).claim(3), range(6)))
        jobs = [j["id"] for batch in batches for j in batch]
        self.assertEqual(len(jobs), 12)
        self.assertEqual(len(set(jobs)), 12)
        self.assertEqual(Queue(self.root).claim(1), [])

    def test_order_and_new_context(self):
        self.queue.add([spec(), spec("b", "verification", after=["a"])])
        (first,) = self.queue.claim(2)
        self.assertFalse(first["spawn"]["fork_context"])
        self.assertEqual(Queue(self.root).status()["active"][0]["ticket"], first["ticket"])
        self.finish(first, disposition="negative")
        (second,) = self.queue.claim()
        self.assertIn(first["directory"] + "/report.md", second["spawn"]["message"])
        self.assertEqual(self.queue.lookup("MOCK")[0]["id"], "a")

    def test_failure_handoff_and_exhaustion(self):
        for role, expected in [("reading", "high"), ("survey", "medium"), ("hypothesis", "xhigh")]:
            self.queue.add([spec(role, role)])
            (first,) = self.queue.claim()
            self.queue.fail(first["ticket"], "refused", "mock")
            (second,) = self.queue.claim()
            self.assertNotEqual(first["directory"], second["directory"])
            self.assertEqual(second["spawn"]["model"], ASTRA)
            self.assertEqual(second["spawn"]["reasoning_effort"], expected)
            with self.assertRaises(ValueError):
                self.queue.fail(first["ticket"], "failed", "stale receipt")
            self.queue.fail(second["ticket"], "invalid", "bad result")
            self.assertEqual(self.queue.claim(), [])
        self.assertEqual(self.queue.status()["counts"], {"failed": 3})

    def test_refuse_changed_inputs_and_rollback(self):
        data = self.root / "data" / "source.txt"
        data.write_text("original")
        self.queue.add([spec(), spec("b", inputs=["data/source.txt"])])
        data.write_text("changed")
        with self.assertRaisesRegex(ValueError, "input changed"):
            self.queue.claim(2)
        self.assertEqual(self.queue.status()["counts"], {"queued": 2})
        with self.assertRaises(ValueError):
            self.queue.add([spec("c"), spec("a", "hypothesis")])
        self.assertEqual(self.queue.status()["counts"], {"queued": 2})
        with self.assertRaises(ValueError):
            self.queue.add([spec("c", after=["d"])])

    def test_refuse_symlink_escape_and_old_root(self):
        old = self.root.parent / "ag2_output_discovery"
        old.mkdir()
        with self.assertRaises(ValueError):
            initialize(old, "1" * 40)
        (self.root / "experiments" / "a").symlink_to(old)
        self.queue.add([spec()])
        with self.assertRaises(ValueError):
            self.queue.claim()
        self.assertEqual(list(old.iterdir()), [])
        with self.assertRaises(ValueError):
            self.queue.add([spec("../escape")])

    def test_report_and_snapshot(self):
        self.queue.add([spec(), spec("b")])
        a, b = self.queue.claim(2)
        self.finish(a)
        with self.assertRaisesRegex(ValueError, "incomplete coverage"):
            snapshot(self.queue, "before")
        self.assertFalse((self.root / "findings/before/release.json").exists())
        self.finish(b, disposition="negative")
        parquet = find_spec("duckdb") is not None
        release = snapshot(self.queue, "after", parquet=parquet)
        self.assertEqual(release["records"], 2)
        if parquet:
            import duckdb

            view = duckdb.read_parquet(str(self.root / "findings/after/findings.parquet"))
            self.assertEqual(view.count("*").fetchone()[0], 2)
        self.assertFalse(self.queue.report()["due"])
        now = self.queue.status()["next_report_utc_epoch"]
        with patch("ag2_research.queue._now", return_value=now):
            self.assertIn("b (negative)", Path(self.queue.report()["path"]).read_text())
            self.assertFalse(self.queue.report()["due"])
        (Path(a["directory"]) / "report.md").write_text("replaced")
        with self.assertRaisesRegex(ValueError, "changed"):
            snapshot(self.queue, "changed")

    def test_refuse_empty_or_unverified_evidence(self):
        self.queue.add([spec(), spec("b")])
        a, b = self.queue.claim(2)
        with self.assertRaisesRegex(ValueError, "source locators"):
            self.finish(a, sources=[])
        with self.assertRaises(ValueError):
            self.finish(b, disposition="candidate", candidate={})
        self.assertEqual(self.queue.status()["counts"], {"active": 2})

    def test_no_double_completion(self):
        self.queue.add([spec()])
        (claim,) = self.queue.claim()
        self.finish(claim)
        with self.assertRaises(ValueError):
            self.queue.complete(claim["ticket"])
        with self.assertRaises(ValueError):
            initialize(self.root, "2" * 40)

    def test_no_retry_on_access_block(self):
        self.queue.add([spec()])
        (claim,) = self.queue.claim()
        self.queue.fail(claim["ticket"], "blocked", "access condition")
        self.assertEqual(self.queue.claim(), [])
        self.assertEqual(self.queue.status()["counts"], {"blocked": 1})
