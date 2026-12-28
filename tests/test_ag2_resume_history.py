"""Offline recovery of stopped refusals using only the original queue receipts."""

import json
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
from pathlib import Path
from threading import Barrier
from unittest.mock import patch

from ag2_research import terminal
from ag2_research.cli import main
from ag2_research.policy import ASTRA, OPUS, PROJECT
from ag2_research.queue import Queue, initialize

ORDER = Path(__file__).resolve().parents[1] / "scripts/ag2_workspace/model-orders/user-20261228-0109.json"


def job(key, role="analysis", **fields):
    return dict(id=key, role=role, heads=["CAGE"], question="private-prompt for " + key, **fields)


class ResumeHistoryTests(unittest.TestCase):
    def setUp(self):
        folder = self.enterContext(tempfile.TemporaryDirectory(dir=Path(__file__).resolve().parent))
        self.enterContext(patch.object(terminal, "read_terminal", return_value=terminal.Terminal("unknown")))
        self.root = Path(folder) / "research" / PROJECT
        initialize(self.root, "1" * 40)
        self.q = Queue(self.root)
        self.q.record_order(json.loads(ORDER.read_text()))

    def bind(self, item):
        number = Path(item["directory"]).name
        self.q.bind(item["ticket"], f"private-agent-{item['id']}-{number}")

    def refuse(self, key):
        item, = self.q.claim(job_id=key)
        self.bind(item)
        self.q.fail(item["ticket"], "refused", "private-detail")
        return item

    def stopped(self, key):
        item = self.refuse(key)
        # Simulate the old settlement by changing only the task state.
        with self.q._transaction(write=True) as db:
            changed = db.execute("UPDATE tasks SET state='failed' WHERE id=? AND state='queued'", (key,))
            self.assertEqual(changed.rowcount, 1)
        return item

    def finish(self, key, disposition):
        item, = self.q.claim(job_id=key)
        self.bind(item)
        folder = Path(item["directory"])
        (folder / "report.md").write_text("private-report")
        (folder / "result.json").write_text(json.dumps(
            dict(disposition=disposition, summary="private-result", sources=["fixture"])
        ))
        self.q.complete(item["ticket"])
        return folder / "report.md"

    def cli(self, *args):
        out, err = StringIO(), StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = main(["--root", str(self.root), "resume-refusals", *args])
        self.assertEqual(code, 0, err.getvalue())
        return json.loads(out.getvalue())

    def check_summary(self, result, eligible, changed, skipped=()):
        for field, expected in (("eligible", eligible), ("changed", changed)):
            self.assertIsInstance(result[field], list)
            self.assertCountEqual(result[field], expected)
        self.assertIsInstance(result["skipped"], dict)
        self.assertTrue(result["skipped"].keys() <= {row["id"] for row in self.q.records()})
        self.assertTrue(set(eligible).isdisjoint(result["skipped"]))
        for key in skipped:
            self.assertIn(key, result["skipped"])
        for reason in result["skipped"].values():
            self.assertIsInstance(reason, str)
            self.assertTrue(reason.strip())
        payload = json.dumps(result)
        self.assertNotIn("private-", payload)
        self.assertNotIn("Your role is", payload)
        with self.q._transaction() as db:
            for (ticket,) in db.execute("SELECT ticket FROM attempts"):
                self.assertNotIn(ticket, payload)

    def check_resume(self, eligible=(), *, skipped=(), cli=False):
        expected = self.q.records()
        with self.q._transaction() as db:
            before = list(db.iterdump())
            receipts = list(db.execute("SELECT rowid,* FROM attempts ORDER BY rowid"))
        preview = self.cli() if cli else self.q.resume_refusals()
        self.check_summary(preview, eligible, [], skipped)
        with self.q._transaction() as db:
            self.assertEqual(list(db.iterdump()), before)

        applied = self.cli("--apply") if cli else self.q.resume_refusals(apply=True)
        self.check_summary(applied, eligible, eligible, skipped)
        for row in expected:
            if row["id"] in eligible:
                row["state"] = "queued"
        self.assertEqual(self.q.records(), expected)
        with self.q._transaction() as db:
            self.assertEqual(list(db.execute("SELECT rowid,* FROM attempts ORDER BY rowid")), receipts)

    def test_resume_preserves_pinned_inputs_and_uses_only_the_next_step(self):
        staged = self.root / "literature/private-table.txt"
        staged.write_text("fixture")
        self.q.add([job("source"), job("old", after=["source"], inputs=["literature/private-table.txt"])])
        report = self.finish("source", "report")
        first = self.stopped("old")
        self.assertEqual(first["spawn"]["model"], OPUS)
        original, = self.q.status()["jobs"][1]["dependency_reports"]
        prior = Path(first["directory"]) / "progress.md"
        prior.write_text("partial")
        self.check_resume(["old"])
        self.assertFalse((prior.parent.parent / "2").exists())

        retry, = Queue(self.root).claim()
        self.assertNotEqual(retry["ticket"], first["ticket"])
        self.assertEqual((retry["spawn"]["model"], retry["spawn"]["reasoning_effort"]), (ASTRA, "high"))
        for path in (staged, report):
            self.assertIn(str(path), retry["spawn"]["message"])
        self.assertEqual(prior.read_text(), "partial")
        self.assertEqual(self.q.status()["jobs"][1]["dependency_reports"],
                         [original, dict(original, attempt=2)])
        self.bind(retry)
        self.q.fail(retry["ticket"], "refused", "private-detail")
        self.check_resume(skipped=["old"])
        self.assertEqual(self.q.claim(), [])

    def test_cli_skips_parallel_members_and_single_step_d12(self):
        self.q.add([job("old"), job("d12", "modeling"), job("pair", "methods")])
        self.stopped("old")
        self.refuse("d12")
        source, peer = self.q.claim_group("pair")
        for member in (source, peer):
            self.bind(member)
            self.q.fail(member["ticket"], "refused", "private-detail")
        self.check_resume(["old"], skipped=["d12"], cli=True)
        self.check_summary(self.cli("--apply"), [], [])
        self.assertEqual([item["id"] for item in self.q.claim(16)], ["old"])
        self.assertEqual(self.q.claim_group("pair"), [])

    def test_past_refusal_does_not_reopen_other_states(self):
        keys = ("done", "negative", "active", "held", "queued", "waiting")
        self.q.add([job(key, "inventory") for key in keys])
        for key in keys:
            self.refuse(key)
        self.finish("done", "report")
        self.finish("negative", "negative")
        self.bind(self.q.claim(job_id="active")[0])
        self.q.hold(["held"], "private-hold")
        waiting, = self.q.claim(job_id="waiting")
        self.q.await_data_access(waiting["ticket"], dataset_id="fixture", request_id="question")
        before = self.q.status()
        self.check_resume()
        self.assertEqual(self.q.status(), before)
        self.assertEqual([item["id"] for item in self.q.claim(16)], ["queued"])

    def test_earlier_restriction_or_unresolved_wait_blocks_a_later_refusal(self):
        restrictions = ("access", "safety", "blocked")
        self.q.add([job(key, "inventory") for key in (*restrictions, "clean", "wait")])
        for key in (*restrictions, "clean"):
            first = self.refuse(key)
            self.stopped(key)
            if key in restrictions:
                # Historical restrictions cannot be issued via today's fail API.
                with self.q._transaction(write=True) as db:
                    db.execute("UPDATE attempts SET outcome=? WHERE ticket=?", (key, first["ticket"]))

        paused, = self.q.claim(job_id="wait")
        self.q.await_data_access(paused["ticket"], dataset_id="fixture", request_id="question")
        self.q.resolve_data_access("question", "fixture", "granted")
        self.stopped("wait")
        # A partial restore lost the answer but retained the later refusal.
        with self.q._transaction(write=True) as db:
            db.execute("UPDATE data_access_requests SET decision=NULL,decided_at=NULL WHERE ticket=?",
                       (paused["ticket"],))
        self.check_resume(["clean"], skipped=[*restrictions, "wait"])
        last, = self.q.claim(16)
        self.assertEqual((last["id"], last["spawn"]["model"], last["spawn"]["reasoning_effort"]),
                         ("clean", ASTRA, "medium"))

    def test_incomplete_mismatched_and_text_only_receipts_do_not_authorize_resume(self):
        keys = ("model", "effort", "missing", "open", "number")
        self.q.add([job(key) for key in keys] + [job("text", "inventory")])
        for key in keys:
            self.stopped(key)
        # Only the human detail mentions refusal. The sole structured outcome is failed.
        item, = self.q.claim(job_id="text")
        self.bind(item)
        self.q.fail(item["ticket"], "failed", "private-detail: refused, stop_reason=refusal")
        with self.q._transaction(write=True) as db:
            db.execute("UPDATE tasks SET state='failed' WHERE id='text'")
            db.execute("UPDATE attempts SET model=? WHERE task='model'", (ASTRA,))
            db.execute("UPDATE attempts SET effort='high' WHERE task='effort'")
            db.execute("DELETE FROM attempts WHERE task='missing'")
            db.execute("UPDATE attempts SET ended=NULL WHERE task='open'")
            db.execute("UPDATE tasks SET attempts=2 WHERE id='number'")
        self.check_resume(skipped=["model", "effort"])
        self.assertEqual(self.q.claim(16), [])

    def race(self, operation):
        start = Barrier(2, timeout=10)

        def run():
            queue = Queue(self.root)
            start.wait()
            return operation(queue)

        with ThreadPoolExecutor(max_workers=2) as pool:
            futures = [pool.submit(run) for _ in range(2)]
            return [f.result() for f in futures]

    def test_concurrent_apply_and_restart_allow_one_claim(self):
        self.q.add([job("old")])
        first = self.stopped("old")
        results = self.race(lambda q: q.resume_refusals(apply=True))
        self.assertCountEqual([r["changed"] for r in results], [["old"], []])
        self.check_summary(Queue(self.root).resume_refusals(apply=True), [], [])

        retry, = [item for batch in self.race(Queue.claim) for item in batch]
        self.assertNotEqual(retry["ticket"], first["ticket"])
        self.check_summary(Queue(self.root).resume_refusals(apply=True), [], [])
        self.assertEqual(Queue(self.root).claim(), [])
        self.assertEqual(self.q.records()[0]["attempts"], 2)
