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
from ag2_research.policy import ASTRA, FABLE, OPUS, PROJECT
from ag2_research.queue import Queue, initialize
from ag2_research.start import initial_tasks

WORKSPACE = Path(__file__).resolve().parents[1] / "scripts/ag2_workspace"
V5 = json.loads((WORKSPACE / "model-orders/user-20261226-1727.json").read_text())
V6_FILE = WORKSPACE / "model-orders/user-20261228-0109.json"
V6 = json.loads(V6_FILE.read_text())


def job(key, role="hypothesis", **kwargs):
    return dict(id=key, role=role, heads=["CAGE"], question="Synthetic check", **kwargs)


class GroupTests(unittest.TestCase):
    def setUp(self):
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

    def finish(self, claim):
        folder = Path(claim["directory"])
        self.queue.bind(claim["ticket"], "agent-" + claim["id"])
        (folder / "report.md").write_text("Mock report")
        (folder / "result.json").write_text(json.dumps(
            dict(disposition="negative", summary="No difference.", sources=["fixture row 1"])
        ))
        self.queue.complete(claim["ticket"])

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
        self.finish(packets[0])
        self.assertEqual(self.cli("claim-group", "--id", "work"), [])
        for peer in packets[1:]:
            self.assertEqual(self.cli("claim", "--id", "child"), [])
            self.finish(peer)
        (child,) = self.cli("claim", "--id", "child")
        self.assertIn(packets[0]["directory"] + "/report.md", child["spawn"]["message"])
        self.assertNotIn(packets[1]["directory"], child["spawn"]["message"])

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
        self.queue.fail(old["ticket"], "blocked", "permission")
        self.queue.record_order(V6)
        issued = self.queue.claim_group("d")
        self.queue.fail(issued[1]["ticket"], "access", "restricted")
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
        self.finish(base)
        self.queue.fail(third["ticket"], "timeout", "transient outage")
        self.assertEqual(self.queue.claim(16), [])
        self.finish(peer)
        self.assertEqual([x["id"] for x in self.queue.claim(16)], ["ready"])
        status = {j["id"]: j for j in self.queue.status()["jobs"]}
        self.assertEqual(status["base"]["group_gaps"], {"parallel-fable-base": "failed"})
        self.assertEqual(status["missing"]["dependency_gaps"], {"parallel-fable-base": "failed"})

    def test_restriction_or_hold_still_blocks_group_dependency(self):
        self.queue.record_order(V6)
        self.queue.add([job("base", "methods"), job("wait", "analysis", after=["base"])])
        base, peer = self.queue.claim_group("base")
        self.finish(base)
        self.queue.fail(peer["ticket"], "blocked", "access")
        self.assertEqual(self.queue.claim(16), [])
        status = {j["id"]: j for j in self.queue.status()["jobs"]}
        self.assertEqual(status["wait"]["dependency_gaps"], {"parallel-opus-base": "blocked"})

    def test_cutover_surfaces_half_pairs_and_prior_restrictions_without_replaying(self):
        self.queue.record_order(V5)
        self.queue.add([job("one"), job("parallel-opus-one"), job("two","survey")])
        self.queue.claim(job_id="one")
        attempt, = self.queue.claim(job_id="two")
        self.queue.fail(attempt["ticket"], "failed", "outage")
        with self.queue._transaction(write=True) as db:
            db.execute("UPDATE attempts SET detail='provider content policy restriction' WHERE task='two'")
        result = self.queue.record_order(V6)
        self.assertEqual(result["held_at_cutover"], ["parallel-opus-one"])
        self.assertEqual(result["blocked_at_cutover"], ["two"])
        self.assertEqual(self.queue.status()["counts"], {"active": 1, "blocked": 1, "held": 1})
        self.assertEqual(self.queue.claim(16), [])
        self.assertEqual(self.queue.claim_group("one"), [])

    def test_terminal_causes_and_technical_errors_are_distinct(self):
        self.queue.record_order(V6)
        for i, (cause, detail, expected) in enumerate((
            ("failed", "permission denied writing cache/tmp", "queued"),
            ("failed", "not a safety refusal, provider 529", "queued"),
            ("failed", "자료 접근 제한", "blocked"),
            ("refused", "안전 정책", "blocked"),
            ("access", "permission denied writing cache/tmp", "blocked"),
        )):
            name = f"test-{i}"
            self.queue.add([job(name, "survey")])
            packet, = self.queue.claim(job_id=name)
            self.assertEqual(self.queue.fail(packet["ticket"], cause, detail)["state"], expected)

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
