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

    def test_restriction_or_hold_still_blocks_group_dependency(self):
        self.queue.record_order(V6)
        self.queue.add([job("base", "methods"), job("wait", "analysis", after=["base"])])
        base, peer = self.queue.claim_group("base")
        self.finish(base)
        self.queue.add([job("from-peer", "synthesis", after=[peer["id"]]),
                        job("pinned", "reading", inputs=["experiments/base/1/report.md"])])
        self.queue.fail(peer["ticket"], "blocked", "access")
        (Path(base["directory"]) / "report.md").write_text("must not be read")
        self.assertEqual(self.queue.claim(16), [])
        self.assertEqual(self.queue.claim_group("from-peer"), [])
        with self.queue._transaction(write=True) as db:
            db.execute("UPDATE tasks SET state='failed' WHERE id=?", (peer["id"],))
        self.assertEqual(Queue(self.root).claim(16), [])
        self.assertEqual(self.queue.claim_group("from-peer"), [])
        self.assertEqual(self.jobs()["wait"]["dependency_gaps"], {peer["id"]: "blocked"})

    def test_late_block_follows_reports_staged_files_groups_and_pending_retries(self):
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
        self.queue.fail(base["ticket"], "access", "server denied access")
        resumed = Queue(self.root)
        before = resumed.records()
        status = resumed.status()
        jobs = {j["id"]: j for j in status["jobs"]}
        for key in ("child", "middle", "via-file", "via-after", "last", "final", active["id"]):
            self.assertEqual(jobs[key]["dependency_gaps"]["start"], "blocked")
        self.assertEqual(jobs["retry"]["retry_blocked"], {"start": "blocked"})
        self.assertTrue(jobs[active["id"]]["interrupt_required"])
        ticket, = status["active"]
        self.assertEqual(ticket["ticket"], active["ticket"])
        self.assertTrue(ticket["interrupt_required"])
        self.assertEqual(ticket["dependency_blocks"], {"start": "blocked"})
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

    def test_only_pending_retry_interprets_prior_failure_text(self):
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
        self.assertEqual(jobs["pending"]["retry_blocked"], {"pending": "blocked"})
        self.assertNotIn("dependency_gaps", jobs["allowed"])
        allowed, = Queue(self.root).claim(16)
        self.assertEqual(allowed["id"], "allowed")
        self.check_inputs(allowed, fallback)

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
            ("access", "서버 접근 불가 503", "blocked"),
            ("safety", "모델 이용 불가 529", "blocked"),
            ("blocked", "이용 제한 429", "blocked"),
            ("failed", "서버 접근 불가 503, 자료 접근 제한", "blocked"),
            ("failed", "권한 없음, 모델 이용 불가 529", "blocked"),
            ("refused", "이용 제한 429, 안전 정책 위반", "blocked"),
            ("refused", "자료 이용 제한 429", "blocked"),
            ("failed", "데이터 접근 불가 503", "blocked"),
            ("failed", "생물안전상 거절, 서버 접근 불가 503", "blocked"),
            ("failed", "biosafety restriction, 모델 이용 불가 529", "blocked"),
            ("failed", "이용 제한 429, access denied", "blocked"),
            ("refused", "서버 접근 불가 503, bio policy", "blocked"),
            ("failed", "접근 권한 부족으로 서버 접근 불가 503", "blocked"),
            ("failed", "안전상 이유로 모델 이용 불가 529", "blocked"),
            ("refused", "HTTP 429 이용 제한, 동의 필요", "blocked"),
            ("failed", "모델 이용 불가 403", "blocked"),
            ("failed", "not a biosafety refusal, HTTP 529, access denied", "blocked"),
            ("failed", "biological risk policy restriction, HTTP 503", "blocked"),
            ("refused", "refused due to biological risk, HTTP 529", "blocked"),
            ("failed", "timeout while scoring biological risk variants, safety refusal", "blocked"),
        )):
            name = f"test-{i}"
            self.queue.add([job(name, "survey")])
            packet, = self.queue.claim(job_id=name)
            self.assertEqual(self.queue.fail(packet["ticket"], cause, detail)["state"], expected)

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
