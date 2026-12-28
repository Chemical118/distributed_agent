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

    @staticmethod
    def vm_ready(ask, dataset=DATA, scope="tables", tab="tab-1"):
        return ("verify-vm-access", ask, "--dataset-id", dataset, "--scope", scope,
                "--vm-tab", tab, "--verified")

    def test_vm_opens_exact_page_without_a_question_or_an_access_wait(self):
        first = self.request("catalog")
        ask = first["request_id"]
        self.assertEqual(first["action"], "check_vm_captcha")
        self.assertNotIn("request_user_input_async", first)
        self.assertEqual(self.request("backup")["request_id"], ask)
        self.assertEqual(self.cli("status")["access_actions"], [first])
        self.assertEqual(self.cli("access-prompt", ask), first)
        report = Path(self.cli("report", "--now")["path"]).read_text()
        self.assertIn("VM 접근 또는 작업자 재개 확인 필요", report)
        self.assertNotIn("전송 확인이 필요한 사용자 질문", report)
        self.rejected("access-asked", ask)
        self.rejected(*self.vm_ready(ask)[:-1])
        self.rejected(*self.vm_ready(ask, dataset="other"))
        self.rejected(*self.vm_ready(ask, scope="other"))
        self.rejected(*self.vm_ready(ask, tab="https://invalid"))
        self.unsent(ask)
        ready = self.cli(*self.vm_ready(ask))
        self.assertEqual(ready["action"], "continue_in_vm")
        self.assertCountEqual(ready["main_steps"], ["catalog", "backup"])
        self.assertFalse(ready["workers"])
        self.unsent()
        self.resumes(ask, "catalog", "backup")
        with self.fixture.q._transaction() as db:
            row = db.execute("SELECT asked_at,vm_tab FROM access_questions WHERE request_id=?", (ask,)).fetchone()
            self.assertEqual(tuple(row), (None, "tab-1"))
        self.rejected(*self.vm_ready(ask))
        self.rejected("access-prompt", ask)
        self.rejected("access-asked", ask)
        self.rejected("resolve-data-access", ask, "granted", "--dataset-id", DATA, "--verified")
        self.cli("resume-main-access", ask, "--step", "catalog")
        self.resumes(ask, "backup")

    def test_vm_handoff_continues_same_worker_and_preserves_repair(self):
        item = self.fixture.new("lookup")
        marker = Path(item["directory"]) / "access.json"
        marker.write_text(json.dumps(ACCESS))
        log = self.fixture.end(item)
        ticket = item["ticket"]
        ask = self.cli("settle", ticket)["request_id"]
        self.assertEqual(self.request("main")["request_id"], ask)
        self.assertEqual(self.cli("settle", ticket)["action"], "check_access_question")
        result = self.cli(*self.vm_ready(ask))
        handoff, = result["workers"]
        self.assertEqual((handoff["action"], handoff["ticket"]), ("resume_vm_worker", ticket))
        self.assertEqual(handoff["send_input"]["target"], log.stem)
        self.assertFalse(handoff["send_input"]["interrupt"])
        self.assertNotIn("tab-1", handoff["send_input"]["message"])
        self.assertIn("access.json", handoff["send_input"]["message"])
        self.resumes(ask, "main")
        status = self.cli("status")
        self.assertEqual(status["counts"], {"active": 1})
        self.assertFalse(status["pending_data_access"])
        self.assertFalse(status["access_waits"])
        self.assertEqual(status["access_actions"][0]["action"], "check_vm_worker")
        self.assertFalse(self.cli("claim"))
        temporary = log.rename(log.parent / "offline")
        self.assertEqual(self.cli("settle", ticket)["action"], "check_vm_worker")
        temporary.rename(log)
        repeat = self.cli("settle", ticket)
        self.assertEqual(repeat["action"], "check_vm_worker")
        self.assertNotIn("send_input", repeat)
        marker.unlink()
        self.fixture.turn(log, turn_id="continued")
        self.assertEqual(self.cli("settle", ticket)["action"], "send_input")
        self.fixture.files(item)
        self.fixture.turn(log, turn_id="repaired")
        self.assertEqual(self.cli("settle", ticket)["action"], "completed")
        self.unsent()
        self.assertEqual(self.cli("status")["jobs"][0]["attempts"], 1)

    def test_only_the_unsent_browser_check_can_continue_without_the_user(self):
        for kind in ("login", "email", "mfa", "signature", "consent", "institution", "decision"):
            req = self.request(kind, scope=kind, kind=kind)
            self.assertIn(req["action"], ("prepare_vm", "request_user_input_async"))
            self.rejected(*self.vm_ready(req["request_id"], scope=kind))
        for scope, args in (("present", ("--vm-tab", "waiting")), ("offline", ("--vm-unavailable",))):
            ask = self.request(scope, scope=scope)["request_id"]
            self.prompt(ask, *args)
            self.rejected(*self.vm_ready(ask, scope=scope))
            self.cli("access-asked", ask)
            self.rejected(*self.vm_ready(ask, scope=scope))
            self.assertEqual(self.cli("access-prompt", ask)["action"], "wait_for_access")
        self.assertEqual(len(self.cli("status")["pending_data_access"]), 2)

    def test_vm_check_cannot_override_other_steps_or_denied_scope(self):
        login = self.request("identity", kind="login")["request_id"]
        ask = self.request("page")["request_id"]
        worker = self.worker("dependent", **ACCESS)
        self.assertEqual(self.cli("settle", worker["ticket"])["request_id"], ask)
        self.rejected(*self.vm_ready(ask))
        self.deliver(login)
        self.cli("resolve-data-access", login, "denied", "--dataset-id", DATA)
        self.rejected(*self.vm_ready(ask))
        self.rejected("access-prompt", ask, "--vm-tab", "tab")
        self.resumes(ask)
        self.unsent()
        self.assertEqual(self.cli("status")["pending_review"], ["dependent"])

    def test_stale_worker_turn_isolated_from_shared_confirmation(self):
        ask = self.request("catalog")["request_id"]
        item = self.fixture.new("worker")
        (Path(item["directory"]) / "access.json").write_text(json.dumps(ACCESS))
        log = self.fixture.end(item)
        self.cli("settle", item["ticket"])
        other = self.worker("healthy", **ACCESS)
        self.cli("settle", other["ticket"])
        self.fixture.turn(log, turn_id="changed")
        result = self.cli(*self.vm_ready(ask))
        self.assertCountEqual([(w["id"], w["action"]) for w in result["workers"]],
                              [("worker", "settle_worker"), ("healthy", "resume_vm_worker")])
        self.resumes(ask, "catalog")
        self.assertEqual(self.cli("status")["access_actions"][0]["task"], "healthy")
        (Path(item["directory"]) / "access.json").unlink()
        self.fixture.files(item)
        self.assertEqual(self.cli("settle", item["ticket"])["action"], "completed")

    def test_replayed_marker_cannot_loop_through_vm_continuations(self):
        item = self.fixture.new("worker")
        (Path(item["directory"]) / "access.json").write_text(json.dumps(ACCESS))
        log = self.fixture.end(item)
        ask = self.cli("settle", item["ticket"])["request_id"]
        self.cli(*self.vm_ready(ask))
        self.fixture.turn(log, turn_id="continued")
        for _ in range(2):
            self.assertEqual(self.cli("settle", item["ticket"])["action"], "review")
        self.unsent()
        # A real challenge observed in the VM can still be handed off to the user.
        current = self.cli("request-data-access", "--ticket", item["ticket"], "--dataset-id", DATA,
                           "--scope", "tables", "--kind", "captcha")["request_id"]
        self.assertNotEqual(current, ask)
        self.prompt(current, "--vm-tab", "tab-1")
        self.cli("access-asked", current)
        self.assertEqual(self.cli("status")["counts"], {"blocked": 1})

    def test_upgrade_preserves_unasked_and_delivered_questions(self):
        from ag2_research.upgrade import upgrade

        with self.fixture.q._transaction(write=True) as db:
            db.execute("DROP TABLE vm_worker_turns")
        item = self.fixture.new("early")
        (Path(item["directory"]) / "access.json").write_text(json.dumps(ACCESS))
        log = self.fixture.end(item)
        first = self.cli("settle", item["ticket"])
        self.assertEqual(first["action"], "prepare_vm")
        ask = first["request_id"]
        self.rejected(*self.vm_ready(ask))
        waiting = self.request("waiting", scope="other")["request_id"]
        self.deliver(waiting)
        prior = (self.fixture.root / "AGENTS.md").read_bytes()
        for expected in (True, False):
            result = upgrade(self.fixture.root, "f" * 40, "e" * 40, prior, live=True)
            self.assertEqual(result["changed"], expected)
        self.assertEqual(self.cli("access-prompt", ask)["action"], "check_vm_captcha")
        self.assertEqual(self.cli("access-prompt", waiting)["action"], "wait_for_access")
        self.rejected(*self.vm_ready(waiting, scope="other"))
        self.fixture.turn(log, turn_id="post-upgrade")
        worker, = self.cli(*self.vm_ready(ask))["workers"]
        self.assertEqual((worker["ticket"], worker["action"]), (item["ticket"], "review"))
        self.assertNotIn("send_input", worker)
        pending, = self.cli("status")["pending_data_access"]
        self.assertEqual(pending["request_id"], waiting)

    def test_vm_form_availability_requires_rechecking_the_application(self):
        from test_ag2_application import routine

        item = self.worker("applicant", **dict(ACCESS, kind="application"))
        path = self.fixture.root / "config" / "form.json"
        path.write_text(json.dumps(routine(human="captcha")))
        plan = ("plan-application", "config/form.json", "--ticket", item["ticket"],
                "--dataset-id", DATA, "--scope", "tables")
        ask = self.cli(*plan)["request_id"]
        worker, = self.cli(*self.vm_ready(ask))["workers"]
        self.assertEqual(worker["action"], "check_application")
        self.assertNotIn("send_input", worker)
        self.assertFalse(self.cli("status")["pending_application_receipts"])
        path.write_text(json.dumps(routine(human="login")))
        login = self.cli(*plan)
        self.assertEqual(login["action"], "prepare_vm")
        self.assertNotEqual(login["request_id"], ask)
        self.unsent(login["request_id"])

    def test_parallel_vm_confirmation_returns_only_one_delivery_per_worker(self):
        from concurrent.futures import ThreadPoolExecutor
        from ag2_research.queue import Queue

        items = [self.worker(key, **ACCESS) for key in ("primary", "other")]
        ids = [self.cli("settle", item["ticket"])["request_id"] for item in items]
        self.assertEqual(ids[0], ids[1])

        def confirm(_):
            try:
                return Queue(self.fixture.root).verify_vm_access(
                    ids[0], dataset_id=DATA, scope="tables", vm_tab="sample", verified=True)
            except ValueError:
                return None

        with ThreadPoolExecutor(max_workers=2) as pool:
            ready, = [r for r in pool.map(confirm, range(2)) if r]
        self.assertCountEqual([r["ticket"] for r in ready["workers"]], [i["ticket"] for i in items])
        self.assertEqual(self.cli("status")["counts"], {"active": 2})

    def test_vm_submission_receipt_protects_acknowledged_delivery(self):
        item = self.worker("sent", **ACCESS)
        ticket = item["ticket"]
        ask = self.cli("settle", ticket)["request_id"]
        self.rejected("vm-resume-sent", ask, ticket, "submission1")
        self.cli(*self.vm_ready(ask))
        for _ in range(2):
            self.assertTrue(self.cli("vm-resume-sent", ask, ticket, "submission1")["sent"])
        self.rejected("vm-resume-sent", ask, ticket, "submission2")
        self.rejected("vm-resume-undeliverable", ask, ticket)
        progress = self.cli("settle", ticket)
        self.assertTrue(progress["sent"])
        self.assertNotIn("send_input", progress)

    def test_confirmed_undeliverable_vm_resume_releases_only_its_slot(self):
        worker = self.worker("unsent", **ACCESS)
        other = self.worker("other", **ACCESS)
        ticket = worker["ticket"]
        ask = self.cli("settle", ticket)["request_id"]
        self.cli("settle", other["ticket"])
        self.cli(*self.vm_ready(ask))
        failed = ("vm-resume-undeliverable", ask, ticket)
        self.assertEqual(self.cli(*failed)["state"], "review")
        self.rejected(*failed)
        self.rejected("vm-resume-sent", ask, ticket, "late")
        status = self.cli("status")
        self.assertEqual(status["counts"], {"active": 1, "review": 1})
        self.assertEqual(status["pending_review"], ["unsent"])
        self.assertEqual(status["access_actions"][0]["task"], "other")
        self.assertFalse(status["pending_data_access"])
        self.assertFalse(self.cli("claim"))

    def test_changed_turn_prevents_non_delivery_and_allows_settlement(self):
        item = self.fixture.new("worker")
        ticket = item["ticket"]
        marker = Path(item["directory"]) / "access.json"
        marker.write_text(json.dumps(ACCESS))
        log = self.fixture.end(item)
        ask = self.cli("settle", ticket)["request_id"]
        self.cli(*self.vm_ready(ask))
        marker.unlink()
        self.fixture.files(item)
        self.fixture.turn(log, turn_id="continued")
        self.rejected("vm-resume-undeliverable", ask, ticket)
        self.assertEqual(self.cli("settle", ticket)["action"], "completed")

    def test_missing_worker_log_during_vm_check_does_not_block_other_steps(self):
        item = self.fixture.new("worker")
        (Path(item["directory"]) / "access.json").write_text(json.dumps(ACCESS))
        log = self.fixture.end(item)
        ask = self.cli("settle", item["ticket"])["request_id"]
        self.request("main")
        temporary = log.rename(log.parent / "offline")
        confirmed = self.cli(*self.vm_ready(ask))
        self.assertEqual(confirmed["workers"][0]["action"], "check_vm_worker")
        self.resumes(ask, "main")
        temporary.rename(log)
        self.assertEqual(self.cli("settle", item["ticket"])["action"], "resume_vm_worker")
        self.assertNotIn("send_input", self.cli("settle", item["ticket"]))

    def test_interrupted_prompt_and_verified_main_continuation(self):
        request = self.request("optional")
        ask = request["request_id"]
        self.assertEqual(request["action"], "check_vm_captcha")
        self.unsent(ask)
        args = self.prompt(ask, "--vm-tab", "tab-7")
        self.assertIn("tab-7", json.dumps(args))
        # Preparing native arguments does not confirm submission.
        self.rejected("resolve-data-access", ask, "granted", "--dataset-id", DATA, "--verified")
        self.unsent(ask)
        self.assertEqual(self.cli("status")["access_actions"][0]["action"], "check_access_question")
        self.assertEqual(self.cli("access-prompt", ask, "--vm-tab", "tab-7")["action"], "check_access_question")
        self.assertEqual(self.prompt(ask, "--confirmed-unsent"), args)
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
        self.assertEqual(result["action"], "check_vm_captcha")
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
        self.assertEqual(self.request("new-step")["action"], "check_vm_captcha")

    def test_worker_captcha_precedes_transport_retry_and_scope_survives_grant(self):
        item = self.fixture.new()
        path = Path(item["directory"]) / "access.json"
        path.write_text(json.dumps(dict(ACCESS, scope="aggregate-only")))
        self.fixture.end(item, settlement.service(503))
        ticket = item["ticket"]
        self.rejected("await-data-access", ticket, "--dataset-id", DATA, "--request-id", "legacy")
        req = self.cli("settle", ticket)
        self.assertEqual(req["action"], "check_vm_captcha")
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
        self.assertEqual(sum(r["action"] == "check_vm_captcha" for r in group), 1)
        self.assertEqual(len({r["submission_id"] for r in forms}), 1)
        self.assertEqual(sum(r["action"] == "submit_application" for r in forms), 1)
