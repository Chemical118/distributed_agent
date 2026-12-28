"""Synthetic stopped-job migration and native worker recovery, including access waits."""

import json
import unittest
from unittest.mock import patch

import test_ag2_settlement as native
from ag2_research.policy import ASTRA, FABLE, OPUS, SONNET, SONNET_55
from ag2_research.queue import Queue
from ag2_research.upgrade import upgrade


class ResumedRouteTests(unittest.TestCase):
    def setUp(self):
        self.f = native.SettlementTests()
        self.addCleanup(self.f.doCleanups)
        self.f.setUp()
        self.q, self.root = self.f.q, self.f.root
        self.order(1, [[SONNET, "xhigh"], [FABLE, "medium"]])
        self.old = "f" * 40
        self.new = "d" * 40

    def order(self, n, route):
        self.q.record_order({"id": f"change-{n}", "effective_kst": f"2027-01-0{n}T10:00:00+09:00",
                             "routes": {"inventory": route}})

    def current(self):
        self.order(2, [[SONNET, "xhigh"], [SONNET_55, "xhigh"], [ASTRA, "medium"]])

    def exhaust(self, second=native.REFUSED, **extra):
        first = self.f.new(role="inventory", **extra)
        self.f.end(first, native.REFUSED)
        self.assertEqual(self.q.settle(first["ticket"])["action"], "fallback")
        final, = self.q.claim()
        self.assertEqual(final["spawn"]["model"], FABLE)
        path = self.f.end(final, second)
        if second is None:
            self.assertEqual(self.q.settle(final["ticket"])["action"], "send_input")
            self.f.turn(path, turn_id="old-repair")
        self.assertEqual(self.q.settle(final["ticket"])["action"], "stop")

    def migrate(self):
        return upgrade(self.root, self.old, self.new, (self.root / "AGENTS.md").read_bytes(), live=True)

    def test_upgrade_schedules_once_then_full_repair_and_fallback(self):
        self.exhaust(second=None)
        self.current()
        with self.q._transaction(write=True) as db:
            db.execute("INSERT INTO meta VALUES('guide_revision',?)", (self.old,))
            before = list(db.execute("SELECT * FROM attempts"))
        info = self.migrate()
        self.assertEqual(info["refusal_resumptions"]["queued"], ["first"])
        self.assertFalse(self.migrate()["changed"])
        with self.q._transaction() as db:
            self.assertEqual(before, list(db.execute("SELECT * FROM attempts")))
        self.assertEqual(self.q.status()["pending_refusal_resumptions"], ["first"])
        self.order(3, [[OPUS, "high"]])
        item, = Queue(self.root).claim()
        self.assertEqual(item["spawn"]["model"], SONNET_55)
        path = self.f.end(item)
        response = self.q.settle(item["ticket"])
        self.assertEqual(response["action"], "send_input")
        self.assertEqual(response["send_input"]["target"], path.stem)
        self.q.repair_sent(item["ticket"], "sent-1")
        self.f.turn(path, turn_id="repair")
        self.assertEqual(self.q.settle(item["ticket"])["action"], "fallback")
        last, = self.q.claim()
        self.assertEqual((last["spawn"]["model"], last["spawn"]["reasoning_effort"]), (ASTRA, "medium"))
        self.f.end(last)
        self.f.files(last)
        self.assertEqual(self.q.settle(last["ticket"])["state"], "done")
        self.assertEqual(self.q.status()["pending_refusal_resumptions"], [])
        self.assertEqual(self.q.resume_refusals(apply=True)["changed"], [])
        self.assertFalse(self.q.claim())

    def test_retry_on_same_model_after_access_does_not_consume_next_step(self):
        self.exhaust()
        self.current()
        self.assertEqual(self.q.resume_refusals(apply=True)["changed"], ["first"])
        item, = self.q.claim()
        self.f.end(item)
        self.q.await_data_access(item["ticket"], dataset_id="catalog", request_id="ask")
        self.q.resolve_data_access("ask", "catalog", "granted")
        same, = self.q.claim()
        self.assertEqual(same["spawn"]["model"], SONNET_55)
        self.f.end(same, native.service(503))
        self.assertEqual(self.q.settle(same["ticket"])["action"], "retry_same")
        retry, = self.q.claim()
        self.assertEqual(retry["spawn"]["model"], SONNET_55)
        self.f.end(retry, native.service(503))
        self.assertEqual(self.q.settle(retry["ticket"])["action"], "fallback")
        last, = self.q.claim()
        self.assertEqual(last["spawn"]["model"], ASTRA)
        self.f.end(last, native.REFUSED)
        self.assertEqual(self.q.settle(last["ticket"])["action"], "stop")
        self.assertFalse(self.q.resume_refusals(apply=True)["changed"])
        self.assertFalse(self.q.claim())

    def test_actual_model_wins_and_reviewed_gap_retains_prior_review(self):
        self.exhaust()
        self.current()
        with self.q._transaction(write=True) as db:
            last = db.execute("SELECT * FROM attempts WHERE number=2").fetchone()
            db.execute("UPDATE tasks SET state='queued'")
        self.q.hold(["first"], "prior attempts used")
        self.q.review_holds(["first"], "approved review")
        self.q.record_review("first", "gap", "the original result is missing")
        override = dict(id="first",role="inventory",attempt=2,ticket=last["ticket"],t=1,
                        ledger_model=FABLE,ledger_effort="medium",actual_model=SONNET_55,
                        actual_effort="xhigh",basis="fixture")
        (self.root / "checkpoints/fallback-override.jsonl").write_text(json.dumps(override) + "\n")
        applied = self.q.resume_refusals(apply=True)
        self.assertEqual(applied["routes"]["first"], [[ASTRA, "medium"]])
        item, = self.q.claim()
        self.assertEqual(item["spawn"]["model"], ASTRA)
        self.f.end(item, native.service(401))
        self.assertEqual(self.q.settle(item["ticket"])["state"], "review")
        self.q.record_review("first", "deferred", "credentials unavailable")
        job, = self.q.status()["jobs"]
        self.assertEqual(job["review_decision"]["decision"], "gap")
        self.assertEqual(job["resumption_decision"]["decision"], "deferred")

    def test_review_and_input_guards(self):
        path = self.root / "literature/table.md"
        path.write_text("verified fixture")
        self.exhaust(inputs=["literature/table.md"])
        self.current()
        with self.q._transaction(write=True) as db:
            db.execute("UPDATE tasks SET state='queued'")
        self.q.hold(["first"], "pending")
        self.q.review_holds(["first"], "authorized")
        self.q.record_review("first", "restricted", "excluded")
        self.assertEqual(self.q.resume_refusals()["eligible"], [])
        with self.q._transaction(write=True) as db:
            db.execute("UPDATE tasks SET state='failed'")
        self.assertEqual(self.q.resume_refusals()["eligible"], [])
        with self.q._transaction(write=True) as db:
            db.execute("DELETE FROM review_decisions")
        self.assertEqual(self.q.resume_refusals()["eligible"], [])
        with self.q._transaction(write=True) as db:
            db.execute("DELETE FROM hold_reviews")
        path.write_text("changed input")
        self.assertEqual(self.q.resume_refusals()["skipped"]["first"], "check_inputs")

    def test_rollback_cannot_silently_consume_the_pass(self):
        self.exhaust()
        self.current()
        with self.q._transaction(write=True) as db:
            db.execute("INSERT INTO meta VALUES('guide_revision',?)", (self.old,))
        with patch("ag2_research.upgrade._replace", side_effect=OSError("fixture")):
            with self.assertRaises(OSError):
                self.migrate()
        self.assertEqual(self.q.status()["counts"], {"failed": 1})
        self.assertEqual(self.q.resume_refusals()["eligible"], ["first"])
        self.assertEqual(self.migrate()["refusal_resumptions"]["queued"], ["first"])
