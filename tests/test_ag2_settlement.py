"""Offline native completion, same-worker repair and service retry sequences."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, redirect_stdout
from io import StringIO
import json
import os
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

from ag2_research.cli import main
from ag2_research.policy import ASTRA, OPUS, PROJECT, SONNET, SONNET_55
from ag2_research.queue import Queue, initialize


ORDER = Path(__file__).resolve().parents[1] / "scripts/ag2_workspace/model-orders/user-20261228-0109.json"
REFUSED = {"message": 'The upstream model refused this request (upstream ended the turn with stop_reason '
                      '"refusal", category="bio").', "codex_error_info": "invalid_prompt"}


def service(code, message="Service unavailable", **fields):
    return dict(message=message, codex_error_info={"http_connection_failed": dict(http_status_code=code, **fields)})


class SettlementTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        folder = Path(temp.name).resolve()
        self.home = folder / ".codex"
        self.root = folder / "research" / PROJECT
        (self.home / "sessions").mkdir(parents=True)
        self.enterContext(patch.dict(os.environ, CODEX_HOME=str(self.home)))
        self.state = self.home / "state_5.sqlite"
        with closing(sqlite3.connect(self.state)) as state:
            state.execute("CREATE TABLE threads(id TEXT PRIMARY KEY, cwd TEXT, rollout_path TEXT)")
        initialize(self.root, "f" * 40)
        self.q = Queue(self.root)
        self.q.record_order(json.loads(ORDER.read_text()))
        self.seq = 0

    def cli(self, *args):
        out = StringIO()
        with redirect_stdout(out):
            self.assertEqual(main(["--root", str(self.root), *args]), 0)
        return json.loads(out.getvalue())

    def new(self, key="first", role="data_discovery", **extra):
        self.q.add([dict(id=key, role=role, heads=["CAGE"], question="Check the supplied table.", **extra)])
        if role == "methods":
            return self.q.claim_group(key)
        return self.q.claim(job_id=key)[0]

    def bind(self, item):
        self.seq += 1
        agent = "worker-" + str(self.seq)
        self.q.bind(item["ticket"], agent)
        path = self.home / "sessions" / (agent + ".jsonl")
        with closing(sqlite3.connect(self.state)) as state, state:
            state.execute("INSERT INTO threads VALUES(?,?,?)", (agent, str(self.root), str(path)))
        path.write_text(json.dumps(dict(type="session_meta", payload=dict(id=agent, cwd=str(self.root)))) + "\n")
        return path

    def turn(self, path, error=None, turn_id="turn-1", running=False):
        with path.open("a") as out:
            for event in (["task_started"] if running else ["task_started", "task_complete"]):
                data = dict(type=event, turn_id=turn_id)
                if event == "task_complete" and error:
                    data["error"] = error
                out.write(json.dumps(dict(type="event_msg", payload=data)) + "\n")

    def end(self, item, error=None):
        path = self.bind(item)
        self.turn(path, error)
        return path

    def files(self, item):
        folder = Path(item["directory"])
        (folder / "report.md").write_text("Observed result")
        (folder / "result.json").write_text(json.dumps(dict(
            summary="verified", disposition="report", sources=["fixture table 1"])))

    def test_missing_1080_keeps_active_and_requests_one_correction_then_validates(self):
        worker = self.new()
        self.assertEqual(worker["spawn"]["model"], SONNET)
        path = self.end(worker)
        key = worker["ticket"]
        result = self.cli("fail", key, "invalid", "Both files absent. No permission or safety issue reported.")
        self.assertEqual((result["state"], result["action"]), ("active", "send_input"))
        packet = result["send_input"]
        self.assertEqual(packet["target"], path.stem)
        for part in (worker["directory"], "report.md", "result.json", "No new search"):
            self.assertIn(part, packet["message"])
        self.assertFalse(packet["interrupt"])
        self.assertEqual(self.q.claim(16), [])
        self.assertEqual(self.cli("status")["counts"], {"active": 1})
        self.assertTrue(self.cli("status")["jobs"][0]["repair_requested"])
        self.assertEqual(self.cli("settle", key)["action"], "wait_for_repair")
        self.files(worker)
        self.assertEqual(self.cli("complete", key)["action"], "wait_for_repair")
        self.turn(path, turn_id="turn-2")
        result = self.cli("settle", key)
        self.assertEqual(result["state"], "done")
        self.assertEqual(self.q.status()["jobs"][0]["attempts"], 1)
        self.assertEqual(self.q.status()["failures"], [])

    def test_invalid_after_one_correction_uses_next_model_only(self):
        item = self.new()
        path = self.end(item)
        self.files(item)
        (Path(item["directory"]) / "result.json").write_text("bad JSON")
        with ThreadPoolExecutor(max_workers=2) as executor:
            results = list(executor.map(lambda _: Queue(self.root).settle(item["ticket"]), range(2)))
        self.assertCountEqual([r["action"] for r in results], ["send_input", "wait_for_repair"])
        self.turn(path, turn_id="turn-2")
        result = self.cli("settle", item["ticket"])
        self.assertEqual((result["action"], result["outcome"]), ("fallback", "invalid"))
        fallback, = self.q.claim()
        self.assertEqual(fallback["spawn"]["model"], SONNET_55)
        self.end(fallback, REFUSED)
        self.assertEqual(self.q.settle(fallback["ticket"])["action"], "fallback")
        last, = self.q.claim()
        self.assertEqual((last["spawn"]["model"], last["spawn"]["reasoning_effort"]), (ASTRA, "medium"))
        self.end(last)
        self.assertEqual(self.q.settle(last["ticket"])["action"], "send_input")
        self.assertEqual(self.cli("repair-undeliverable", last["ticket"])["action"], "stop")
        self.assertEqual(self.q.claim(), [])

    def test_refusal_beats_existing_files_and_never_reprompts(self):
        task = self.new(role="reading")
        self.end(task, REFUSED)
        self.files(task)
        result = self.cli("complete", task["ticket"])
        self.assertEqual((result["action"], result["outcome"]), ("fallback", "refused"))
        fallback, = self.q.claim()
        self.assertEqual((fallback["spawn"]["model"], fallback["spawn"]["reasoning_effort"]), (ASTRA, "high"))
        self.end(fallback, REFUSED)
        self.assertEqual(self.q.settle(fallback["ticket"])["action"], "stop")
        self.assertEqual(self.q.claim(), [])

    def test_429_backoff_then_same_route_then_approved_fallback(self):
        task = self.new(role="reading")
        self.end(task, service(429, retry_after=12))
        with patch("ag2_research.queue._now", return_value=100):
            r = self.cli("settle", task["ticket"])
            self.assertEqual((r["action"], r["retry_at"]), ("retry_same", 112))
            self.assertEqual(self.q.claim(), [])
        self.q.record_order(dict(id="order2", effective_kst="2027-01-01T00:00:00+09:00",
                                 routes={"reading": [[ASTRA, "max"]]}))
        with patch("ag2_research.queue._now", return_value=112):
            retry, = Queue(self.root).claim(16)
        self.assertNotEqual(task["directory"], retry["directory"])
        self.assertEqual((retry["spawn"]["model"], retry["spawn"]["reasoning_effort"]), (OPUS, "xhigh"))
        self.assertFalse(retry["spawn"]["fork_context"])
        self.assertNotIn("Access confirmed", retry["spawn"]["message"])
        self.end(retry, service(503))
        self.assertEqual(self.cli("settle", retry["ticket"])["action"], "fallback")
        fallback, = self.q.claim()
        self.assertEqual((fallback["spawn"]["model"], fallback["spawn"]["reasoning_effort"]), (ASTRA, "high"))
        self.end(fallback, service(500))
        self.assertEqual(self.q.settle(fallback["ticket"])["action"], "retry_same")
        final, = self.q.claim()
        self.assertEqual(final["spawn"]["model"], ASTRA)
        self.end(final, service(503))
        self.assertEqual(self.q.settle(final["ticket"])["action"], "stop")
        self.assertEqual(self.q.claim(16), [])

    def test_compact_service_403_and_unclassified_403_are_separate(self):
        first = self.new()
        self.end(first, service(403, "Error running remote compact task: unexpected status 403 Forbidden"))
        response = self.cli("fail", first["ticket"], "failed", "403 Forbidden")
        self.assertEqual(response["action"], "retry_same")
        retry, = self.q.claim()
        self.assertEqual(retry["spawn"]["model"], SONNET)
        self.end(retry, service(403, "403 Forbidden"))
        self.assertEqual(self.q.settle(retry["ticket"])["action"], "review")
        self.assertEqual(self.q.claim(), [])
        self.assertEqual(self.q.status()["pending_review"], ["first"])
        self.assertFalse(self.q.status()["active"])
        self.assertEqual(self.cli("record-review", "first", "gap", "--note", "missing service evidence")["state"],
                         "reviewed")
        self.assertEqual(self.q.status()["pending_review"], [])
        self.assertFalse(self.q.claim())

    def test_default_backoff_on_both_429s_and_unrelated_work(self):
        first = self.new()
        self.end(first, service(429))
        with patch("ag2_research.queue._now", return_value=100):
            self.assertEqual(self.q.settle(first["ticket"])["retry_at"], 160)
            self.assertFalse(self.q.claim())
            self.assertEqual(self.new("unrelated")["id"], "unrelated")
        with patch("ag2_research.queue._now", return_value=160):
            again, = self.q.claim()
            self.end(again, service(429))
            fallback = self.q.settle(again["ticket"])
            self.assertEqual((fallback["action"], fallback["retry_at"]), ("fallback", 280))
            self.assertFalse(Queue(self.root).claim(16))
        with patch("ag2_research.queue._now", return_value=280):
            next_model, = Queue(self.root).claim()
        self.assertEqual(next_model["spawn"]["model"], SONNET_55)

    def test_failed_delivery_uses_fallback_without_releasing_a_live_followup(self):
        first = self.new()
        self.end(first)
        self.assertEqual(self.q.settle(first["ticket"])["action"], "send_input")
        result = self.cli("repair-undeliverable", first["ticket"])
        self.assertEqual((result["action"], result["outcome"]), ("fallback", "invalid"))
        fallback, = self.q.claim()
        path = self.end(fallback)
        self.assertEqual(self.q.settle(fallback["ticket"])["action"], "send_input")
        self.turn(path, turn_id="turn-2", running=True)
        with self.assertRaisesRegex(ValueError, "worker state changed"):
            self.q.repair_undeliverable(fallback["ticket"])
        self.assertEqual(self.q.settle(fallback["ticket"])["action"], "wait")
        self.assertFalse(self.q.claim(16))

    def test_second_turn_refusal_beats_partial_delivery(self):
        task = self.new(role="reading")
        path = self.end(task)
        self.assertEqual(self.q.settle(task["ticket"])["action"], "send_input")
        self.files(task)
        self.turn(path, error=REFUSED, turn_id="turn-2")
        response = self.q.settle(task["ticket"])
        self.assertEqual((response["action"], response["outcome"]), ("fallback", "refused"))
        self.assertEqual(self.q.claim()[0]["spawn"]["model"], ASTRA)

    def test_late_task_restriction_prevents_correction(self):
        base, peer = self.new(role="methods")
        self.end(base)
        # A historical terminal receipt still protects dependent work.
        with self.q._transaction(write=True) as db:
            db.execute("UPDATE attempts SET ended=1, outcome='access' WHERE ticket=?", (peer["ticket"],))
            db.execute("UPDATE tasks SET state='failed' WHERE id=?", (peer["id"],))
        result = self.q.settle(base["ticket"])
        self.assertEqual(result["action"], "review")
        self.assertTrue(result["interrupt_required"])
        self.assertNotIn("send_input", result)

    def test_no_new_dispatch_for_unfinished_or_unverifiable_turn(self):
        worker = self.new()
        self.assertEqual(self.q.settle(worker["ticket"])["action"], "review")
        path = self.bind(worker)
        self.turn(path, running=True)
        self.assertEqual(self.q.settle(worker["ticket"])["action"], "wait")
        self.assertEqual(self.q.status()["counts"], {"active": 1})
        self.assertFalse(self.q.claim())

    def test_parallel_retry_reuses_only_failed_member_and_no_alternate(self):
        first, peer = self.new(role="methods")
        self.end(peer, service(503))
        self.assertEqual(self.cli("settle", peer["ticket"])["action"], "retry_same")
        self.assertEqual(self.q.claim_group("first"), [])
        repeat, = self.q.claim(16)
        self.assertEqual((repeat["id"], repeat["spawn"]["model"]), (peer["id"], OPUS))
        self.end(repeat, service(502))
        self.assertEqual(self.q.settle(repeat["ticket"])["action"], "stop")
        self.files(first)
        self.end(first)
        self.assertEqual(self.q.settle(first["ticket"])["state"], "done")
        self.assertFalse(self.q.claim())

    def test_data_pause_does_not_reset_service_retries(self):
        first = self.new(role="reading")
        self.end(first, service(503))
        self.q.settle(first["ticket"])
        repeat, = self.q.claim()
        self.q.await_data_access(repeat["ticket"], dataset_id="data", request_id="ask")
        self.q.resolve_data_access("ask", "data", "granted")
        resumed, = self.q.claim()
        self.assertEqual(resumed["spawn"]["model"], OPUS)
        self.end(resumed, service(503))
        self.assertEqual(self.q.settle(resumed["ticket"])["action"], "fallback")
        fallback, = self.q.claim()
        self.assertEqual(fallback["spawn"]["model"], ASTRA)

    def test_unconfirmed_send_is_reviewable_and_receipt_prevents_duplicate(self):
        item = self.new()
        path = self.end(item)
        key = item["ticket"]
        with patch("ag2_research.queue._now", return_value=100):
            self.assertEqual(self.q.settle(key)["action"], "send_input")
        with patch("ag2_research.queue._now", return_value=220):
            self.assertTrue(self.q.status()["jobs"][0]["check_delivery"])
            self.assertEqual(Queue(self.root).settle(key)["action"], "review")
            self.assertFalse(self.q.claim())
            for _ in range(2):
                self.assertTrue(self.cli("repair-sent", key, "submission-1")["sent"])
            self.assertTrue(self.q.settle(key)["sent"])
            self.assertTrue(self.q.status()["jobs"][0]["repair_sent"])
            with self.assertRaisesRegex(ValueError, "already submitted"):
                self.q.repair_sent(key, "submission-2")
            with self.assertRaisesRegex(ValueError, "already submitted"):
                self.q.repair_undeliverable(key)
        self.turn(path, turn_id="turn-2")
        self.files(item)
        self.assertEqual(self.q.settle(key)["state"], "done")

    def test_redispatch_does_not_race_running_worker_or_lose_progress(self):
        original = self.new()
        path = self.bind(original)
        self.turn(path, running=True)
        for _ in range(2):
            with self.assertRaisesRegex(ValueError, "worker stopped"):
                self.q.await_data_access(original["ticket"], dataset_id="demo", request_id="q1")
        self.assertFalse(self.q.claim())
        self.assertFalse(self.q.status()["pending_data_access"])
        self.turn(path)
        self.q.await_data_access(original["ticket"], dataset_id="demo", request_id="q1")
        self.q.resolve_data_access("q1", "demo", "granted")
        resumed, = self.q.claim()
        self.assertIn(original["directory"], resumed["spawn"]["message"])
        self.end(resumed, service(503))
        self.assertEqual(self.q.settle(resumed["ticket"])["action"], "retry_same")
        repeat, = self.q.claim()
        self.assertIn(original["directory"], repeat["spawn"]["message"])
        self.assertEqual(original["spawn"]["model"], repeat["spawn"]["model"])
        self.assertEqual(len(self.q.status()["failures"]), 1)
        self.assertEqual(len(self.q.status()["access_waits"]), 1)

    def test_structured_outcomes_preserve_independent_work(self):
        a, b = self.new(role="methods")
        self.end(a, service(401, "401 Unauthorized"))
        result = self.q.fail(a["ticket"], "failed", "401 Unauthorized, access denied")
        self.assertEqual((result["state"], result["action"]), ("review", "review"))
        self.assertNotIn("interrupt_required", self.q.status()["active"][0])
        self.end(b)
        self.assertEqual(self.q.fail(b["ticket"], "invalid", "자료 접근 제한 없음")["action"], "send_input")
        for kind in ("safety", "access", "blocked"):
            with self.assertRaisesRegex(ValueError, "category"):
                self.q.fail(b["ticket"], kind, "no evidence")

    def test_bad_candidate_and_nonfinite_json_get_one_repair(self):
        for name, bad in [("payload", {"candidate": [], "disposition": "candidate"}),
                          ("nested", {"candidate": {"track": "method"}, "disposition": "candidate"}),
                          ("notfinite", {"other": float("nan")})]:
            item = self.new(name, track="method")
            self.end(item)
            self.files(item)
            raw = Path(item["directory"]) / "result.json"
            raw.write_text(json.dumps({**json.loads(raw.read_text()), **bad}))
            self.assertEqual(self.q.settle(item["ticket"])["action"], "send_input")

    def test_approved_holds_move_to_review_without_reset_or_claim(self):
        self.q.add([dict(id=k, role="reading", heads=["CAGE"], question="fixture")
                    for k in ("a", "b", "other")])
        a, = self.q.claim(job_id="a")
        self.end(a, REFUSED)
        self.q.settle(a["ticket"])
        self.q.hold(["a", "b", "other"], "hold reason")
        before = self.q.status()
        with self.assertRaises(ValueError):
            self.q.review_holds(["b", "missing"], "approved")
        self.assertEqual(self.q.status(), before)
        args = ("review-holds", "a", "b", "--reason", "approved")
        self.assertEqual(self.cli(*args)["changed"], ["a", "b"])
        self.assertEqual(self.cli(*args)["changed"], [])
        after = self.q.status()
        self.assertEqual(after["counts"], {"review": 2, "held": 1})
        self.assertEqual(after["failures"], before["failures"])
        self.assertEqual(after["jobs"][0]["former_hold"]["reason"], "hold reason")
        self.assertFalse(self.q.claim(16))
        self.assertEqual(self.cli("record-review", "a", "covered", "--note", "decision 1")["state"], "reviewed")
        self.assertFalse(self.q.claim(16))
        with self.assertRaises(ValueError):
            self.q.record_review("other", "deferred", "not transferred")
        self.assertEqual(self.q.status()["pending_review"], ["b"])

    def test_legacy_retry_uses_only_the_original_named_report(self):
        parent = self.new()
        self.end(parent)
        self.files(parent)
        self.q.settle(parent["ticket"])
        child = self.new("dep", after=[parent["id"]])
        with self.q._transaction(write=True) as db:
            db.execute("DROP TABLE dependency_reports")
        self.end(child, service(503))
        self.q.settle(child["ticket"])
        with self.assertRaisesRegex(ValueError, "inputs changed"):
            self.q.claim()
        with self.q._transaction(write=True) as db:
            db.execute("INSERT INTO meta VALUES ('v6_last_attempt_rowid','2')")
        retry, = self.q.claim()
        self.assertIn(parent["directory"] + "/report.md", retry["spawn"]["message"])

    def test_reporting_observes_legacy_events_without_reclassifying_attempts(self):
        from ag2_research.recovery_report import legacy_lines

        item = self.new()
        agent = self.end(item, REFUSED).stem
        attempt = dict(agent=agent, outcome="blocked", ended=150)
        events = [attempt, dict(attempt, agent=None), dict(attempt, outcome="refused", ended=80),
                  dict(attempt, agent="unknown", outcome="safety"), dict(attempt, ended=200)]
        former = [dict(former_hold={"released_at": 175}, attempts=n) for n in (0, 2)]
        lines = legacy_lines(self.root, events, former, 100, 200)
        self.assertIn("| 기록된 거절과 이전 종료 로그로 추가 확인한 거절 합계 | 1 | 2 |", lines)
        self.assertIn("| 위 합계 중 과거 차단·제한에서 확인한 거절 | 1 | 1 |", lines)
        self.assertIn("| 과거 차단·제한 중 종료 로그 미확인 | 1 | 1 |", lines)
        self.assertIn("| 한 번도 배정되지 않고 보류에서 검토로 옮긴 과제 | 1 | 1 |", lines)
        self.assertEqual(attempt["outcome"], "blocked")
        self.assertNotIn(agent, str(lines))
