"""Offline exercises for open exploration, competing directions and research accounting."""

import hashlib
import json
import re
import sqlite3
import sys
import tempfile
import time
import unittest
from contextlib import closing, redirect_stderr, redirect_stdout
from datetime import datetime
from io import StringIO
from pathlib import Path
from unittest.mock import patch

from ag2_research.cli import main
from ag2_research.policy import LIMIT, PROJECT
from ag2_research.queue import OutputIssue, Queue, initialize
from ag2_research.start import seed
from ag2_research.terminal import Terminal


def task(key, line=None, **overrides):
    fields = {"id": key, "role": "reading", "question": "Check a source", "heads": ["CAGE"]}
    if line:
        fields.update(line_id=line, track="resource", decision_impact="Choose a public source")
    return {**fields, **overrides}


def review(key="choose", **overrides):
    alternatives = [
        {
            "line_id": "transfer",
            "question": "What explains a recurring discrepancy?",
            "basis": "Observed table 1",
            "decision_impact": "Keep or revise the explanation",
        },
        {
            "line_id": "missing",
            "question": "Which inputs are missing?",
            "basis": "Catalog table 2",
            "decision_impact": "Publish the coverage estimate or withhold it",
        },
    ]
    return {
        "id": key,
        "role": "direction",
        "question": "Which ideas warrant further work?",
        "alternatives": alternatives,
        **overrides,
    }


class DirectionsTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve() / "research" / PROJECT
        initialize(self.root, "0" * 40)
        self.q = Queue(self.root)

    def cli(self, *args, error=None):
        out, err = StringIO(), StringIO()
        with redirect_stderr(err), redirect_stdout(out):
            code = main(["--root", str(self.root), *args])
        if error:
            self.assertEqual(code, 1)
            self.assertIn(error, err.getvalue())
            return
        self.assertEqual(code, 0, err.getvalue())
        return json.loads(out.getvalue())

    def add(self, *batch, error=None):
        path = self.root / "config/batch.json"
        path.write_text(json.dumps(batch))
        return self.cli("add", "config/batch.json", error=error)

    def write_result(self, item):
        self.q.bind(item["ticket"], "agent-" + item["id"])
        folder = Path(item["directory"])
        (folder / "report.md").write_text("Synthetic observations")
        data = {"disposition": "report", "summary": "Fixture", "sources": ["Table 1"]}
        spec = next(json.loads(r["spec"]) for r in self.q.records() if r["id"] == item["id"])
        if "alternatives" in spec:
            data["assessments"] = {
                option["line_id"]: {
                    "recommendation": "pursue",
                    "reason": option["basis"],
                    "revisit_if": "Evidence changes",
                }
                for option in spec["alternatives"]
            }
        path = folder / "result.json"
        path.write_text(json.dumps(data))
        return path

    def finish(self, item):
        self.write_result(item)
        self.q.complete(item["ticket"])

    def test_published_examples_run_in_order(self):
        guide = Path(__file__).resolve().parents[1] / "scripts/ag2_workspace/DIST_DIRECTIONS.md"
        blocks = re.findall(r"```json\n(.*?)\n```", guide.read_text(), re.DOTALL)
        self.assertEqual(len(blocks), 3)
        for block in blocks:
            batch = json.loads(block)
            ids = [job["id"] for job in batch]
            self.assertEqual(self.add(*batch)["added"], ids)
            claimed = self.q.claim(LIMIT)
            self.assertCountEqual([item["id"] for item in claimed], ids)
            for item in claimed:
                self.finish(item)
        stats = self.cli("portfolio", "--hours", "12")
        self.assertEqual(stats["lines"], {"context-difference": 1, "incomplete-data": 1})
        self.assertEqual(stats["comparative_reviews"], 1)
        self.assertEqual(stats["unlinked"], 0)

    def test_new_seed_opens_the_question_but_keeps_the_existing_size(self):
        self.assertEqual(len(seed(self.q)["added"]), 12)
        self.assertEqual(seed(self.q)["added"], [])
        (claim,) = self.q.claim(job_id="cross-context")
        self.assertIn("Open proposal", claim["spawn"]["message"])
        self.assertEqual(self.q.portfolio()["open_hypotheses"], 1)

    def test_guide_only_upgrade_does_not_rewrite_past_ideas(self):
        self.q.add([task("cross-context", role="hypothesis")])
        original = self.q.records()[0]
        with self.q._transaction(write=True) as db:
            db.execute("INSERT INTO meta VALUES('guide_revision','previous')")
        self.assertEqual(len(seed(self.q)["added"]), 11)
        self.assertEqual(next(r for r in self.q.records() if r["id"] == "cross-context"), original)

    def test_parallel_proposals_review_and_two_lines(self):
        order = (
            Path(__file__).resolve().parents[1] / "scripts/ag2_workspace/model-orders/user-20261228-0109.json"
        )
        self.q.record_order(json.loads(order.read_text()))
        self.add({"id": "ideas", "role": "hypothesis", "question": "Identify overlooked questions."})
        proposals = self.q.claim_group("ideas")
        self.assertEqual(len(proposals), 3)
        for proposal in proposals:
            self.assertIn("Open proposal", proposal["spawn"]["message"])
            self.assertFalse(proposal["spawn"]["fork_context"])
            self.finish(proposal)
        self.add(review(after=[item["id"] for item in proposals]))
        panels = self.q.claim_group("choose")
        self.assertEqual(len(panels), 2)
        for item in panels:
            prompt = item["spawn"]["message"]
            self.assertIn("No track or winner", prompt)
            self.assertIn("Observed table 1", prompt)
            self.assertIn("Catalog table 2", prompt)
            for p in proposals:
                self.assertIn(p["directory"] + "/report.md", prompt)
        self.finish(panels[0])
        self.add(
            task("train", "transfer", role="modeling", track="model", after=["choose"]),
            task("measure", "missing", role="empirical_analysis", track="discovery", after=["choose"]),
        )
        work = self.q.claim(2)
        self.assertEqual([r["id"] for r in work], ["train", "measure"])
        self.assertIn("actual fits", work[0]["spawn"]["message"])
        self.assertIn("Distinguish new observations", work[1]["spawn"]["message"])
        self.assertIn(panels[0]["directory"] + "/report.md", work[0]["spawn"]["message"])
        self.finish(panels[1])
        stats = self.cli("portfolio")
        self.assertEqual(stats["originals"], 4)
        self.assertEqual(stats["open_hypotheses"], 1)
        self.assertEqual(stats["by_role"]["direction"], 1)
        self.assertCountEqual(stats["reviews"]["choose"]["followups"], ["transfer", "missing"])
        self.assertEqual(stats["lines"], {"transfer": 1, "missing": 1})
        self.assertFalse(stats["evidence"]["available"])
        self.assertEqual(self.q.status()["portfolio"]["hours"], 12)
        body = Path(self.q.report(force=True)["path"]).read_text()
        self.assertIn("등록한 질문 2개", body)
        self.assertIn("전체 대안을 다룬 보고서 2건", body)
        self.assertIn("후속 과제를 등록한 질문 2개", body)
        self.assertIn("원장 미확인", body)

    def test_new_reviews_cannot_steer_or_repeat(self):
        self.add(task("early", role="hypothesis", track="interpretation"), error="open D5")
        self.add(task("opinion", role="direction"), error="D7")
        self.add(review(track="model"), error="open direction")
        self.add(review(line_id="fixed"), error="open direction")
        self.add(task("normal", heads=[]), error="head")
        self.add(review(alternatives=[]), error="at least two")
        self.add(task("bad", alternatives=review()["alternatives"]), error="open direction")
        for field in ("basis", "question", "decision_impact"):
            job = review()
            job["alternatives"][1][field] = " "
            self.add(job, error="nonempty")
        for field in ("line_id", "question", "decision_impact"):
            job = review()
            job["alternatives"][1][field] = job["alternatives"][0][field].upper()
            self.add(task("first"), job, error="distinct")
        self.assertEqual(self.q.records(), [])
        job = review()
        self.add(job)
        job["alternatives"].reverse()
        self.assertEqual(self.add(job)["added"], [])
        job["alternatives"][0]["basis"] = "Changed evidence"
        self.add(job, error="reused")

    def test_partial_review_is_not_counted_and_all_options_may_be_deferred(self):
        self.add(review())
        item = self.q.claim()[0]
        path = self.write_result(item)
        data = json.loads(path.read_text())
        first = data["assessments"].pop("transfer")
        path.write_text(json.dumps(data))
        with self.assertRaisesRegex(OutputIssue, "cover exactly"):
            self.q.complete(item["ticket"])
        self.assertEqual(self.q.portfolio()["reviews"]["choose"]["reports"], 0)
        data["assessments"]["transfer"] = first
        for field in ("reason", "recommendation", "revisit_if"):
            value = first[field]
            first[field] = ""
            path.write_text(json.dumps(data))
            with self.assertRaises(OutputIssue):
                self.q.complete(item["ticket"])
            first[field] = value
        for assessment in data["assessments"].values():
            assessment["recommendation"] = "defer"
        path.write_text(json.dumps(data))
        self.assertEqual(self.q.complete(item["ticket"])["state"], "done")
        self.assertEqual(self.q.portfolio()["reviews"]["choose"]["reports"], 1)
        self.assertEqual(self.q.claim(), [])

    def test_followup_must_reference_reviewed_line(self):
        self.add(review())
        self.add(task("a", after=["choose"]), error="line_id")
        self.add(task("a", "unknown", after=["choose"]), error="line_id")
        self.add(task("a", line_id="missing", after=["choose"]), error="track")
        self.add(task("a", role="modeling", track="model", research_question="q"), error="line_id")
        self.add(task("a", "missing", after=["choose"]))
        self.assertFalse(self.q.claim(job_id="a"))
        self.finish(self.q.claim(job_id="choose")[0])
        self.assertEqual(self.q.claim(1)[0]["id"], "a")

    def test_legacy_replay_is_idempotent(self):
        self.q.add([task("old", role="direction")])
        stored = self.q.records()
        self.assertFalse(self.add(task("old", role="direction"))["added"])
        self.assertEqual(self.q.records(), stored)
        self.assertEqual(self.q.portfolio()["unlinked"], 1)
        self.cli("portfolio", "--hours", "0", error="hours")

    def test_interleave_only_ready_lines_preserving_unlinked_positions(self):
        self.add(
            task("a", "x"),
            task("single"),
            task("b", "x"),
            task("c", "y", after=["a"]),
            task("d", "y"),
            task("e", "z"),
            task("f", "x"),
        )
        self.assertEqual([r["id"] for r in self.q.claim(5)], ["a", "single", "d", "e", "b"])
        self.assertFalse(self.q.claim(job_id="c"))

    def test_explicit_id_and_in_flight_work(self):
        self.add(task("a", "x"), task("b", "x"), task("c", "x"), task("d", "y"))
        self.assertEqual(self.q.claim(job_id="b")[0]["id"], "b")
        self.assertEqual(self.q.claim()[0]["id"], "d")
        self.assertEqual([r["id"] for r in self.q.claim(LIMIT)], ["a", "c"])

    def test_retry_keeps_precedence(self):
        self.add(task("a", "x"), task("b", "y"), task("c", "x"))
        a = self.q.claim()[0]
        self.q.fail(a["ticket"], "timeout", "synthetic service error")
        self.assertEqual(self.q.claim()[0]["id"], "a")
        self.assertEqual(self.q.portfolio()["originals"], 3)

    def test_pending_access_still_stops_its_dependents(self):
        self.add(task("data", "x"), task("dependent", "x", after=["data"]), task("independent", "y"))
        source = self.q.claim(job_id="data")[0]
        self.q.bind(source["ticket"], "source-agent")
        with patch("ag2_research.terminal.read_terminal", return_value=Terminal("returned")):
            self.q.await_data_access(source["ticket"], dataset_id="dataset1", request_id="ask1")
        self.assertEqual([job["id"] for job in self.q.claim(4)], ["independent"])
        self.assertEqual(self.q.status()["counts"], {"active": 1, "queued": 1, "blocked": 1})

    def test_review_in_previous_window_and_multiple_tasks_for_one_line(self):
        earlier = int(time.time()) - 13 * 3600
        with patch("ag2_research.queue._now", return_value=earlier):
            self.add(review())
            self.finish(self.q.claim()[0])
        self.add(task("one", "missing", after=["choose"]), task("two", "missing", after=["choose"]))
        short = self.q.portfolio(12)
        self.assertEqual(short["comparative_reviews"], 0)
        self.assertEqual(short["reviews"]["choose"]["followups"], ["missing"])
        self.assertTrue(short["reviews"]["choose"]["previous"])
        self.assertEqual(short["lines"], {"missing": 2})
        self.assertEqual(self.q.portfolio(24)["comparative_reviews"], 1)
        self.finish(self.q.claim(job_id="one")[0])
        results = {row["id"]: row["line_id"] for row in self.q.lookup("missing")}
        self.assertEqual(results, {"choose": None, "one": "missing"})

    def test_activity_ledger_counts_checked_evidence_separately_from_assignments(self):
        folder = self.root / "checkpoints/ag2-ledger"
        folder.mkdir()
        catalog = folder / "index.sqlite3"
        now = int(time.time()) - 3
        with patch("ag2_research.queue._now", return_value=now - 90000):
            self.add(task("old", "topic"), task("other", "omitted"))
        self.add(task("work", "new", role="modeling", track="model"))
        scripts = Path(__file__).resolve().parents[1] / "scripts/ag2_workspace"
        with patch.object(sys, "path", [str(scripts), *sys.path]), closing(sqlite3.connect(catalog)) as db:
            import activity_ledger
            import ledger

            db.execute("CREATE TABLE research_topics(session, topic_id)")
            db.executemany("INSERT INTO research_topics VALUES('ag_toy_dist_run',?)", [("old",), ("other",)])
            for key, age in (("first", 0), ("second", 1), ("stale", 86400), ("missing", 0)):
                path = self.root / "findings" / (key + ".md")
                path.write_text("Fixture " + key)
                doc = {
                    "id": key,
                    "topic": "other" if key in {"stale", "missing"} else "old",
                    "at": datetime.fromtimestamp(now - age, ledger.KST).isoformat(),
                    "data_type": "observational",
                    "result": "hold",
                    "validation": "verified",
                    "ag2_comparison": True,
                    "human": True,
                    "independent": False,
                    "source_count": 1,
                    "trained": True,
                    "late_error": False,
                    "locator": path.relative_to(self.root).as_posix(),
                    "sha256": hashlib.sha256(path.read_bytes()).hexdigest(),
                    "activities": ["observation_analysis"],
                }
                ledger.record(db, self.root, doc)
            path.write_text("changed after receipt")
            activity_ledger.sync(db, session="ag_toy_dist_run", study_root=self.root, folder=folder)
            db.commit()
        before = catalog.read_bytes()
        with patch("ag2_research.queue._now", return_value=now):
            report = self.q.portfolio()
        self.assertEqual(catalog.read_bytes(), before)
        evidence = report["evidence"]
        self.assertTrue(evidence["available"])
        self.assertEqual(evidence["by_line"], {"topic": {"hold": 2}})
        self.assertEqual(evidence["human_comparisons_verified"], 1)
        self.assertEqual(evidence["observed_verified"], 1)
        self.assertEqual(evidence["model_fits"], 1)
        self.assertEqual(evidence["external_verified"], 0)
        self.assertTrue(any("topic" in question for question in report["review_prompts"]))

    def test_bad_optional_index_does_not_interrupt_queue(self):
        folder = self.root / "checkpoints/ag2-ledger"
        folder.mkdir()
        path = folder / "index.sqlite3"
        path.write_bytes(b"not a database")
        self.assertEqual(self.q.portfolio()["evidence"], {"available": False})
        path.unlink()
        path.symlink_to(self.q.path)
        self.assertFalse(self.q.status()["portfolio"]["evidence"]["available"])
        self.add(task("first", "line"))
        self.assertEqual(self.q.claim()[0]["id"], "first")
