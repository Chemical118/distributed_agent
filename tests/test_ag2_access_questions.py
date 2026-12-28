"""Offline coordinator questions and worker handoffs through the distributed CLI."""

from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
import json
from pathlib import Path
import unittest

import test_ag2_settlement as settlement
from ag2_research.cli import main
from ag2_research.policy import LIMIT


DATA = "fixture"
ACCESS = dict(dataset_id=DATA, scope="tables", kind="captcha")


class AccessQuestionTests(unittest.TestCase):
    def setUp(self):
        self.fixture = settlement.SettlementTests()
        self.addCleanup(self.fixture.doCleanups)
        self.fixture.setUp()
        self.cli = self.fixture.cli

    def rejected(self, *args):
        with redirect_stderr(StringIO()), redirect_stdout(StringIO()):
            try:
                code = main(["--root", str(self.fixture.root), *args])
            except SystemExit as error:
                code = error.code
        self.assertNotEqual(code, 0, args)

    def request(self, step, scope="tables", kind="captcha"):
        return self.cli("request-data-access", "--step", step, "--dataset-id", DATA,
                        "--scope", scope, "--kind", kind)

    def prompt(self, ask, *vm):
        result = self.cli("access-prompt", ask, *vm)
        self.assertEqual(result["action"], "request_user_input_async")
        args = result["request_user_input_async"]
        self.assertIsInstance(args, dict)
        self.assertIn(DATA, json.dumps(args))
        return args

    def deliver(self, ask):
        self.prompt(ask, "--vm-unavailable")
        self.cli("access-asked", ask)

    def unsent(self, *ids):
        status = self.cli("status")
        self.assertCountEqual([a["request_id"] for a in status["access_actions"]], ids)
        self.assertEqual(status["pending_data_access"], [])

    def resumes(self, ask, *steps):
        rows = self.cli("status")["pending_main_resumes"]
        self.assertCountEqual([(r["task"], r["request_id"], r["dataset_id"]) for r in rows],
                              [(step, ask, DATA) for step in steps])

    def worker(self, key, **fields):
        item = self.fixture.new(key)
        (Path(item["directory"]) / "access.json").write_text(json.dumps(fields))
        self.fixture.end(item)
        return item

    def test_interrupted_prompt_and_verified_main_continuation(self):
        request = self.request("optional")
        ask = request["request_id"]
        self.assertEqual(request["action"], "prepare_vm")
        self.unsent(ask)
        args = self.prompt(ask, "--vm-tab", "tab-7")
        self.assertIn("tab-7", json.dumps(args))
        # Preparing native arguments does not confirm submission.
        self.rejected("resolve-data-access", ask, "granted", "--dataset-id", DATA, "--verified")
        self.unsent(ask)
        self.prompt(ask, "--vm-tab", "tab-7")
        self.cli("access-asked", ask)
        status = self.cli("status")
        self.assertEqual(status["access_actions"], [])
        row, = status["pending_data_access"]
        self.assertEqual((row["origin"], row["task"], row["request_id"], row["dataset_id"]),
                         ("main", "optional", ask, DATA))
        self.assertEqual(status["jobs"], [])
        self.assertEqual(status["active"], [])
        self.cli("resolve-data-access", ask, "later", "--dataset-id", DATA)
        grant = ("resolve-data-access", ask, "granted", "--dataset-id")
        self.rejected(*grant, DATA)
        self.rejected(*grant, "other", "--verified")
        self.assertEqual(self.cli("status")["pending_data_access"][0]["request_id"], ask)
        self.resumes(ask)
        self.cli(*grant, DATA, "--verified")
        self.unsent()
        self.rejected("resume-main-access", ask, "--step", "other")
        self.resumes(ask, "optional")
        self.cli("resume-main-access", ask, "--step", "optional")
        self.resumes(ask)
        self.assertEqual(self.cli("status")["jobs"], [])

    def test_denied_main_wait_leaves_all_worker_slots_available(self):
        ask = self.request("collect")["request_id"]
        self.deliver(ask)
        self.fixture.q.add([dict(id=f"job{i}", role="reading", heads=["CAGE"], question="Fixture")
                            for i in range(LIMIT)])
        self.assertEqual(len(self.cli("claim", "--count", str(LIMIT))), LIMIT)
        self.cli("resolve-data-access", ask, "denied", "--dataset-id", DATA)
        self.unsent()
        self.resumes(ask)

    def test_shared_prompt_has_separate_resumes_and_respects_scope_and_kind(self):
        ask = self.request("collect")["request_id"]
        self.assertEqual(self.request("check")["request_id"], ask)
        other = self.request("other", scope="images")["request_id"]
        login = self.request("signin", kind="login")["request_id"]
        self.assertEqual(len({ask, other, login}), 3)
        self.unsent(ask, other, login)
        self.deliver(ask)
        self.cli("resolve-data-access", ask, "granted", "--dataset-id", DATA, "--verified")
        self.unsent(other, login)
        self.resumes(ask, "collect", "check")
        self.cli("resume-main-access", ask, "--step", "check")
        self.resumes(ask, "collect")
        self.cli("resume-main-access", ask, "--step", "collect")
        self.resumes(ask)

    def test_native_handoff_shares_one_question_and_requeues_only_waiting_worker(self):
        worker = self.worker("waiting", **ACCESS)
        peer = self.fixture.new("independent")
        result = self.cli("settle", worker["ticket"])
        self.assertEqual(result["action"], "prepare_vm")
        ask = result["request_id"]
        self.assertEqual(self.request("collect")["request_id"], ask)
        self.unsent(ask)
        self.deliver(ask)
        self.fixture.files(peer)
        self.fixture.end(peer)
        self.cli("settle", peer["ticket"])
        status = self.cli("status")
        self.assertEqual({j["id"]: j["state"] for j in status["jobs"]},
                         {"waiting": "blocked", "independent": "done"})
        self.assertCountEqual([(r["task"], r["request_id"]) for r in status["pending_data_access"]],
                              [("waiting", ask), ("collect", ask)])
        self.assertEqual(self.cli("claim"), [])
        self.cli("resolve-data-access", ask, "granted", "--dataset-id", DATA, "--verified")
        resumed, = self.cli("claim", "--count", str(LIMIT))
        self.assertEqual(resumed["id"], worker["id"])
        self.assertEqual(resumed["spawn"]["model"], worker["spawn"]["model"])
        self.resumes(ask, "collect")

    def test_worker_joining_sent_question_stays_stopped_on_denial(self):
        ask = self.request("collect")["request_id"]
        self.deliver(ask)
        item = self.worker("late", **ACCESS)
        self.assertEqual(self.cli("settle", item["ticket"])["request_id"], ask)
        status = self.cli("status")
        self.assertEqual(status["access_actions"], [])
        self.assertEqual(status["jobs"][0]["state"], "blocked")
        self.cli("resolve-data-access", ask, "denied", "--dataset-id", DATA)
        self.unsent()
        self.resumes(ask)
        self.assertEqual(self.cli("claim"), [])

    def test_invalid_request_and_worker_fields_cannot_open_questions(self):
        self.rejected("request-data-access", "--step", "bad", "--dataset-id", DATA,
                      "--scope", "../bad", "--kind", "captcha")
        for key, fields in [("extra", dict(ACCESS, extra="unexpected")),
                            ("missing", dict(dataset_id=DATA, kind="captcha"))]:
            with self.subTest(key=key):
                worker = self.worker(key, **fields)
                self.assertNotIn("request_id", self.cli("settle", worker["ticket"]))
                self.unsent()

    def test_application_status_is_reconciled_before_another_submission(self):
        from test_ag2_application import routine

        path = self.fixture.root / "config" / "form.json"
        path.write_text(json.dumps(routine()))
        plan = ("plan-application", "config/form.json", "--step", "source", "--dataset-id", DATA,
                "--scope", "tables")
        first = self.cli(*plan)
        self.assertEqual(first["action"], "submit_application")
        self.assertEqual(self.cli(*plan)["action"], "check_status")
        receipt, = self.cli("status")["pending_application_receipts"]
        self.assertEqual(first["submission_id"], receipt["submission_id"])
        self.cli("application-receipt", first["submission_id"], "not_submitted")
        retry = self.cli(*plan)
        self.assertEqual(retry["action"], "submit_application")
        self.assertNotEqual(first["submission_id"], retry["submission_id"])
        self.cli("application-receipt", retry["submission_id"], "received")
        self.assertFalse(self.cli("status")["pending_application_receipts"])
        self.rejected("application-receipt", retry["submission_id"], "not_submitted")
        self.assertEqual(self.cli(*plan)["action"], "check_status")
        self.unsent()

    def test_human_step_on_an_ordinary_form_cannot_be_lost_or_bypassed(self):
        from test_ag2_application import routine

        path = self.fixture.root / "config" / "form.json"
        plan = ("plan-application", "config/form.json", "--step", "source", "--dataset-id", DATA,
                "--scope", "tables")
        path.write_text(json.dumps(routine(human="captcha", receipt="unknown")))
        ask = self.cli(*plan)["request_id"]
        self.rejected("access-asked", ask)
        path.write_text(json.dumps(routine()))
        self.rejected(*plan)
        self.deliver(ask)
        self.cli("resolve-data-access", ask, "denied", "--dataset-id", DATA)
        self.rejected(*plan)
        self.assertFalse(self.cli("status")["pending_application_receipts"])
        for bad in ('{"human":"captcha","human":"none"}', '{"personal_value":"secret"}'):
            path.write_text(bad)
            self.rejected(*plan)
        self.unsent()

    def test_worker_application_needs_independent_main_checks(self):
        from test_ag2_application import routine

        item = self.worker("worker", **dict(ACCESS, kind="application"))
        self.assertEqual(self.cli("settle", item["ticket"])["action"], "check_application")
        self.assertFalse(self.cli("status")["pending_application_receipts"])
        path = self.fixture.root / "config" / "form.json"
        path.write_text(json.dumps(routine(human="login")))
        task = ("plan-application", "config/form.json", "--ticket", item["ticket"], "--dataset-id", DATA,
                "--scope")
        self.rejected(*task, "different")
        ask = self.cli(*task, "tables")["request_id"]
        self.unsent(ask)
        self.assertEqual(self.cli("settle", item["ticket"])["request_id"], ask)
        self.deliver(ask)
        self.assertEqual(self.cli("status")["counts"], {"blocked": 1})

    def test_main_no_ticket_report_covers_unsent_waiting_and_ready(self):
        req = self.request("extra", kind="institution")
        self.assertEqual(req["action"], "request_user_input_async")
        ask = req["request_id"]
        def report():
            return Path(self.cli("report", "--now")["path"]).read_text()

        from unittest.mock import patch
        with patch("ag2_research.queue._now", return_value=201):
            self.assertIn(ask, report().split("## 전송 확인이 필요한 사용자 질문")[1])
        self.cli("access-asked", ask)
        with patch("ag2_research.queue._now", return_value=202):
            self.assertIn("extra · fixture", report().split("## 사용자 데이터 접근 확인 대기")[1])
        self.cli("resolve-data-access", ask, "granted", "--dataset-id", DATA, "--verified")
        with patch("ag2_research.queue._now", return_value=203):
            self.assertIn("extra · fixture", report().split("## 접근 확인 후 재개할 메인 조사")[1])

    def test_older_workspace_requires_upgrade_before_enabling_new_policy(self):
        from ag2_research.queue import initialize
        from ag2_research.upgrade import upgrade

        root = self.fixture.root
        with self.fixture.q._transaction(write=True) as db:
            for name in ("access_workers", "access_main_steps", "access_questions", "application_submissions"):
                db.execute(f"DROP TABLE {name}")
        initialize(root, "f" * 40)
        self.assertNotIn("access_actions", self.cli("status"))
        self.rejected("request-data-access", "--step", "unavailable", "--dataset-id", DATA,
                      "--scope", "tables", "--kind", "captcha")
        old = self.fixture.new()
        self.assertNotIn("access.json", old["spawn"]["message"])
        upgrade(root, "f" * 40, "e" * 40, (root / "AGENTS.md").read_bytes(), live=True)
        self.unsent()
        self.assertIn("access.json", self.fixture.new("new")["spawn"]["message"])
        self.assertEqual(self.request("new-step")["action"], "prepare_vm")

    def test_worker_captcha_precedes_transport_retry_and_scope_survives_grant(self):
        item = self.fixture.new()
        path = Path(item["directory"]) / "access.json"
        path.write_text(json.dumps(dict(ACCESS, scope="aggregate-only")))
        self.fixture.end(item, settlement.service(503))
        ticket = item["ticket"]
        self.rejected("await-data-access", ticket, "--dataset-id", DATA, "--request-id", "legacy")
        req = self.cli("settle", ticket)
        self.assertEqual(req["action"], "prepare_vm")
        self.assertFalse(self.cli("claim"))
        self.deliver(req["request_id"])
        self.cli("resolve-data-access", req["request_id"], "granted", "--dataset-id", DATA, "--verified")
        resumed, = self.cli("claim")
        self.assertIn("aggregate-only", resumed["spawn"]["message"])
        self.assertEqual(self.cli("status")["failures"], [])

    def test_delivery_and_answer_survive_worker_terminal_log_outage(self):
        item = self.fixture.new()
        marker = Path(item["directory"]) / "access.json"
        marker.write_text(json.dumps(ACCESS))
        terminal = self.fixture.end(item)
        ask = self.cli("settle", item["ticket"])["request_id"]
        self.assertEqual(ask, self.request("main")["request_id"])
        temporary = terminal.rename(terminal.parent / "offline")
        self.deliver(ask)
        pending = self.cli("status")
        self.assertEqual(pending["access_actions"][0]["action"], "check_access_worker")
        report = Path(self.cli("report", "--now")["path"]).read_text()
        self.assertIn("질문 전송 후 작업자 종료 확인 필요", report)
        self.assertNotIn("전송 확인이 필요한 사용자 질문", report)
        self.assertEqual(pending["pending_data_access"][0]["task"], "main")
        self.assertEqual(self.cli("access-prompt", ask)["action"], "wait_for_access")
        self.cli("resolve-data-access", ask, "granted", "--dataset-id", DATA, "--verified")
        self.assertFalse(self.cli("claim"))
        self.resumes(ask, "main")
        temporary.rename(terminal)
        self.assertEqual(self.cli("settle", item["ticket"])["action"], "resume_worker")
        self.assertEqual(self.cli("claim")[0]["id"], item["id"])
        self.assertFalse(self.cli("status")["access_actions"])

    def test_existing_external_receipt_survives_restart_and_changed_form_flags(self):
        from test_ag2_application import routine
        for value in ("unknown", "submitted"):
            path = self.fixture.root / "config" / "form.json"
            args = ("plan-application", "config/form.json", "--step", "catalog",
                    "--dataset-id", DATA, "--scope", value)
            path.write_text(json.dumps(routine(receipt=value)))
            result = self.cli(*args)
            self.assertEqual(result["action"], "check_status")
            path.write_text(json.dumps(routine()))
            self.assertEqual(self.cli(*args), result)
        self.assertEqual(len(self.cli("status")["pending_application_receipts"]), 1)

    def test_parallel_reports_have_one_question_and_one_application_reservation(self):
        from concurrent.futures import ThreadPoolExecutor
        from ag2_research.queue import Queue
        from test_ag2_application import routine
        def ask(i):
            return Queue(self.fixture.root).request_data_access(step=f"s{i}", **ACCESS)
        def apply(i):
            return Queue(self.fixture.root).application_plan(
                routine(), dataset_id="published", scope="open", step=f"s{i}")
        with ThreadPoolExecutor(max_workers=4) as pool:
            group = list(pool.map(ask, range(4)))
            forms = list(pool.map(apply, range(4)))
        self.assertEqual(len({r["request_id"] for r in group}), 1)
        self.assertEqual(sum(r["action"] == "prepare_vm" for r in group), 1)
        self.assertEqual(len({r["submission_id"] for r in forms}), 1)
        self.assertEqual(sum(r["action"] == "submit_application" for r in forms), 1)
