"""Offline group reservations, resume boundaries and independent receipts."""

import hashlib
import json
import runpy
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from io import StringIO
from pathlib import Path
from threading import Barrier
from unittest.mock import patch

from ag2_research.cli import main
from ag2_research.policy import ASTRA, FABLE, OPUS, PROJECT, SONNET, SONNET_55
from ag2_research.queue import Queue, initialize
from ag2_research.start import initial_tasks
from ag2_research.terminal import Terminal

WORKSPACE = Path(__file__).resolve().parents[1] / "scripts/ag2_workspace"
V5 = json.loads((WORKSPACE / "model-orders/user-20261226-1727.json").read_text())
V6_FILE = WORKSPACE / "model-orders/user-20261228-0109.json"
V6 = json.loads(V6_FILE.read_text())


def job(key, role="hypothesis", **kwargs):
    return dict(id=key, role=role, heads=["CAGE"], question="Synthetic check", **kwargs)


class GroupTests(unittest.TestCase):
    def setUp(self):
        self.read_terminal = self.enterContext(
            patch("ag2_research.terminal.read_terminal", return_value=Terminal("unknown"))
        )
        sandbox = tempfile.TemporaryDirectory()
        self.addCleanup(sandbox.cleanup)
        self.root = Path(sandbox.name) / "research" / PROJECT
        initialize(self.root, "1" * 40)
        self.queue = Queue(self.root)

    def cli(self, *args, error=None):
        with patch("sys.stdout", StringIO()) as out, patch("sys.stderr", StringIO()) as err:
            code = main(["--root", str(self.root), *map(str, args)])
        if error:
            self.assertEqual(code, 1)
            self.assertIn(error, err.getvalue())
            self.assertEqual(out.getvalue(), "")
            return
        self.assertEqual(code, 0, err.getvalue())
        return json.loads(out.getvalue())

    def finish(self, claim, disposition="negative", report="Mock report"):
        folder = Path(claim["directory"])
        self.queue.bind(claim["ticket"], "agent-" + claim["id"])
        (folder / "report.md").write_text(report)
        (folder / "result.json").write_text(json.dumps(
            dict(disposition=disposition, summary="No difference.", sources=["fixture row 1"])
        ))
        self.queue.complete(claim["ticket"])

    def jobs(self):
        return {j["id"]: j for j in Queue(self.root).status()["jobs"]}

    def legacy_receipt(self, claim, outcome, *, state="failed"):
        """Restore a historical attempt that the current fail command cannot create."""
        self.assertIn(outcome, ("safety", "access", "blocked"))
        with self.queue._transaction(write=True) as db:
            closed = db.execute(
                """UPDATE attempts SET ended=started, outcome=?, detail='legacy fixture'
                   WHERE ticket=? AND task=? AND ended IS NULL""",
                (outcome, claim["ticket"], claim["id"]),
            )
            self.assertEqual(closed.rowcount, 1)
            changed = db.execute("UPDATE tasks SET state=? WHERE id=? AND state='active'",
                                 (state, claim["id"]))
            self.assertEqual(changed.rowcount, 1)

    def check_inputs(self, claim, *reports):
        message = claim["spawn"]["message"]
        inputs, _ = json.JSONDecoder().raw_decode(message.split("Inputs: ", 1)[1])
        self.assertCountEqual(inputs, [r["directory"] + "/report.md" for r in reports])

    def test_v6_seed_fits_as_ten_individuals_and_two_trios(self):
        self.queue.record_order(V6)
        self.queue.add(initial_tasks())
        individuals = self.cli("claim", "--count", "16")
        self.assertEqual(len(individuals), 10)
        for name in ("cross-context", "cross-layer"):
            self.assertEqual(len(self.cli("claim-group", "--id", name)), 3)
        before = self.queue.status()
        self.assertEqual(before["counts"], {"active": 16})
        self.assertTrue(all(a["agent"] is None for a in before["active"]))
        self.assertEqual(len({a["ticket"] for a in before["active"]}), 16)
        self.assertEqual(Queue(self.root).add(initial_tasks())["added"], [])
        self.assertFalse(self.cli("model-order", V6_FILE)["changed"])
        self.assertEqual(self.cli("claim-group", "--id", "cross-layer"), [])
        self.assertEqual(self.cli("claim", "--count", "16"), [])
        self.assertEqual(self.queue.status(), before)

    def test_cli_returns_identical_briefs_and_disjoint_native_receipts(self):
        self.cli("model-order", V6_FILE)
        source = self.root / "data/source.txt"
        source.write_text("fixture")
        metadata = dict(
            data_type="synthetic", data_sources=["fixture"],
            research_question="What changes?", ag2_connection="CAGE comparison",
            expected_contribution="Test the implementation", decision_impact="Check next step",
        )
        spec = job("work", track="method", inputs=["data/source.txt"], after=["prep"], **metadata)
        batch = [job("prep", "analysis"), spec, job("child", "reading", after=["work"])]
        (self.root / "config/batch.json").write_text(json.dumps(batch))
        self.cli("add", "config/batch.json")
        self.assertEqual(self.cli("claim-group", "--id", "work"), [])
        (prep,) = self.cli("claim", "--count", "16")
        self.finish(prep)
        self.cli("claim", "--id", "work", error="claim-group")
        self.assertEqual(self.cli("claim", "--count", "16"), [])
        packets = self.cli("claim-group", "--id", "work")
        ids = ["work", "parallel-opus-work", "parallel-fable-work"]
        self.assertEqual([p["id"] for p in packets], ids)
        self.assertEqual(len({p["ticket"] for p in packets}), 3)
        self.assertEqual(len({p["directory"] for p in packets}), 3)
        briefs = set()
        for item in packets:
            self.assertEqual(set(item), {"id", "ticket", "directory", "spawn"})
            spawn = item["spawn"]
            self.assertFalse(spawn["fork_context"])
            self.assertIn(spec["question"], spawn["message"])
            self.assertIn(json.dumps(metadata, sort_keys=True), spawn["message"])
            self.assertIn(str(source), spawn["message"])
            self.assertIn(prep["directory"] + "/report.md", spawn["message"])
            self.assertIn("Primary contribution: method", spawn["message"])
            self.assertTrue(Path(item["directory"]).is_dir())
            briefs.add(spawn["message"].replace(item["directory"], "<folder>"))
        self.assertEqual(len(briefs), 1)
        specs = {r["id"]: json.loads(r["spec"]) for r in self.queue.records()}
        for name in ids:
            self.assertEqual(specs[name], dict(specs["work"], id=name))
        status = self.cli("status")
        self.assertEqual([j["id"] for j in status["jobs"] if j.get("group_id") == "work"], ids)
        self.assertEqual([a["ticket"] for a in status["active"]], [p["ticket"] for p in packets])
        self.assertEqual(self.cli("claim", "--id", "child"), [])
        self.finish(packets[0])
        self.assertEqual(self.cli("claim-group", "--id", "work"), [])
        (child,) = self.cli("claim", "--id", "child")
        self.check_inputs(child, packets[0])
        self.assertEqual([a["ticket"] for a in self.cli("status")["active"]],
                         [item["ticket"] for item in [*packets[1:], child]])
        for peer in packets[1:]:
            self.assertEqual(self.cli("claim", "--id", "child"), [])
            self.finish(peer)
        self.assertEqual(self.queue.status()["counts"], {"negative": 4, "active": 1})

    def test_all_five_groups_are_independent_and_terminal_after_any_failure(self):
        self.queue.record_order(V6)
        trios = ("hypothesis", "synthesis", "challenge")
        roles = (*trios, "direction", "methods")
        self.queue.add([job(role, role) for role in roles])
        for role in roles:
            with self.subTest(role=role):
                packets = self.queue.claim_group(role)
                expected = [(ASTRA, "xhigh"), (OPUS, "xhigh")]
                if role in trios:
                    expected.append((FABLE, "high"))
                self.assertEqual(
                    [(p["spawn"]["model"], p["spawn"]["reasoning_effort"]) for p in packets],
                    expected,
                )
                self.assertEqual(Queue(self.root).claim_group(role), [])
                for i, item in enumerate(packets):
                    cause = ("refused", "timeout", "failed")[i]
                    self.assertEqual(self.queue.fail(item["ticket"], cause, "mock")["state"], "failed")
                    self.assertEqual(self.queue.claim(job_id=item["id"]), [])
                self.assertEqual(self.queue.claim_group(role), [])
        self.assertEqual(self.queue.status()["counts"], {"failed": 13})
        self.assertEqual(self.queue.claim(16), [])

    def test_only_matching_unstarted_manual_peer_can_be_adopted(self):
        self.queue.record_order(V5)
        self.queue.add([job("source"), job("parallel-opus-source"), job("other"),
                        job("parallel-opus-other", decision_impact="Different context")])
        self.queue.record_order(V6)
        before = self.queue.records()
        for key in ("parallel-opus-source", "parallel-fable-source"):
            with self.assertRaisesRegex(ValueError, "original"):
                self.queue.claim_group(key)
        with self.assertRaisesRegex(ValueError, "claim-group"):
            self.queue.claim(job_id="parallel-opus-source")
        with self.assertRaisesRegex(ValueError, "mismatched"):
            self.queue.claim_group("other")
        self.assertEqual(self.queue.records(), before)
        packets = self.queue.claim_group("source")
        self.assertEqual([item["id"] for item in packets],
                         ["source", "parallel-opus-source", "parallel-fable-source"])
        self.assertEqual(self.queue.status()["counts"], {"active": 3, "queued": 2})
        self.assertEqual(self.queue.claim(16), [])

    def test_prior_active_blocked_closed_and_held_tasks_are_never_replaced(self):
        self.queue.record_order(V5)
        for state in ("active", "blocked", "failed", "negative", "held"):
            for key in (state, "parallel-opus-" + state):
                self.queue.add([job(key)])
            name = "parallel-opus-" + state
            if state == "held":
                self.queue.hold([name], "waiting")
                continue
            (packet,) = self.queue.claim(job_id=name)
            if state == "negative":
                self.finish(packet)
            elif state == "blocked":
                self.queue.await_data_access(packet["ticket"], dataset_id="demo", request_id="ask")
            elif state != "active":
                self.queue.fail(packet["ticket"], state, "mock")
        self.queue.add([job("original"), job("parallel-opus-original")])
        self.queue.claim(job_id="original")
        self.queue.record_order(V6)
        before = self.queue.status()
        for key in ("active", "blocked", "failed", "negative", "held", "original"):
            self.assertEqual(Queue(self.root).claim_group(key), [])
        self.assertEqual(self.queue.claim(16), [])
        self.assertEqual(self.queue.status(), before)

    def test_resumed_stale_task_rows_cannot_issue_new_packets(self):
        self.queue.record_order(V5)
        self.queue.add([job("a"), job("parallel-opus-a"), job("b"), job("parallel-opus-b"),
                        job("c"), job("d")])
        self.queue.hold(["parallel-opus-a", "c"], "hold")
        (old,) = self.queue.claim(job_id="parallel-opus-b")
        self.legacy_receipt(old, "access")
        self.queue.record_order(V6)
        issued = self.queue.claim_group("d")
        self.legacy_receipt(issued[1], "access")
        with self.queue._transaction(write=True) as db:
            db.execute("UPDATE tasks SET state='queued',attempts=0")
        before = self.queue.status()
        resumed = Queue(self.root)
        for key in ("a", "b", "c", "d"):
            self.assertEqual(resumed.claim_group(key), [])
        self.assertEqual(resumed.claim(16), [])
        with self.assertRaisesRegex(ValueError, "unknown or closed"):
            resumed.fail(issued[0]["ticket"], "failed", "stale")
        self.assertEqual(resumed.status(), before)

    def test_terminal_peer_failure_does_not_hide_completed_reports(self):
        self.queue.record_order(V6)
        self.queue.add([job("base"), job("ready", "analysis", after=["base"])])
        base, peer, third = self.queue.claim_group("base")
        self.queue.add([job("missing", "analysis", after=["parallel-fable-base"])])
        self.queue.fail(third["ticket"], "timeout", "transient outage")
        self.assertEqual(self.queue.claim(16), [])
        self.finish(base)
        self.assertEqual(self.queue.status()["counts"], {"negative": 1, "queued": 2, "active": 1, "failed": 1})
        children = self.queue.claim(16)
        self.assertEqual([x["id"] for x in children], ["ready", "missing"])
        for child in children:
            self.check_inputs(child, base)
            self.assertEqual(self.jobs()[child["id"]]["dependency_gaps"],
                             {peer["id"]: "active", third["id"]: "failed"})
        self.finish(peer)
        self.assertEqual(self.queue.claim(16), [])
        status = self.jobs()
        self.assertEqual(status["base"]["group_gaps"], {"parallel-fable-base": "failed"})
        self.assertEqual(status["missing"]["dependency_gaps"], {"parallel-fable-base": "failed"})

    def test_substituted_peer_is_recorded_per_attempt_after_restart(self):
        self.queue.record_order(V6)
        child = job("child", "analysis", after=["base"])
        self.queue.add([job("base"), child])
        base, peer, third = self.queue.claim_group("base")
        self.finish(peer, "report", "early")
        self.assertEqual(self.jobs()["child"]["state"], "queued")
        first, = Queue(self.root).claim()
        self.check_inputs(first, peer)
        receipt = dict(attempt=1, source=peer["id"], source_attempt=1,
                       report_hash=hashlib.sha256(b"early").hexdigest())
        self.assertEqual(self.jobs()["child"]["dependency_reports"], [receipt])
        self.finish(base, "report", "late")
        self.finish(third)
        self.assertNotIn("dependency_gaps", self.jobs()["child"])
        self.assertEqual(self.jobs()["child"]["dependency_reports"], [receipt])
        self.assertEqual(self.queue.add([child])["added"], [])
        self.queue.fail(first["ticket"], "failed", "transient outage")
        self.assertEqual(self.queue.status()["active"], [])
        retry, = Queue(self.root).claim()
        self.check_inputs(retry, base)
        self.finish(retry)
        self.assertEqual(self.jobs()["child"]["dependency_reports"], [
            receipt, dict(attempt=2, source="base", source_attempt=1,
                          report_hash=hashlib.sha256(b"late").hexdigest()),
        ])

    def test_all_available_named_members_once_including_duplicate_staged_paths(self):
        self.queue.record_order(V6)
        self.queue.add([job("base")])
        base, peer, third = self.queue.claim_group("base")
        self.finish(base)
        self.finish(peer, "report")
        pair = [peer["id"], third["id"]]
        self.queue.add([
            job("all", "reading", after=["base", *pair], inputs=["experiments/base/1/report.md"]),
            job("pair", "reading", after=pair),
            job("verify", "verification", after=pair),
        ])
        both, one = self.queue.claim(16)
        self.check_inputs(both, base, peer)
        self.check_inputs(one, peer)
        self.assertEqual([r["source"] for r in self.jobs()["all"]["dependency_reports"]],
                         ["base", peer["id"]])
        self.assertEqual(self.queue.claim(job_id="verify"), [])
        self.finish(third)
        verification, = self.queue.claim()
        self.check_inputs(verification, peer, third)

    def test_technical_failure_uses_first_peer_for_each_child_in_explicit_group(self):
        self.queue.record_order(V6)
        self.queue.add([job("base"), job("second", "methods"), job("plain", "analysis")])
        base, peer, third = self.queue.claim_group("base")
        other, alternate = self.queue.claim_group("second")
        self.queue.add([
            job("next", "synthesis", after=["base", "second", alternate["id"], "plain"]),
            job("verify", "verification", after=["base"]),
        ])
        self.queue.fail(base["ticket"], "failed", "서버 접근 불가 503")
        with patch("ag2_research.queue._now", return_value=100):
            self.finish(third)
        with patch("ag2_research.queue._now", return_value=200):
            self.finish(peer)
        self.assertEqual(self.queue.claim_group("next"), [])
        self.finish(other)
        self.assertEqual(self.queue.claim_group("next"), [])
        plain, = self.queue.claim(16)
        self.finish(plain)
        self.assertEqual(self.queue.claim(16), [])
        children = Queue(self.root).claim_group("next")
        self.assertEqual(len(children), 3)
        jobs = self.jobs()
        for child in children:
            self.check_inputs(child, third, other, plain)
            self.assertCountEqual([r["source"] for r in jobs[child["id"]]["dependency_reports"]],
                                  [third["id"], other["id"], plain["id"]])
        self.assertEqual(jobs[alternate["id"]]["state"], "active")
        self.assertEqual(jobs["verify"]["state"], "queued")
        self.assertEqual(self.queue.claim_group("base"), [])

    def test_legacy_manual_pair_does_not_supply_a_substitute(self):
        self.queue.record_order(V5)
        self.queue.add([job("base"), job("parallel-opus-base"), job("child", "analysis", after=["base"])])
        base, peer = self.queue.claim(16)
        self.finish(peer)
        self.queue.record_order(V6)
        self.assertEqual(self.queue.claim(16), [])
        self.queue.fail(base["ticket"], "failed", "outage")
        self.assertEqual(self.queue.claim(16), [])

    def test_legacy_restriction_receipts_still_block_group_handoffs(self):
        self.queue.record_order(V6)
        receipts = []
        for outcome in ("safety", "access", "blocked"):
            with self.subTest(outcome=outcome):
                name, wait, group = "base-" + outcome, "wait-" + outcome, "from-peer-" + outcome
                self.queue.add([job(name, "methods"), job(wait, "analysis", after=[name])])
                base, peer = self.queue.claim_group(name)
                self.finish(base)
                self.queue.add([
                    job(group, "synthesis", after=[peer["id"]]),
                    job("pinned-" + outcome, "reading", inputs=[f"experiments/{name}/1/report.md"]),
                ])
                # Even a stale queued task row must respect its closed receipt.
                state = "blocked" if outcome == "blocked" else "queued"
                self.legacy_receipt(peer, outcome, state=state)
                receipts.append((peer["ticket"], outcome))
                if state == "blocked":
                    self.assertEqual(self.jobs()[peer["id"]]["state"], "legacy_blocked")
                (Path(base["directory"]) / "report.md").write_text("must not be read")
                self.assertEqual(self.queue.claim(16), [])
                self.assertEqual(self.queue.claim_group(group), [])
                with self.queue._transaction(write=True) as db:
                    db.execute("UPDATE tasks SET state='failed' WHERE id=?", (peer["id"],))
                self.assertEqual(Queue(self.root).claim(16), [])
                self.assertEqual(self.queue.claim_group(group), [])
                self.assertEqual(self.jobs()[wait]["dependency_gaps"], {peer["id"]: outcome})
        status = self.queue.status()
        self.assertEqual([(r["ticket"], r["outcome"]) for r in status["failures"]], receipts)
        self.assertEqual(status["pending_data_access"], [])
        self.assertEqual(status["access_waits"], [])

    def test_late_legacy_block_follows_reports_staged_files_groups_and_pending_retries(self):
        self.queue.record_order(V6)
        self.queue.add([job("start", "methods"), job("child", "analysis", after=["start"]),
                        job("retry", "reading", after=["start"])])
        base, peer = self.queue.claim_group("start")
        self.finish(peer)
        child, retry = self.queue.claim(16)
        self.finish(child, "report")
        self.queue.fail(retry["ticket"], "timeout", "provider timeout")
        self.queue.add([
            job("middle", "methods", inputs=["experiments/child/1/report.md"]),
            job("via-after", "analysis", after=["child"]),
            job("via-file", "analysis", inputs=["experiments/child/1/report.md"]),
            job("unrelated", "reading"),
        ])
        middle, active = self.queue.claim_group("middle")
        self.finish(middle)
        self.queue.add([job("last", "reading", after=["middle"]),
                        job("final", "hypothesis", inputs=["experiments/middle/1/report.md"])])
        self.legacy_receipt(base, "access")
        resumed = Queue(self.root)
        before = resumed.records()
        status = resumed.status()
        jobs = {j["id"]: j for j in status["jobs"]}
        for key in ("child", "middle", "via-file", "via-after", "last", "final", active["id"]):
            self.assertEqual(jobs[key]["dependency_gaps"]["start"], "access")
        self.assertEqual(jobs["retry"]["retry_blocked"], {"start": "access"})
        self.assertTrue(jobs[active["id"]]["interrupt_required"])
        ticket, = status["active"]
        self.assertEqual(ticket["ticket"], active["ticket"])
        self.assertTrue(ticket["interrupt_required"])
        self.assertEqual(ticket["dependency_blocks"], {"start": "access"})
        self.assertEqual(resumed.claim_group("final"), [])
        self.assertEqual(resumed.claim(job_id="retry"), [])
        self.assertEqual(resumed.records(), before)
        self.assertEqual([item["id"] for item in resumed.claim(16)], ["unrelated"])
        self.finish(active)
        self.assertEqual(resumed.claim(16), [])

    def test_late_hold_follows_staged_files_and_completed_report(self):
        self.queue.record_order(V6)
        self.queue.add([job("source", "reading")])
        first, = self.queue.claim()
        (Path(first["directory"]) / "partial.txt").write_text("fixture")
        self.queue.fail(first["ticket"], "timeout", "mock")
        self.queue.add([job("child", "reading", inputs=["experiments/source/1/partial.txt"]),
                        job("grandchild", "reading", after=["child"])])
        child, = self.queue.claim(job_id="child")
        self.finish(child)
        self.queue.hold(["source"], "restricted")
        self.assertEqual(self.queue.claim(16), [])
        self.assertEqual(self.jobs()["grandchild"]["dependency_gaps"], {"source": "held"})

    def test_prior_failure_text_does_not_block_pending_retries_or_completed_handoffs(self):
        self.queue.record_order(V6)
        self.queue.add([job("old", "reading"), job("pending", "reading"),
                        job("allowed", "analysis", after=["old"])])
        for item in self.queue.claim(16):
            self.queue.fail(item["ticket"], "failed", "temporary outage")
        fallback, = self.queue.claim(job_id="old")
        self.finish(fallback, "report")
        with self.queue._transaction(write=True) as db:
            db.execute("UPDATE attempts SET detail='access denied' WHERE number=1")
        jobs = self.jobs()
        self.assertNotIn("retry_blocked", jobs["pending"])
        self.assertNotIn("dependency_gaps", jobs["allowed"])
        retry, allowed = Queue(self.root).claim(16)
        self.assertEqual((retry["id"], retry["spawn"]["model"]), ("pending", ASTRA))
        self.assertEqual(allowed["id"], "allowed")
        self.check_inputs(allowed, fallback)
        self.assertEqual([(a["outcome"], a["detail"]) for a in self.queue.status()["failures"]],
                         [("failed", "access denied")] * 2)

    def test_hold_receipts_stop_substitution_and_keep_existing_children_held(self):
        self.queue.record_order(V6)
        self.queue.add([job("base", "methods"), job("waiting", "reading", after=["base"]),
                        job("held", "reading", after=["base"])])
        self.queue.hold(["held"], "preserve this hold")
        base, peer = self.queue.claim_group("base")
        self.finish(peer)
        self.assertEqual(self.queue.claim(job_id="held"), [])
        self.queue.fail(base["ticket"], "timeout", "outage")
        # Simulate a partial restore with a hold receipt and stale task states.
        with self.queue._transaction(write=True) as db:
            db.execute("UPDATE tasks SET state='queued' WHERE id='base'")
        self.queue.hold(["base"], "manual restriction")
        with self.queue._transaction(write=True) as db:
            db.execute("UPDATE tasks SET state='failed' WHERE id='base'")
        before = self.queue.status()
        self.assertEqual(Queue(self.root).claim(16), [])
        self.assertEqual(self.queue.status(), before)
        self.assertEqual(self.jobs()["waiting"]["dependency_gaps"], {"base": "held"})
        self.assertEqual(self.jobs()["held"]["hold_reason"], "preserve this hold")

    def test_held_group_peer_prevents_input_access_and_dispatch(self):
        self.queue.record_order(V6)
        source = self.root / "data/pinned"
        source.write_text("original")
        self.queue.add([job(name, "methods", inputs=["data/pinned"])
                        for name in ("base", "parallel-opus-base")])
        self.queue.hold(["parallel-opus-base"], "keep held")
        source.write_text("changed")
        before = self.queue.status()
        self.assertEqual(self.queue.claim_group("base"), [])
        self.assertEqual(self.queue.status(), before)

    def test_hash_mismatch_can_only_skip_an_unnamed_alternative(self):
        self.queue.record_order(V6)
        self.queue.add([job("base"), job("child", after=["base"])])
        base, peer, third = self.queue.claim_group("base")
        self.finish(peer)
        report = Path(peer["directory"]) / "report.md"
        report.write_text("replaced")
        before = self.queue.status()
        with self.assertRaisesRegex(ValueError, "dependency changed: parallel-opus-base"):
            self.queue.claim_group("child")
        self.assertEqual(self.queue.status(), before)
        self.assertFalse((self.root / "experiments/child").exists())
        self.finish(third)
        children = self.queue.claim_group("child")
        self.assertEqual(len(children), 3)
        status = self.jobs()
        for child in children:
            self.check_inputs(child, third)
            self.assertEqual([r["source"] for r in status[child["id"]]["dependency_reports"]],
                             [third["id"]])
        self.queue.add([job("ok", "reading", after=[third["id"]]),
                        job("both", "reading", after=[peer["id"], third["id"]])])
        before = self.queue.status()
        with self.assertRaisesRegex(ValueError, "dependency changed: parallel-opus-base"):
            self.queue.claim(16)
        self.assertEqual(self.queue.status(), before)
        self.assertFalse((self.root / "experiments/ok").exists())
        self.assertEqual(self.jobs()[base["id"]]["state"], "active")

    def test_cutover_surfaces_half_pairs_and_prior_restrictions_without_replaying(self):
        self.queue.record_order(V5)
        self.queue.add([job("one"), job("parallel-opus-one"), job("two", "survey"),
                        job("declined", "reading")])
        self.queue.claim(job_id="one")
        attempt, = self.queue.claim(job_id="two")
        self.legacy_receipt(attempt, "access", state="queued")
        opus, = self.queue.claim(job_id="declined")
        self.queue.fail(opus["ticket"], "refused", "provider safety refusal, data access denied")
        result = self.queue.record_order(V6)
        self.assertEqual(result["held_at_cutover"], ["parallel-opus-one"])
        self.assertEqual(result["restricted_at_cutover"], ["two"])
        self.assertEqual(self.queue.status()["counts"], {"active": 1, "failed": 1, "held": 1, "queued": 1})
        self.assertEqual([(a["task"], a["outcome"]) for a in self.queue.status()["failures"]],
                         [("two", "access"), ("declined", "refused")])
        fallback, = Queue(self.root).claim(job_id="declined")
        self.assertEqual(fallback["spawn"]["model"], ASTRA)
        self.assertEqual(self.queue.claim(16), [])
        self.assertEqual(self.queue.claim_group("one"), [])

    def test_missing_files_1080_preserves_invalid_through_status_and_next_claim(self):
        self.queue.record_order(V6)
        self.queue.add([job("missing-1080", "data_discovery")])
        first, = self.cli("claim", "--id", "missing-1080")
        self.assertEqual(first["spawn"]["model"], SONNET)
        detail = ("Terminal narrative only, report.md and result.json absent. "
                  "Search snippets not accepted. No permission or safety issue reported.")
        result = self.cli("fail", first["ticket"], "invalid", detail)
        self.assertEqual(result["state"], "queued")
        snapshot = self.cli("status")
        receipt, = snapshot["failures"]
        self.assertEqual((receipt["outcome"], receipt["detail"]), ("invalid", detail))
        self.assertNotIn("retry_blocked", snapshot["jobs"][0])
        self.assertEqual(snapshot["pending_data_access"], [])
        second, = self.cli("claim", "--id", "missing-1080")
        self.assertEqual((second["spawn"]["model"], second["spawn"]["reasoning_effort"]),
                         (SONNET_55, "xhigh"))

    def test_model_refusal_preserves_receipt_and_uses_next_assignment_once(self):
        self.queue.record_order(V6)
        for i, detail in enumerate((
            "Bio refusal",
            "provider safety restriction",
            "stop_reason=refusal, content_filter",
            "모델 응답 거절 (안전 정책)",
        )):
            with self.subTest(detail=detail):
                name = f"declined-{i}"
                self.queue.add([job(name, "reading")])
                opus, = self.cli("claim", "--id", name)
                self.assertEqual(opus["spawn"]["model"], OPUS)
                self.assertEqual(self.cli("fail", opus["ticket"], "refused", detail)["state"], "queued")
                status = self.cli("status")
                self.assertNotIn("retry_blocked", status["jobs"][-1])
                receipt = status["failures"][-1]
                self.assertEqual((receipt["outcome"], receipt["detail"]), ("refused", detail))
                astra, = self.cli("claim", "--id", name)
                self.assertEqual((astra["spawn"]["model"], astra["spawn"]["reasoning_effort"]),
                                 (ASTRA, "high"))
                self.assertEqual(self.cli("fail", astra["ticket"], "refused", detail)["state"], "failed")
                self.assertEqual(self.cli("claim", "--id", name), [])

    def test_model_refusal_leaves_parallel_reports_and_live_children_usable(self):
        self.queue.record_order(V6)
        self.queue.add([job("pair", "methods"), job("first", "reading", after=["pair"]),
                        job("next", "analysis", after=["pair"])])
        astra, opus = self.queue.claim_group("pair")
        self.finish(astra, "report")
        child, = self.queue.claim(job_id="first")
        detail = "provider safety refusal, access denied"
        self.assertEqual(self.queue.fail(opus["ticket"], "refused", detail)["state"], "failed")
        receipt, = self.queue.status()["failures"]
        self.assertEqual((receipt["ticket"], receipt["outcome"], receipt["detail"]),
                         (opus["ticket"], "refused", detail))
        self.assertNotIn("interrupt_required", self.jobs()[child["id"]])
        self.assertEqual(self.jobs()["pair"]["group_gaps"], {opus["id"]: "failed"})
        sibling, = Queue(self.root).claim(16)
        self.check_inputs(sibling, astra)
        self.assertEqual(self.queue.claim_group("pair"), [])

    def test_only_a_specific_user_access_request_can_block_a_job(self):
        self.queue.record_order(V6)
        self.queue.add([job("task", "reading")])
        item, = self.queue.claim()
        ticket = item["ticket"]
        self.queue.bind(ticket, "agent1")
        before = self.queue.status()
        folder = Path(item["directory"])
        (folder / "report.md").write_text("incomplete")
        for cause in ("safety", "access", "blocked", "user_data_request"):
            with self.subTest(cause=cause):
                with self.assertRaisesRegex(ValueError, "failure category"):
                    self.queue.fail(ticket, cause, "manual override")
                with self.assertRaises(SystemExit) as error:
                    self.cli("fail", ticket, cause, "manual override")
                self.assertEqual(error.exception.code, 2)
                (folder / "result.json").write_text(json.dumps(
                    dict(disposition=cause, summary="temporary", sources=["source"])))
                with self.assertRaisesRegex(ValueError, "disposition"):
                    self.queue.complete(ticket)
        self.read_terminal.return_value = Terminal("returned", "turn")
        for dataset, request in (("", "ask"), ("sample", ""), ("sample", "token=private")):
            with self.assertRaisesRegex(ValueError, "identifier"):
                self.queue.await_data_access(ticket, dataset_id=dataset, request_id=request)
        self.assertEqual(self.queue.status(), before)

    def test_access_resolution_keeps_task_progress_route_and_retry_budget(self):
        self.queue.record_order(V6)
        self.queue.add([job("solo", "reading"), job("later", "analysis", after=["solo"])])
        first, = self.cli("claim", "--id", "solo")
        self.queue.bind(first["ticket"], "first-reader")
        prior = Path(first["directory"])
        (prior / "progress.md").write_text("one step completed")
        self.read_terminal.return_value = Terminal("returned", "turn")
        wait = self.cli("await-data-access", first["ticket"], "--dataset-id", "sample", "--request-id", "ask1")
        self.assertEqual(wait, {"id": "solo", "state": "blocked"})
        self.read_terminal.assert_called_with(self.root, "first-reader")
        status = self.cli("status")
        self.assertEqual(status["active"], [])
        self.assertEqual(status["failures"], [])
        receipt, = status["access_waits"]
        self.assertEqual((receipt["ticket"], receipt["agent"]), (first["ticket"], "first-reader"))
        self.assertIsNone(receipt["data_access"]["decision"])
        self.assertEqual(status["pending_data_access"],
                         [{"task": "solo", "dataset_id": "sample", "request_id": "ask1"}])
        self.assertEqual(self.queue.claim(16), [])
        self.assertIn("solo · sample · ask1", Path(self.queue.report(force=True)["path"]).read_text())
        for request, dataset in (("ask1", "other"), ("wrong", "sample")):
            self.cli("resolve-data-access", request, "granted", "--dataset-id", dataset, error="no matching")
        self.assertEqual(self.queue.status()["pending_data_access"], status["pending_data_access"])
        self.queue.record_order(dict(id="order2", effective_kst="2026-12-29T00:00:00+09:00",
                                     routes={"reading": [[ASTRA, "max"]]}))
        resolve = ("resolve-data-access", "ask1", "granted", "--dataset-id", "sample")
        self.assertEqual(self.cli(*resolve)["changed"], ["solo"])
        self.assertEqual(self.cli(*resolve)["changed"], [])
        self.assertEqual(self.cli("status")["pending_data_access"], [])
        self.assertEqual(self.jobs()["solo"]["state"], "queued")
        second, = self.cli("claim", "--id", "solo")
        self.assertEqual(second["spawn"]["model"], OPUS)
        self.assertEqual(second["spawn"]["reasoning_effort"], "xhigh")
        self.assertIn(str(prior), second["spawn"]["message"])
        self.assertIn("sample", second["spawn"]["message"])
        self.assertNotEqual(second["ticket"], first["ticket"])
        self.assertEqual((prior / "progress.md").read_text(), "one step completed")
        self.assertEqual(self.queue.fail(second["ticket"], "refused", "Bio refusal")["state"], "queued")
        fallback, = self.queue.claim()
        self.assertEqual(fallback["spawn"]["model"], ASTRA)
        self.assertEqual(fallback["spawn"]["reasoning_effort"], "high")
        self.queue.await_data_access(fallback["ticket"], dataset_id="sample2", request_id="ask2")
        self.assertEqual(self.cli(*resolve)["changed"], [])
        self.assertEqual(self.queue.claim(16), [])
        self.queue.resolve_data_access("ask2", "sample2", "granted")
        resumed, = self.queue.claim()
        self.assertEqual(resumed["spawn"]["model"], ASTRA)
        self.finish(resumed, "report")
        child, = self.queue.claim(16)
        self.check_inputs(child, resumed)
        self.assertEqual(self.jobs()["solo"]["attempts"], 4)
        status = self.cli("status")
        self.assertEqual([(a["ticket"], a["data_access"]["decision"]) for a in status["access_waits"]],
                         [(first["ticket"], "granted"), (fallback["ticket"], "granted")])
        self.assertEqual([(a["ticket"], a["outcome"]) for a in status["failures"]],
                         [(second["ticket"], "refused")])

    def test_grant_resumes_only_the_paused_panelist_once(self):
        self.queue.record_order(V6)
        self.queue.add([job("pair", "methods"), job("after", "reading", after=["pair"]),
                        job("verify", "verification", after=["pair"])])
        base, peer = self.queue.claim_group("pair")
        self.queue.await_data_access(base["ticket"], dataset_id="source", request_id="q")
        self.assertNotIn("interrupt_required", self.jobs()[peer["id"]])
        self.finish(peer)
        child, = self.queue.claim(16)
        self.check_inputs(child, peer)
        self.queue.resolve_data_access("q", "source", "granted")
        self.assertEqual(self.queue.claim_group("pair"), [])
        with ThreadPoolExecutor(max_workers=2) as executor:
            results = list(executor.map(lambda _: Queue(self.root).claim(16), range(2)))
        resumed, = [item for group in results for item in group]
        self.assertEqual((resumed["id"], resumed["spawn"]["model"]), ("pair", ASTRA))
        self.finish(resumed)
        verify, = self.queue.claim(16)
        self.check_inputs(verify, resumed)
        self.assertEqual(self.jobs()[peer["id"]]["attempts"], 1)

    def test_deny_dataset_a_and_grant_dataset_b_in_the_same_group(self):
        self.queue.record_order(V6)
        self.queue.add([job("pair", "methods")])
        a, b = self.queue.claim_group("pair")
        self.queue.add([job("child", "reading", after=[b["id"]]),
                        job("verify-a", "verification", after=[a["id"]])])
        self.queue.await_data_access(a["ticket"], dataset_id="dataset-a", request_id="ask-a")
        self.queue.await_data_access(b["ticket"], dataset_id="dataset-b", request_id="ask-b")
        self.assertEqual(self.queue.resolve_data_access("ask-a", "dataset-a", "denied")["changed"], [a["id"]])
        self.assertEqual(self.queue.status()["pending_data_access"], [
            {"task": b["id"], "dataset_id": "dataset-b", "request_id": "ask-b"}
        ])
        self.assertEqual(self.queue.claim(16), [])
        self.assertEqual(self.queue.resolve_data_access("ask-b", "dataset-b", "granted")["changed"], [b["id"]])
        self.queue = Queue(self.root)
        status = self.queue.status()
        self.assertEqual(status["failures"], [])
        self.assertEqual(status["pending_data_access"], [])
        self.assertEqual(
            [(r["ticket"], r["data_access"]["dataset_id"], r["data_access"]["decision"])
             for r in status["access_waits"]],
            [(a["ticket"], "dataset-a", "denied"), (b["ticket"], "dataset-b", "granted")],
        )
        jobs = {j["id"]: j for j in status["jobs"]}
        self.assertEqual(jobs[a["id"]]["state"], "failed")
        self.assertNotIn("retry_blocked", jobs[b["id"]])
        self.assertEqual(self.queue.claim_group("pair"), [])
        resumed, = self.queue.claim(16)
        self.assertEqual((resumed["id"], resumed["spawn"]["model"]), (b["id"], OPUS))
        self.assertNotIn("interrupt_required", self.jobs()[b["id"]])
        self.assertIn("dataset-b", resumed["spawn"]["message"])
        self.assertNotIn("dataset-a", resumed["spawn"]["message"])
        self.finish(resumed, "report", "B only")
        child, = self.queue.claim(16)
        self.assertEqual(child["id"], "child")
        self.check_inputs(child, resumed)
        self.assertEqual(self.jobs()["child"]["dependency_reports"], [
            dict(attempt=1, source=b["id"], source_attempt=2, report_hash=hashlib.sha256(b"B only").hexdigest())
        ])
        self.assertEqual(self.jobs()["verify-a"]["dependency_gaps"], {a["id"]: "access"})
        self.assertEqual(self.queue.claim(16), [])

    def test_denial_follows_pinned_files_and_report_receipts_but_spares_an_independent_branch(self):
        self.queue.record_order(V6)
        self.queue.add([job("pair", "methods")])
        independent, denied = self.queue.claim_group("pair")
        self.finish(independent, "report")
        (Path(denied["directory"]) / "partial.txt").write_text("fixture")
        pinned = f"experiments/{denied['id']}/1/partial.txt"
        self.queue.add([
            job("substitute", "analysis", after=[denied["id"]]),
            job("staged", "reading", inputs=[pinned]),
            job("retry", "reading", inputs=[pinned]),
            job("descendant", "reading", after=["substitute"]),
            job("consumer", "analysis", after=["staged"]),
        ])
        substitute, staged, retry = self.queue.claim(16)
        self.check_inputs(substitute, independent)
        self.finish(staged, "report")
        self.queue.fail(retry["ticket"], "timeout", "provider timeout")
        consumer, = self.queue.claim(job_id="consumer")
        self.check_inputs(consumer, staged)
        self.queue.add([
            job("direct", "reading", inputs=[pinned]),
            job("indirect", "reading", inputs=["experiments/staged/1/report.md"]),
            job("sibling-file", "reading", inputs=["experiments/pair/1/report.md"]),
        ])
        self.queue.await_data_access(denied["ticket"], dataset_id="sample", request_id="ask")
        self.queue.resolve_data_access("ask", "sample", "denied")
        self.queue = Queue(self.root)
        jobs = self.jobs()
        reason = {denied["id"]: "access"}
        for name in ("staged", "direct", "indirect", "consumer"):
            self.assertEqual(jobs[name]["dependency_gaps"], reason)
        self.assertEqual(jobs["retry"]["retry_blocked"], reason)
        self.assertEqual(self.queue.claim(job_id="retry"), [])
        self.assertTrue(jobs["consumer"]["interrupt_required"])
        self.assertNotIn("interrupt_required", jobs["substitute"])
        self.assertEqual([(r["ticket"], r.get("dependency_blocks")) for r in self.queue.status()["active"]],
                         [(substitute["ticket"], None), (consumer["ticket"], reason)])
        self.assertEqual([r["source"] for r in jobs["substitute"]["dependency_reports"]], [independent["id"]])
        self.finish(substitute)
        descendant, sibling_file = self.queue.claim(16)
        self.assertEqual([descendant["id"], sibling_file["id"]], ["descendant", "sibling-file"])
        self.check_inputs(descendant, substitute)
        self.check_inputs(sibling_file, independent)
        self.assertEqual(self.queue.claim(16), [])

    def test_late_report_does_not_change_inputs_on_access_resume(self):
        self.queue.record_order(V6)
        self.queue.add([job("pair", "methods"), job("child", "analysis", after=["pair"])])
        late, early = self.queue.claim_group("pair")
        self.finish(early, "report", "original")
        child, = self.queue.claim()
        self.check_inputs(child, early)
        self.queue.await_data_access(child["ticket"], dataset_id="sample", request_id="question")
        self.finish(late, "report", "late")
        self.queue.resolve_data_access("question", "sample", "granted")
        original = Path(early["directory"]) / "report.md"
        original.write_text("changed")
        with self.assertRaisesRegex(ValueError, "dependency changed"):
            self.queue.claim()
        original.write_text("original")
        resumed, = self.queue.claim()
        self.check_inputs(resumed, early)
        self.assertEqual([r["source"] for r in self.jobs()["child"]["dependency_reports"]], [early["id"]] * 2)

    def test_granted_child_resumes_from_its_recorded_peer_after_named_member_is_denied(self):
        self.queue.record_order(V6)
        self.queue.add([job("pair", "methods")])
        named, peer = self.queue.claim_group("pair")
        self.finish(peer, "report", "independent")
        partial = Path(named["directory"]) / "partial.txt"
        partial.write_text("fixture")
        self.queue.add([
            job("child", "analysis", after=["pair"]),
            job("with-file", "analysis", after=["pair"], inputs=["experiments/pair/1/partial.txt"]),
        ])
        child, with_file = self.queue.claim(16)
        self.check_inputs(child, peer)
        self.assertIn(str(partial), with_file["spawn"]["message"])
        jobs = self.jobs()
        original, = jobs["child"]["dependency_reports"]
        self.assertEqual(original["source"], peer["id"])
        self.assertEqual(jobs["with-file"]["dependency_reports"], [original])
        for item in (child, with_file):
            self.queue.await_data_access(item["ticket"], dataset_id="c", request_id="ask-c")
        self.queue.await_data_access(named["ticket"], dataset_id="a", request_id="ask-a")
        self.queue.resolve_data_access("ask-a", "a", "denied")
        granted = self.queue.resolve_data_access("ask-c", "c", "granted")
        self.assertEqual(granted["changed"], ["child", "with-file"])
        claims = Queue(self.root).claim(16)
        self.assertEqual([item["id"] for item in claims], ["child"])
        self.check_inputs(claims[0], peer)
        jobs = self.jobs()
        self.assertEqual(jobs["child"]["dependency_reports"], [original, dict(original, attempt=2)])
        self.assertEqual(jobs["with-file"]["retry_blocked"], {"pair": "access"})
        self.assertEqual(jobs["with-file"]["dependency_reports"], [original])

    def test_one_answer_only_resolves_matching_requests_and_denial_never_retries(self):
        self.queue.record_order(V6)
        self.queue.add([job(k, "analysis") for k in ("one", "two", "three")])
        self.queue.add([job("child", "reading", after=["three"])])
        a, b, c = self.queue.claim(16)
        for item in (a, b):
            self.queue.await_data_access(item["ticket"], dataset_id="demo", request_id="shared")
        with self.assertRaisesRegex(ValueError, "different data"):
            self.queue.await_data_access(c["ticket"], dataset_id="other", request_id="shared")
        self.queue.await_data_access(c["ticket"], dataset_id="demo", request_id="distinct")
        self.assertEqual(self.queue.resolve_data_access("shared", "demo", "granted")["changed"], ["one", "two"])
        self.assertEqual(self.jobs()["three"]["state"], "blocked")
        self.queue.resolve_data_access("distinct", "demo", "denied")
        self.assertEqual(self.jobs()["three"]["state"], "failed")
        self.assertEqual(self.jobs()["child"]["dependency_gaps"], {"three": "access"})
        self.assertEqual(self.queue.claim(job_id="child"), [])
        with self.assertRaisesRegex(ValueError, "already resolved"):
            self.queue.resolve_data_access("distinct", "demo", "granted")
        self.assertEqual([x["id"] for x in self.queue.claim(16)], ["one", "two"])
        self.assertEqual(self.queue.status()["pending_data_access"], [])

    def test_cli_failure_details_do_not_override_the_category_or_route(self):
        self.queue.record_order(V6)
        for i, (cause, detail) in enumerate((
            ("failed", "permission denied writing cache/tmp"),
            ("failed", "not a safety refusal, provider 529"),
            ("failed", "자료 접근 제한"),
            ("invalid", "자료 접근 제한 없음, 사용자 동의 필요 없음"),
            ("interrupted", "접근 권한 부족이 아님"),
            ("failed", "provider HTTP 401 Unauthorized"),
            ("timeout", "provider 401: access denied"),
            ("refused", "안전 정책"),
            ("refused", "provider safety refusal, data access denied"),
            ("refused", "모델 응답 거절, 자료 접근 제한"),
            ("failed", "서버 접근 불가 503, 자료 접근 제한"),
            ("failed", "권한 없음, 모델 이용 불가 529"),
            ("failed", "이용 제한 429, 안전 정책 위반"),
            ("refused", "자료 이용 제한 429"),
            ("failed", "데이터 접근 불가 503"),
            ("failed", "생물안전상 거절, 서버 접근 불가 503"),
            ("failed", "biosafety restriction, 모델 이용 불가 529"),
            ("failed", "이용 제한 429, access denied"),
            ("failed", "서버 접근 불가 503, bio policy"),
            ("failed", "접근 권한 부족으로 서버 접근 불가 503"),
            ("failed", "안전상 이유로 모델 이용 불가 529"),
            ("refused", "HTTP 429 이용 제한, 동의 필요"),
            ("failed", "모델 이용 불가 403"),
            ("failed", "not a biosafety refusal, HTTP 529, access denied"),
            ("failed", "biological risk policy restriction, HTTP 503"),
            ("failed", "refused due to biological risk, HTTP 529"),
            ("failed", "timeout while scoring biological risk variants, safety refusal"),
        )):
            with self.subTest(cause=cause, detail=detail):
                name = f"test-{i}"
                self.queue.add([job(name, "survey")])
                packet, = self.queue.claim(job_id=name)
                self.assertEqual(self.cli("fail", packet["ticket"], cause, detail)["state"], "queued")
                receipt = self.queue.status()["failures"][-1]
                self.assertEqual((receipt["ticket"], receipt["outcome"], receipt["detail"]),
                                 (packet["ticket"], cause, detail))
                retry, = Queue(self.root).claim(job_id=name)
                self.assertEqual((retry["spawn"]["model"], retry["spawn"]["reasoning_effort"]),
                                 (SONNET_55, "xhigh"))
                self.finish(retry)
        self.assertEqual(self.queue.status()["access_waits"], [])

    def test_korean_outages_follow_only_the_approved_fallback(self):
        self.queue.record_order(V6)
        for i, (cause, detail) in enumerate((
            ("failed", "서버 접근 불가 503"),
            ("failed", "서버 접근 불가, 503"),
            ("failed", "모델 이용 불가, 529 overloaded"),
            ("failed", "이용 제한, 429 Retry-After 60"),
            ("refused", "모델 이용 불가 529"),
            ("failed", "이용 제한 429"),
            ("refused", "서버 접근 불가 (HTTP 503)"),
            ("failed", "API 이용 제한 429"),
            ("failed", "HTTP 429 이용 제한"),
            ("failed", "HTTP 503: 서버 접근 불가"),
            ("failed", "not a biosafety refusal, HTTP 529"),
            ("timeout", "timeout while scoring biological risk variants"),
        )):
            with self.subTest(detail=detail):
                name = f"outage-{i}"
                self.queue.add([job(name, "analysis")])
                primary, = self.queue.claim()
                self.assertEqual(primary["spawn"]["model"], OPUS)
                self.assertEqual(self.queue.fail(primary["ticket"], cause, detail)["state"], "queued")
                status = self.queue.status()
                self.assertEqual(status["active"], [])
                self.assertEqual(status["failures"][-1]["outcome"], cause)
                self.assertEqual(status["failures"][-1]["detail"], detail)
                fallback, = Queue(self.root).claim(job_id=name)
                self.assertEqual(fallback["spawn"]["model"], ASTRA)
                self.assertEqual(fallback["spawn"]["reasoning_effort"], "high")
                self.assertEqual(self.queue.fail(fallback["ticket"], cause, detail)["state"], "failed")
                self.assertEqual(self.queue.claim(16), [])

    def test_concurrent_claimers_reserve_at_most_one_whole_group_in_last_slots(self):
        self.queue.record_order(V6)
        self.queue.add([job("a"), job("b")] + [job(f"ordinary-{i}", "reading") for i in range(13)])
        self.assertEqual(len(self.queue.claim(16)), 13)
        barrier = Barrier(6)

        def claim(name):
            barrier.wait(timeout=10)
            return Queue(self.root).claim_group(name)

        with ThreadPoolExecutor(max_workers=6) as pool:
            claims = list(pool.map(claim, ["a", "b"] * 3))
        self.assertCountEqual([len(group) for group in claims], [3, 0, 0, 0, 0, 0])
        running = next(group for group in claims if group)
        waiting = "a" if running[0]["id"] == "b" else "b"
        self.assertEqual(self.queue.status()["counts"], {"active": 16, "queued": 1})
        for item in running[:2]:
            self.finish(item)
            before = self.queue.records()
            self.assertEqual(self.queue.claim_group(waiting), [])
            self.assertEqual(self.queue.records(), before)
            self.assertFalse((self.root / "experiments" / waiting).exists())
        self.finish(running[2])
        self.assertEqual(len(self.queue.claim_group(waiting)), 3)

    def test_changed_input_dependency_and_stale_last_directory_roll_back_whole_group(self):
        self.queue.record_order(V6)
        source = self.root / "data/sample"
        source.write_text("sample")
        self.queue.add([job("p", "reading"), job("a", after=["p"], inputs=["data/sample"])])
        (parent,) = self.queue.claim()
        self.finish(parent)
        before = self.queue.records()
        source.write_text("new")
        with self.assertRaisesRegex(ValueError, "input changed"):
            self.queue.claim_group("a")
        source.write_text("sample")
        report = Path(parent["directory"]) / "report.md"
        report.write_text("replacement")
        with self.assertRaisesRegex(ValueError, "dependency changed"):
            self.queue.claim_group("a")
        report.write_text("Mock report")
        stale = self.root / "experiments/parallel-fable-a/1"
        stale.mkdir(parents=True)
        (stale / "prior.txt").write_text("leave alone")
        with self.assertRaisesRegex(ValueError, "nonempty"):
            self.queue.claim_group("a")
        self.assertEqual((stale / "prior.txt").read_text(), "leave alone")
        self.assertFalse((self.root / "experiments/a").exists())
        self.assertFalse((self.root / "experiments/parallel-opus-a").exists())
        self.assertEqual(self.queue.records(), before)
        self.assertEqual(self.queue.status()["active"], [])
        with self.queue._transaction() as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM attempts").fetchone()[0], 1)

    def test_legacy_preparer_and_long_ids_share_the_original_hash(self):
        prepare = runpy.run_path(str(WORKSPACE / "parallel_opus.py"))["prepare"]
        key = "z" * 96
        suffix = hashlib.sha256(key.encode()).hexdigest()
        self.queue.record_order(V5)
        self.queue.add([job(key), job("other")])
        with self.queue._transaction() as db:
            staged = prepare(self.root, db, key, "x" * 300)
        self.assertEqual(staged["id"], "parallel-opus-" + suffix)
        self.queue.add(json.loads((self.root / staged["batch"]).read_text()))
        self.queue.record_order(V6)
        with self.queue._transaction() as db, self.assertRaisesRegex(ValueError, "claim-group"):
            prepare(self.root, db, "other", "x" * 300)
        self.assertFalse((self.root / "config/parallel-opus-other.json").exists())
        self.assertEqual([x["id"] for x in self.queue.claim_group(key)],
                         [key, staged["id"], "parallel-fable-" + suffix])
        self.assertEqual(Queue(self.root).claim_group(key), [])
