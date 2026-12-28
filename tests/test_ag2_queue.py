"""An offline campaign with mock native-agent messages and synthetic sources."""

import hashlib
import json
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from importlib.util import find_spec
from io import StringIO
from pathlib import Path
from threading import Barrier
from unittest.mock import patch

from ag2_research.cli import main
from ag2_research.corpus import snapshot
from ag2_research.policy import (
    ASTRA,
    FABLE,
    HEAD_SET,
    OPUS,
    PROJECT,
    ROLES,
    SONNET,
    SONNET_55,
    profile,
    route,
    v5_profile,
    v6_profile,
)
from ag2_research.queue import Queue, initialize
from ag2_research.start import initial_tasks
from ag2_research.terminal import Terminal

# Expected routes in the absence of model orders, including unpatched legacy work.
LEGACY = {
    "survey": SONNET,
    "inventory": SONNET,
    "reading": OPUS,
    "analysis": OPUS,
    "methods": OPUS,
    "hypothesis": FABLE,
    "synthesis": FABLE,
    "challenge": FABLE,
    "verification": OPUS,
    "direction": SONNET,
}
FALLBACKS = {
    FABLE: (ASTRA, "xhigh"),
    OPUS: (FABLE, "high"),
    SONNET: (SONNET_55, "xhigh"),
}
BASE_ROUTES = {
    role: [(model, "xhigh"), FALLBACKS[model]] + ([(FABLE, "medium")] if model == SONNET else [])
    for role, model in LEGACY.items()
} | {
    "data_discovery": [(SONNET, "xhigh"), (SONNET_55, "xhigh"), (ASTRA, "medium")],
    "data_integration": [(OPUS, "xhigh"), (ASTRA, "high")],
    "empirical_analysis": [(OPUS, "xhigh"), (ASTRA, "high")],
    "benchmark": [(OPUS, "xhigh"), (ASTRA, "high")],
    "modeling": [(ASTRA, "xhigh")],
}


def spec(name="a", role="reading", **extra):
    return {
        "id": name,
        "role": role,
        "question": "Synthetic comparison",
        "heads": ["CAGE"],
        **extra,
    }


def batch(role, count, **extra):
    return [spec(f"{role}-{i:02}", role, **extra) for i in range(count)]


def mixed_surplus():
    return [job for role in BASE_ROUTES for job in batch(role, 6)]


def ids(claims):
    return [claim["id"] for claim in claims]


