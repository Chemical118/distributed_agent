"""Offline safeguards for VM continuations and human access handoffs."""

import json
from pathlib import Path
import unittest

import test_ag2_settlement as settlement
from test_ag2_access_questions import ACCESS, DATA
from test_ag2_application import routine


class VMSafeguardTests(unittest.TestCase):
    def setUp(self):
        self.fixture = settlement.SettlementTests()
        self.addCleanup(self.fixture.doCleanups)
        self.fixture.setUp()
        self.q = self.fixture.q

    def end_with_access(self, item, kind="captcha"):
        marker = Path(item["directory"]) / "access.json"
        marker.write_text(json.dumps(dict(ACCESS, kind=kind)))
        return self.fixture.end(item)

    def verify(self, ask):
        return self.q.verify_vm_access(ask, dataset_id=DATA, scope=ACCESS["scope"],
                                       vm_tab="tab-1", verified=True)

    def assert_no_send(self, result):
        self.assertNotIn(result["action"], ("resume_vm_worker", "send_input"))
        self.assertNotIn("send_input", result)

    def assert_verification_blocked(self, ask):
        try:
            result = self.verify(ask)
        except ValueError:
            return
        self.assertNotEqual(result["action"], "continue_in_vm")
        self.assert_no_send(result)
        for worker in result.get("workers", []):
            self.assert_no_send(worker)

    def test_late_restriction_only_stops_the_affected_worker(self):
        restricted, peer = self.fixture.new("restricted", role="methods")
        healthy = self.fixture.new("healthy")
        self.end_with_access(restricted)
        healthy_log = self.end_with_access(healthy)
        ask = self.q.request_data_access(step="catalog", **ACCESS)["request_id"]
        for item in (restricted, healthy):
            self.assertEqual(self.q.settle(item["ticket"])["request_id"], ask)

        # The peer's access restriction arrives after registration.
        with self.q._transaction(write=True) as db:
            db.execute("UPDATE attempts SET ended=1, outcome='access' WHERE ticket=?", (peer["ticket"],))
            db.execute("UPDATE tasks SET state='failed' WHERE id=?", (peer["id"],))

        ready = self.verify(ask)
        self.assertIn("catalog", ready["main_steps"])
        workers = ready["workers"]
        self.assertEqual([w["ticket"] for w in workers if w["action"] == "resume_vm_worker"],
                         [healthy["ticket"]], "Only the healthy worker should resume")
        self.assertEqual([w["send_input"]["target"] for w in workers if "send_input" in w],
                         [healthy_log.stem])

    def check_pending_repair(self, *, sent):
        item = self.fixture.new()
        ticket = item["ticket"]
        log = self.fixture.end(item)
        self.assertEqual(self.q.settle(ticket)["action"], "send_input")
        if sent:
            self.q.repair_sent(ticket, "submission-1")

        try:
            request = self.q.request_data_access(ticket=ticket, **ACCESS)
        except ValueError:
            request = None
        status = self.q.status()
        if request is not None:
            self.assert_no_send(request)
            if "request_id" in request:
                self.assert_verification_blocked(request["request_id"])
        self.assertFalse(status["access_actions"])
        self.assertFalse(status["pending_data_access"])

        self.fixture.turn(log, turn_id="repaired")
        ask = self.q.request_data_access(ticket=ticket, **ACCESS)["request_id"]
        worker, = self.verify(ask)["workers"]
        self.assertEqual(worker["action"], "resume_vm_worker")
        self.assertEqual(worker["send_input"]["target"], log.stem)

    def test_reserved_repair_blocks_vm_until_next_turn(self):
        self.check_pending_repair(sent=False)

    def test_sent_repair_blocks_vm_until_next_turn(self):
        self.check_pending_repair(sent=True)

    def check_application_captcha(self, *, remove_marker):
        item = self.fixture.new("applicant")
        self.end_with_access(item, kind="application")
        form = self.fixture.root / "config" / "form.json"
        form.write_text(json.dumps(routine(human="captcha")))
        ask = self.fixture.cli("plan-application", "config/form.json", "--ticket", item["ticket"],
                               "--dataset-id", DATA, "--scope", ACCESS["scope"])["request_id"]
        marker = Path(item["directory"]) / "access.json"
        if remove_marker:
            marker.unlink()
        else:
            marker.write_text(json.dumps(ACCESS))

        worker, = self.verify(ask)["workers"]
        self.assertIn(worker["action"], ("check_application", "review"))
        self.assertNotIn("send_input", worker)

    def test_application_captcha_survives_missing_marker(self):
        self.check_application_captcha(remove_marker=True)

    def test_application_captcha_survives_replacement_by_captcha_marker(self):
        self.check_application_captcha(remove_marker=False)

    def test_application_cannot_be_relabelled_after_vm_opens_the_form(self):
        item = self.fixture.new()
        self.end_with_access(item, "application")
        ticket = item["ticket"]
        ask = self.q.application_plan(routine(human="captcha"), ticket=ticket,
                                      dataset_id=DATA, scope=ACCESS["scope"])["request_id"]
        self.assertEqual(self.verify(ask)["workers"][0]["action"], "check_application")
        marker = Path(item["directory"]) / "access.json"
        marker.write_text(json.dumps(ACCESS))
        with self.assertRaises(ValueError):
            self.q.request_data_access(ticket=ticket, **ACCESS)
        marker.unlink()
        with self.assertRaises(ValueError):
            self.q.request_data_access(ticket=ticket, **ACCESS)

    def test_late_denial_removes_main_vm_resumption(self):
        ask = self.q.request_data_access(step="read", **ACCESS)["request_id"]
        self.verify(ask)
        later = self.q.request_data_access(step="identity", **dict(ACCESS, kind="login"))["request_id"]
        self.q.access_prompt(later, vm_tab="tab-1")
        self.q.access_asked(later)
        self.q.resolve_data_access(later, DATA, "denied")
        self.assertFalse(self.q.status()["pending_main_resumes"])
        with self.assertRaises(ValueError):
            self.q.resume_main_access(ask, "read")

    def test_new_worker_turn_survives_acknowledgement_of_previous_question(self):
        item = self.fixture.new()
        log = self.end_with_access(item)
        ticket = item["ticket"]
        ask = self.q.settle(ticket)["request_id"]
        self.q.access_prompt(ask, vm_tab="tab-1")
        (Path(item["directory"]) / "access.json").write_text(json.dumps(dict(ACCESS, scope="second")))
        self.fixture.turn(log, turn_id="second")
        response = self.q.access_asked(ask)
        self.assertEqual(response["workers"][0]["action"], "settle_worker")
        self.assertEqual(self.q.status()["counts"], {"active": 1})
        self.assertEqual(self.q.settle(ticket)["scope"], "second")
        self.q.resolve_data_access(ask, DATA, "granted", verified=True)
        self.assertEqual(self.q.status()["counts"], {"active": 1})

    def test_review_of_an_input_vetoes_a_shared_resumption_in_either_order(self):
        source = self.fixture.new("source")
        dependent = self.fixture.new("dependent")
        for item in (dependent, source):
            self.end_with_access(item)
            ask = self.q.settle(item["ticket"])["request_id"]
        # Simulate a dependency receipt that predates discovery of an invalid input.
        with self.q._transaction(write=True) as db:
            db.execute("""UPDATE tasks SET spec=json_set(spec,'$.after',json_array('source'))
                          WHERE id='dependent'""")
        (Path(source["directory"]) / "access.json").unlink()
        results = self.verify(ask)["workers"]
        self.assertEqual([w["action"] for w in results], ["review", "review"])
        self.assertFalse(any("send_input" in w for w in results))

    def test_repeat_registration_allows_human_handoff_only(self):
        item = self.fixture.new()
        ticket = item["ticket"]
        log = self.end_with_access(item)
        first = self.q.request_data_access(ticket=ticket, **ACCESS)["request_id"]
        worker, = self.verify(first)["workers"]
        self.assertEqual(worker["action"], "resume_vm_worker")
        self.fixture.turn(log, turn_id="continued")
        self.q.settle(ticket)

        # Try verification before preparing a prompt, which itself blocks verification.
        again = self.q.request_data_access(ticket=ticket, **ACCESS)["request_id"]
        self.assert_verification_blocked(again)
        prompt = self.fixture.cli("access-prompt", again, "--vm-tab", "tab-1")
        self.assertEqual(prompt["action"], "request_user_input_async")
        self.fixture.cli("access-asked", again)
        waiting = self.q.status()["pending_data_access"]
        self.assertIn((item["id"], again), [(w["task"], w["request_id"]) for w in waiting])