class QueueTests(unittest.TestCase):
    def setUp(self):
        self.read_terminal = self.enterContext(
            patch("ag2_research.terminal.read_terminal", return_value=Terminal("unknown"))
        )
        self.queue = self.new_queue()
        self.root = self.queue.root

    def new_queue(self):
        sandbox = tempfile.TemporaryDirectory()
        self.addCleanup(sandbox.cleanup)
        root = Path(sandbox.name) / "research" / PROJECT
        initialize(root, "1" * 40)
        return Queue(root)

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

    def check_receipt(self, claim, number, model, effort):
        """The spawn packet and the stored attempt must agree."""
        self.assertEqual(claim["spawn"]["model"], model)
        self.assertEqual(claim["spawn"]["reasoning_effort"], effort)
        self.assertFalse(claim["spawn"]["fork_context"])
        self.assertEqual(Path(claim["directory"]).name, str(number))
        rows = [a for a in self.queue.status()["active"] if a["ticket"] == claim["ticket"]]
        self.assertEqual(
            [(a["task"], a["number"], a["model"], a["effort"]) for a in rows],
            [(claim["id"], number, model, effort)],
        )

    def test_all_heads_and_idempotent_seed(self):
        jobs = initial_tasks()
        self.assertEqual({h for j in jobs for h in j["heads"]}, HEAD_SET)
        self.assertEqual(15, len(HEAD_SET))
        self.assertEqual(len(self.queue.add(jobs)["added"]), 12)
        self.assertEqual(self.queue.add(jobs)["added"], [])
        claims = self.queue.claim(16)
        self.assertEqual(len(claims), 12)
        self.assertEqual(set(ids(claims)), {j["id"] for j in jobs})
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
        initialize(self.root, "1" * 40)
        self.assertEqual(guide.read_text(), "local edits")
        target = self.root.parent / "unexpected"
        target.write_text("original")
        (self.root / "database/jobs.sqlite3-journal").symlink_to(target)
        with self.assertRaises(ValueError):
            Queue(self.root)
        self.assertEqual(target.read_text(), "original")

    def test_v5_profile_exact_serialization_for_migration(self):
        serialized = json.dumps(v5_profile(), ensure_ascii=False, indent=2) + "\n"
        self.assertEqual(
            hashlib.sha256(serialized.encode()).hexdigest(),
            "371620feb2c1020580cc84b8e7417b66dc38dfe5adc9831b6247f05362a71fe0",
        )

    def test_route_and_profile_for_every_role(self):
        self.assertEqual(set(ROLES), set(BASE_ROUTES))
        config = profile()
        self.assertEqual(config["schema"], 7)
        self.assertEqual(v6_profile(), dict(config, schema=6))
        self.assertEqual(config["parallel_limit"], 16)
        self.assertNotIn("pool", json.dumps(config))
        self.assertNotIn("minimum", json.dumps(config))
        self.assertNotIn("borrow_unused_slots", config)
        self.assertEqual(config.keys(), v5_profile().keys() - {"pools", "borrow_unused_slots"})
        for role, steps in BASE_ROUTES.items():
            with self.subTest(role=role):
                names = ("primary", "fallback", "second_fallback")
                expected = {}
                for i, (model, effort) in enumerate(steps, 1):
                    target = {"model": model, "reasoning_effort": effort}
                    self.assertEqual(route(role, i), target)
                    expected[names[i - 1]] = target
                self.assertEqual(config["roles"][role], expected)
                for invalid in (0, len(steps) + 1):
                    with self.assertRaises(ValueError):
                        route(role, invalid)

    def test_competing_claims_never_exceed_limit(self):
        surveys = batch("survey", 24)
        for name, jobs in (("mixed", mixed_surplus()), ("survey", surveys)):
            for workers, count in ((24, 1), (8, 3), (4, 16)):
                with self.subTest(jobs=name, workers=workers, count=count):
                    queue = self.new_queue()
                    queue.add(jobs)
                    barrier = Barrier(workers)

                    def compete(_, root=queue.root, barrier=barrier, count=count):
                        contender = Queue(root)
                        barrier.wait(timeout=30)
                        return contender.claim(count)

                    with ThreadPoolExecutor(max_workers=workers) as pool:
                        claims = [c for part in pool.map(compete, range(workers)) for c in part]
                    self.assertEqual(len(claims), 16)
                    self.assertEqual(len(set(ids(claims))), 16)
                    self.assertCountEqual(ids(claims), ids(jobs[:16]))
                    status = queue.status()
                    self.assertEqual(status["counts"], {"active": 16, "queued": len(jobs) - 16})
                    self.assertEqual(
                        {a["ticket"] for a in status["active"]}, {c["ticket"] for c in claims}
                    )
                    self.assertEqual(queue.claim(16), [])

    def test_first_sixteen_follow_arrival_order_for_any_batch_size(self):
        jobs = mixed_surplus()
        for ordered in (jobs, jobs[::-1]):
            for count in (16, 5, 1):
                with self.subTest(first=ordered[0]["id"], count=count):
                    queue = self.new_queue()
                    queue.add(ordered)
                    claims = []
                    while found := queue.claim(count):
                        claims.extend(found)
                    self.assertEqual(ids(claims), ids(ordered[:16]))

    def test_any_one_role_can_use_all_slots(self):
        for role in ("survey", "reading", "hypothesis", "verification", "modeling"):
            with self.subTest(only=role):
                queue = self.new_queue()
                queue.add(batch(role, 17))
                self.assertEqual(len(queue.claim(16)), 16)
                self.assertEqual(queue.claim(), [])

    def test_released_capacity_goes_to_earliest_ready_job(self):
        self.queue.add(batch("survey", 18))
        running = self.queue.claim(16)
        self.queue.add(batch("verification", 2))
        self.assertEqual(self.queue.claim(16), [])
        self.finish(running[0])
        self.assertEqual(ids(self.queue.claim(16)), ["survey-16"])
        self.queue.await_data_access(running[1]["ticket"], dataset_id="sample", request_id="ask")
        self.assertEqual(ids(self.queue.claim(16)), ["survey-17"])
        for claim in running[2:5]:
            self.finish(claim)
        self.assertEqual(ids(self.queue.claim(16)), ["verification-00", "verification-01"])
        self.assertEqual(self.queue.claim(16), [])
        self.assertEqual(self.queue.status()["counts"]["active"], 15)

    def test_fallback_reuses_released_slot_before_older_work(self):
        self.queue.add(mixed_surplus())
        # A named job starts ahead of the waiting work. Its retry keeps priority.
        (failed,) = self.queue.claim(1, job_id="direction-05")
        self.assertEqual(len(self.queue.claim(16)), 15)
        self.queue.fail(failed["ticket"], "timeout", "mock")
        (retry,) = self.queue.claim(16)
        self.assertEqual(retry["id"], failed["id"])
        self.check_receipt(retry, 2, *FALLBACKS[SONNET])
        self.assertEqual(self.queue.claim(16), [])

    def test_arrival_order_skips_unready_dependencies(self):
        self.queue.add(
            batch("reading", 1)
            + batch("verification", 2, after=["reading-00"])
            + batch("survey", 20)
        )
        claims = self.queue.claim(16)
        self.assertEqual(ids(claims), ["reading-00", *ids(batch("survey", 15))])
        parent = next(c for c in claims if c["id"] == "reading-00")
        self.finish(parent, disposition="negative")
        (child,) = self.queue.claim(16)
        self.assertEqual(child["id"], "verification-00")
        self.assertIn(parent["directory"] + "/report.md", child["spawn"]["message"])

    def test_job_override_respects_dependencies_and_limit(self):
        self.queue.add(
            batch("survey", 17)
            + batch("reading", 2)
            + batch("verification", 1, after=["survey-16"])
        )
        self.assertEqual(self.queue.claim(16, job_id="verification-00"), [])
        (parent,) = self.queue.claim(16, job_id="survey-16")
        self.assertEqual(parent["id"], "survey-16")
        for i in range(6):
            name = f"survey-{i:02}"
            self.assertEqual(ids(self.queue.claim(1, job_id=name)), [name])
        self.assertEqual(len(self.queue.claim(16)), 9)
        waiting = [
            j["id"]
            for j in self.queue.status()["jobs"]
            if j["state"] == "queued" and j["role"] == "survey"
        ]
        self.assertEqual(self.queue.claim(1, job_id=waiting[0]), [])
        self.finish(parent)
        self.assertEqual(ids(self.queue.claim(16, job_id="verification-00")), ["verification-00"])

    def test_claim_size_bounds(self):
        self.queue.add(batch("survey", 17))
        for count in (0, 17):
            with self.subTest(count=count), self.assertRaises(ValueError):
                self.queue.claim(count)
        self.assertEqual(self.queue.status()["counts"], {"queued": 17})
        self.assertEqual(len(self.queue.claim(16)), 16)
        with self.assertRaises(ValueError):
            self.queue.claim(17)

    def test_order_and_new_context(self):
        self.queue.add([spec(), spec("b", "verification", after=["a"])])
        (first,) = self.queue.claim(2)
        self.assertFalse(first["spawn"]["fork_context"])
        self.assertEqual(Queue(self.root).status()["active"][0]["ticket"], first["ticket"])
        self.finish(first, disposition="negative")
        (second,) = self.queue.claim()
        self.assertIn(first["directory"] + "/report.md", second["spawn"]["message"])
        self.assertEqual(self.queue.lookup("MOCK")[0]["id"], "a")

    def test_fallback_receipts_for_every_role(self):
        for role, steps in BASE_ROUTES.items():
            with self.subTest(role=role):
                self.queue.add([spec(role, role)])
                tickets = set()
                for i, (model, effort) in enumerate(steps, 1):
                    (claim,) = self.queue.claim()
                    self.assertEqual(claim["id"], role)
                    self.check_receipt(claim, i, model, effort)
                    self.assertNotIn(claim["ticket"], tickets)
                    tickets.add(claim["ticket"])
                    if i == len(steps):
                        self.read_terminal.return_value = Terminal("returned", "turn")
                        self.assertEqual(self.finish(claim)["state"], "done")
                    else:
                        self.queue.bind(claim["ticket"], f"try-{i}-{role}")
                        self.read_terminal.return_value = Terminal("refused", "turn")
                        failure = self.queue.fail(claim["ticket"], "refused", "mock")
                        self.assertEqual(failure["state"], "queued")
                    with self.assertRaises(ValueError):
                        self.queue.fail(claim["ticket"], "failed", "stale receipt")
                self.assertEqual(self.queue.claim(), [])
        status = self.queue.status()
        self.assertEqual(status["counts"], {"done": len(BASE_ROUTES)})
        self.assertEqual(
            [(a["task"], a["number"], a["agent"], a["model"]) for a in status["failures"]],
            [(role, i, f"try-{i}-{role}", step[0])
             for role, steps in BASE_ROUTES.items() for i, step in enumerate(steps[:-1], 1)],
        )

    def test_no_start_after_terminal_fallback(self):
        causes = ("refused", "failed", "invalid", "interrupted", "timeout")
        # One role per first model. Reading and survey exhaust a fallback Fable.
        roles = ("reading", "survey", "hypothesis")
        self.queue.add([spec(f"{role}-{cause}", role) for role in roles for cause in causes])
        for number in (1, 2, 3):
            claims = self.queue.claim(16)
            self.assertEqual(len(claims), 5 if number == 3 else 15)
            for claim in claims:
                role, cause = claim["id"].split("-")
                primary = LEGACY[role]
                expected = (primary, "xhigh") if number == 1 else FALLBACKS[primary]
                if number == 3:
                    self.assertEqual(primary, SONNET)
                    expected = (FABLE, "medium")
                self.check_receipt(claim, number, *expected)
                state = self.queue.fail(claim["ticket"], cause, "mock")["state"]
                self.assertEqual(
                    state, "queued" if number < (3 if primary == SONNET else 2) else "failed"
                )
        self.assertEqual(self.queue.claim(16), [])
        status = self.queue.status()
        self.assertEqual(status["counts"], {"failed": 15})
        for job in status["jobs"]:
            with self.subTest(job=job["id"]):
                primary = LEGACY[job["role"]]
                self.assertEqual(self.queue.claim(1, job_id=job["id"]), [])
                self.assertEqual(
                    [a["model"] for a in status["failures"] if a["task"] == job["id"]],
                    [primary, FALLBACKS[primary][0]] + ([FABLE] if primary == SONNET else []),
                )

    def test_sonnet_third_attempt_only_after_second_fails(self):
        for role in ["survey", "inventory", "direction"]:
            self.queue.add([spec(role, role)])
            (first,) = self.queue.claim()
            self.queue.fail(first["ticket"], "timeout", "test")
            (second,) = self.queue.claim()
            self.check_receipt(second, 2, "anthropic/claude-sonnet-5-5", "xhigh")
            self.queue.fail(second["ticket"], "failed", "test")
            (third,) = self.queue.claim()
            self.check_receipt(third, 3, FABLE, "medium")
            self.assertEqual(self.finish(third)["state"], "done")
            self.assertEqual(self.queue.claim(), [])
        self.assertEqual(self.queue.status()["counts"], {"done": 3})

    def test_second_sonnet_waiting_for_access_does_not_advance_to_fable(self):
        self.queue.add([spec("access", "survey")])
        (first,) = self.queue.claim()
        self.queue.fail(first["ticket"], "invalid", "bad result")
        (second,) = self.queue.claim()
        self.assertEqual(
            self.queue.await_data_access(second["ticket"], dataset_id="dataset1", request_id="request1")["state"],
            "blocked",
        )
        self.assertEqual(self.queue.claim(), [])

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
        self.queue.await_data_access(claim["ticket"], dataset_id="dataset1", request_id="request1")
        self.read_terminal.assert_not_called()
        self.assertEqual(self.queue.claim(), [])
        status = self.queue.status()
        self.assertEqual(status["counts"], {"blocked": 1})
        self.assertEqual(status["pending_data_access"], [
            {"task": "a", "dataset_id": "dataset1", "request_id": "request1"}
        ])

    def test_bound_access_wait_requires_a_returned_or_aborted_turn(self):
        self.queue.add([spec()])
        (claim,) = self.queue.claim()
        ticket = claim["ticket"]
        self.queue.bind(ticket, "reader")
        before = self.queue.status()
        for event in (
            Terminal("unknown"), Terminal("running", "turn"), Terminal("refused", "turn"),
            Terminal("service", "turn", 503), Terminal("unknown", "turn", 401),
        ):
            with self.subTest(event=event):
                self.read_terminal.return_value = event
                with self.assertRaises(ValueError):
                    self.queue.await_data_access(ticket, dataset_id="sample", request_id="ask")
                self.assertEqual(self.queue.status(), before)
        self.read_terminal.return_value = Terminal("aborted", "turn")
        self.assertEqual(
            self.queue.await_data_access(ticket, dataset_id="sample", request_id="ask"),
            {"id": "a", "state": "blocked"},
        )
        self.read_terminal.assert_called_with(self.root, "reader")
        self.assertEqual(self.queue.claim(), [])

    def test_hold_cli_preserves_retries_and_excludes_both_claim_paths(self):
        def cli(*args):
            with patch("sys.stdout", new_callable=StringIO) as output:
                self.assertEqual(main(["--root", str(self.root), *args]), 0)
            return json.loads(output.getvalue())

        jobs = [spec("retry"), spec("new"), spec("child", after=["new"]), spec("ready")]
        self.queue.add(jobs)
        (first,) = self.queue.claim()
        self.queue.fail(first["ticket"], "timeout", "previous attempt")
        before = self.queue.status()
        config = self.root / "config/profile.json"
        original = config.read_bytes()
        with patch("ag2_research.queue._now", return_value=123456):
            result = cli("hold", "retry", "new", "retry", "--reason", "검토 대기")
        self.assertEqual(result, {"held": ["retry", "new"], "already_held": []})
        status = cli("status")
        self.assertEqual(status["counts"], {"held": 2, "queued": 2})
        self.assertEqual(status["failures"], before["failures"])
        for old, current in zip(before["jobs"][:2], status["jobs"][:2]):
            expected = dict(old, state="held", hold_reason="검토 대기", held_at=123456)
            self.assertEqual(current, expected)
        self.assertEqual(status["jobs"][2:], before["jobs"][2:])
        self.assertEqual(self.queue.add(jobs)["added"], [])
        self.assertEqual(
            cli("hold", "retry", "new", "--reason", "another reason"),
            {"held": [], "already_held": ["retry", "new"]},
        )
        self.assertEqual(cli("status"), status)
        self.assertEqual(config.read_bytes(), original)
        self.assertEqual(cli("claim", "--id", "retry"), [])
        self.assertEqual(ids(cli("claim", "--count", "16")), ["ready"])
        self.assertEqual(cli("claim", "--id", "new"), [])
        self.assertFalse((self.root / "experiments/retry/2").exists())
        self.assertFalse((self.root / "experiments/new").exists())

    def test_hold_rejects_whole_batch_without_changing_existing_work(self):
        names = ("live", "blocked", "done", "negative", "failed")
        self.queue.add([spec(name) for name in (*names, "waiting")])
        live, blocked, done, negative, failed = self.queue.claim(5)
        self.queue.bind(live["ticket"], "running-agent")
        self.queue.await_data_access(blocked["ticket"], dataset_id="dataset1", request_id="request1")
        self.finish(done)
        self.finish(negative, disposition="negative")
        self.queue.fail(failed["ticket"], "failed", "first failure")
        (retry,) = self.queue.claim(job_id="failed")
        self.queue.fail(retry["ticket"], "failed", "last failure")
        before, records = self.queue.status(), self.queue.records()
        for job in ("missing", *names):
            with self.subTest(job=job):
                with self.assertRaisesRegex(ValueError, job):
                    self.queue.hold(["waiting", job], "pause")
                self.assertEqual(self.queue.status(), before)
                self.assertEqual(self.queue.records(), records)
        self.assertEqual(self.queue.hold(["waiting"], "pause")["held"], ["waiting"])
        self.assertEqual(self.queue.claim(16), [])
        self.assertEqual(self.queue.status()["active"], before["active"])
        self.assertEqual(self.queue.status()["failures"], before["failures"])

    def test_hold_requires_ids_and_reason_and_keeps_original_hold(self):
        self.queue.add([spec(), spec("b")])
        invalid = [([], "pause"), ("a", "pause"), (["a", "../bad"], "pause"), (["a"], "  ")]
        for jobs, reason in invalid:
            with self.subTest(jobs=jobs, reason=reason), self.assertRaises(ValueError):
                self.queue.hold(jobs, reason)
        self.assertEqual(self.queue.status()["counts"], {"queued": 2})
        self.queue.hold(["a"], "first")
        self.assertEqual(
            self.queue.hold(["a", "b"], "second"), {"held": ["b"], "already_held": ["a"]}
        )
        reasons = [j["hold_reason"] for j in self.queue.status()["jobs"]]
        self.assertEqual(reasons, ["first", "second"])

    def test_hold_receipt_protects_against_partial_state_restore(self):
        self.queue.add([spec()])
        self.queue.hold(["a"], "original")
        with self.queue._transaction(write=True) as db:
            db.execute("UPDATE tasks SET state='queued' WHERE id='a'")
        self.assertEqual(self.queue.claim(), [])
        self.assertEqual(self.queue.claim(job_id="a"), [])
        self.queue.hold(["a"], "repair")
        self.assertEqual(self.queue.status()["jobs"][0]["hold_reason"], "original")

    def test_competing_hold_and_claim_are_atomic(self):
        self.queue.add([spec(), spec("b")])
        barrier = Barrier(2)

        def hold():
            other = Queue(self.root)
            barrier.wait(timeout=10)
            return other.hold(["a", "b"], "pause")

        with ThreadPoolExecutor(max_workers=1) as pool:
            pending = pool.submit(hold)
            barrier.wait(timeout=10)
            claims = self.queue.claim(job_id="b")
            if claims:
                self.assertEqual(ids(claims), ["b"])
                with self.assertRaisesRegex(ValueError, "active"):
                    pending.result()
                self.assertEqual(self.queue.status()["counts"], {"queued": 1, "active": 1})
            else:
                self.assertEqual(pending.result()["held"], ["a", "b"])
                self.assertEqual(self.queue.status()["counts"], {"held": 2})

    def test_optional_context_validated_and_preserved_on_retry(self):
        context = dict(
            data_sources=["synthetic table", "simulated annotation"],
            data_type="synthetic",
            research_question="Is the difference reproducible?",
            ag2_connection="Compare CAGE with a fixture baseline.",
            expected_contribution="Measure uncertainty.",
            decision_impact="Choose the next fixture.",
        )
        job = spec("calc", "analysis", **context)
        self.queue.add([job, spec("measure", "empirical_analysis")])
        self.assertEqual(self.queue.add([job])["added"], [])
        with self.assertRaisesRegex(ValueError, "reused"):
            self.queue.add([dict(job, data_type="mixed")])
        stored = json.loads(self.queue.records()[0]["spec"])
        self.assertEqual({k: stored[k] for k in context}, context)
        calc, measure = self.queue.claim(2)
        self.queue.fail(calc["ticket"], "timeout", "fixture")
        (retry,) = self.queue.claim()
        for item in (calc, retry):
            prompt = item["spawn"]["message"]
            self.assertIn("D9 computation", prompt)
            self.assertIn(json.dumps(context, sort_keys=True), prompt)
        self.assertIn("D11 empirical analysis", measure["spawn"]["message"])
        self.assertIn("actual observed data", measure["spawn"]["message"])
        self.assertNotIn("data_sources", measure["spawn"]["message"])

    def test_metadata_types_and_invalid_values(self):
        types = ("observational", "prediction", "synthetic", "literature", "mixed", "unknown")
        self.queue.add([spec(kind, data_type=kind) for kind in types])
        for kind in types:
            (item,) = self.queue.claim(job_id=kind)
            self.assertIn(f'"data_type": "{kind}"', item["spawn"]["message"])
        invalid = {
            "data_sources": ("file", 1, None, [None], [" "], ["a", " a "]),
            "data_type": ("model", "", None, 1, ["prediction"]),
        }
        for field in ("research_question", "ag2_connection", "expected_contribution", "decision_impact"):
            invalid[field] = (" ", None, 1, ["text"])
        for field, values in invalid.items():
            for value in values:
                with self.subTest(field=field, value=value), self.assertRaisesRegex(ValueError, field):
                    self.queue.add([spec("bad", **{field: value})])
        self.assertEqual(self.queue.status()["counts"], {"active": len(types)})

    def test_access_words_preserve_each_failure_category_and_fallback(self):
        cases = [
            ("failed", "Access denied"),
            ("refused", "provider safety restriction"),
            ("invalid", "Permission denied"),
            ("interrupted", "자료 접근 제한 없음"),
            ("timeout", "provider 401 Unauthorized"),
        ]
        self.queue.add(batch("data_discovery", len(cases)))
        first = self.queue.claim(16)
        for item, (cause, detail) in zip(first, cases, strict=True):
            self.assertEqual(self.queue.fail(item["ticket"], cause, detail)["state"], "queued")
        status = self.queue.status()
        self.assertEqual(status["pending_data_access"], [])
        self.assertEqual(status["access_waits"], [])
        self.assertEqual(
            [(a["ticket"], a["outcome"], a["detail"]) for a in status["failures"]],
            [(item["ticket"], *case) for item, case in zip(first, cases, strict=True)],
        )
        retries = Queue(self.root).claim(16)
        self.assertEqual(ids(retries), ids(first))
        for retry in retries:
            self.check_receipt(retry, 2, SONNET_55, "xhigh")

    def test_migrated_seed_ids_preserved(self):
        for revision in ("v5_revision", "v6_revision"):
            with self.subTest(revision=revision):
                queue = self.new_queue()
                queue.add([spec("cross-context", "hypothesis")])
                self.assertEqual(queue.historic_seed_ids(), set())
                with queue._transaction(write=True) as db:
                    db.execute("INSERT INTO meta VALUES(?, 'previous')", (revision,))
                self.assertEqual(queue.historic_seed_ids(), {"cross-context"})
