"""Exercise historical disposition accounting and selective review with an offline queue."""
from contextlib import closing, redirect_stdout, redirect_stderr
from io import StringIO
from pathlib import Path
import json
import os
import sqlite3
import sys
import tempfile
import unittest
from unittest.mock import call, patch

from ag2_research import terminal
from ag2_research.cli import main
from ag2_research.policy import PROJECT
from ag2_research.queue import Queue, initialize

TOOLS = Path(__file__).resolve().parents[1] / "scripts/ag2_workspace"
sys.path.insert(0, str(TOOLS))
import history_review


def job(key, role="analysis", **extra):
    return dict(id=key, role=role, heads=["CAGE"], question="One decision?", **extra)


class HistoryTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory(dir=Path(__file__).resolve().parent)
        self.addCleanup(folder.cleanup)
        self.home = Path(folder.name) / "fake-codex"
        self.home.mkdir()
        self.enterContext(patch.dict(os.environ, CODEX_HOME=str(self.home)))
        self.root = Path(folder.name) / "research" / PROJECT
        initialize(self.root, "1" * 40)
        self.q = Queue(self.root)
        self.q.record_order(json.loads((TOOLS / "model-orders/user-20261228-0109.json").read_text()))

    def finish(self, item):
        self.q.bind(item["ticket"], "test-" + item["id"])
        path = Path(item["directory"])
        (path / "report.md").write_text("fixture")
        (path / "result.json").write_text(json.dumps(dict(
            disposition="report", summary="no private content", sources=["table"])))
        self.q.complete(item["ticket"])

    def legacy(self, item, outcome, detail="fixture", agent=None):
        # The current queue cannot issue these historical outcomes.
        with self.q._transaction(write=True) as db:
            db.execute("UPDATE tasks SET state=? WHERE id=?",
                       ("blocked" if outcome == "blocked" else "failed", item["id"]))
            db.execute("""UPDATE attempts SET outcome=?,detail=?,agent=?,ended=started
                          WHERE ticket=?""", (outcome, detail, agent, item["ticket"]))

    def test_duplicate_panels_and_distinct_decisions(self):
        batch = [job("x", "challenge"), job("y", "direction"), job("z", "methods")]
        path = self.root / "config/fixture.json"
        path.write_text(json.dumps(batch))
        out = StringIO()
        with redirect_stderr(out), redirect_stdout(out):
            self.assertEqual(main(["--root", str(self.root), "add", "config/fixture.json"]), 1)
        self.assertIn("same decision", out.getvalue())
        self.assertFalse(self.q.records())
        for item, intent in zip(batch, ("leakage", "investment", "denominator"), strict=True):
            item["decision_impact"] = intent
        self.assertEqual(len(self.q.add(batch)["added"]), 3)
        self.assertEqual(self.q.add(batch, select_reviews=True)["added"], [])
        with self.assertRaisesRegex(ValueError, "same decision"):
            self.q.add([dict(batch[0], id="another", role="methods")])
        self.q.add([job("legacy1", "direction"), job("legacy2", "methods")])
        self.assertFalse(self.q.add([job("legacy1", "direction"), job("legacy2", "methods")],
                                    select_reviews=True)["added"])
        self.q.add([job("standalone", "verification")], select_reviews=True)

    def test_model_refusal_is_distinct_from_a_restriction_in_history(self):
        self.q.add([job("solo"), job("pair", "methods")])
        astra, opus = self.q.claim_group("pair")
        self.finish(astra)
        self.q.fail(opus["ticket"], "refused", "provider safety refusal")
        for _ in range(2):
            item, = self.q.claim(job_id="solo")
            self.q.fail(item["ticket"], "refused", "provider content filter")
        before = self.q.status()
        result = history_review.scan(self.root)
        self.assertEqual(result["by_original"], {"partial": 1, "refused": 1})
        self.assertEqual(result["outcomes"], {"report": 1, "refused": 3})
        self.assertEqual(result["blocked_detail"], {})
        members = {entry["original"]: entry for entry in result["review"]}
        self.assertEqual(members["solo"]["refused_members"], {"solo": 2})
        self.assertEqual(members["pair"]["refused_members"], {opus["id"]: 1})
        self.assertEqual(members["pair"]["member_states"], {astra["id"]: "done", opus["id"]: "failed"})
        self.assertEqual(members["pair"]["recorded_deliveries"], [astra["id"]])
        self.assertEqual(members["pair"]["evidence_status"], "unverified")
        self.assertEqual(result["previously_refused_tasks"], {"failed": 2})
        self.assertEqual(self.q.status(), before)

    def test_saved_history_identifies_successful_fallback_after_refusal(self):
        self.q.add([job("refusal"), job("other")])
        for key, outcome in (("refusal", "refused"), ("other", "failed")):
            item, = self.q.claim(job_id=key)
            self.q.fail(item["ticket"], outcome, "private failure detail")
            self.finish(self.q.claim(job_id=key)[0])
        folder = self.root / "checkpoints/ag2-ledger"
        folder.mkdir(mode=0o700, parents=True, exist_ok=True)
        out = StringIO()
        with patch.object(sys, "argv", ["history_review", "--root", str(self.root), "--save"]), \
                patch.object(os, "umask"), redirect_stdout(out):
            history_review.main()
        saved = (folder / json.loads(out.getvalue())["snapshot"]).read_text()
        result = json.loads(saved)
        self.assertEqual(result["by_original"], {"settled_after_failure": 2})
        self.assertEqual(result["previously_refused_tasks"], {"done": 1})
        entries = {entry["original"]: entry for entry in result["review"]}
        self.assertEqual(entries["refusal"]["refused_members"], {"refusal": 1})
        self.assertEqual(entries["other"]["refused_members"], {})
        for key, entry in entries.items():
            self.assertEqual(entry["member_states"], {key: "done"})
            self.assertEqual(entry["evidence_status"], "unverified")
        self.assertNotIn("private", saved)
        self.assertNotIn("test-refusal", saved)

    def test_missing_output_note_cannot_create_a_safety_decision(self):
        self.q.add([job("missing", "modeling"), job("explicit", "modeling")])
        missing, explicit = self.q.claim(2)
        note = "report.md and result.json absent. No permission or safety issue reported."
        self.q.fail(missing["ticket"], "invalid", note)
        self.legacy(explicit, "safety", "confirmed task restriction")
        result = history_review.scan(self.root)
        self.assertEqual(result["outcomes"], {"invalid": 1, "safety": 1})
        self.assertEqual({r["original"]: r["disposition"] for r in result["review"]},
                         {"missing": "technical_review", "explicit": "restricted_or_unresolved"})

    def test_access_wait_disappears_on_grant_and_legacy_stops_stay_closed(self):
        self.q.add([job("asked"), job("old")])
        current, old = self.q.claim(2)
        self.q.await_data_access(current["ticket"], dataset_id="data1", request_id="question")
        self.legacy(old, "blocked")
        self.assertEqual(self.q.status()["counts"], {"blocked": 1, "legacy_blocked": 1})
        self.assertEqual(history_review.scan(self.root)["by_original"], {"blocked": 1, "legacy_blocked": 1})
        self.q.resolve_data_access("question", "data1", "granted")
        self.assertEqual(history_review.scan(self.root)["by_original"], {"in_progress": 1, "legacy_blocked": 1})
        self.finish(self.q.claim()[0])
        result = history_review.scan(self.root)
        self.assertEqual(result["by_original"], {"settled": 1, "legacy_blocked": 1})
        self.assertEqual(result["blocked_detail"], {"user_data_request": 1, "blocked": 1})
        self.assertEqual(result["legacy_native"], {"unissued": 1})
        self.assertEqual(self.q.status()["counts"], {"done": 1, "legacy_blocked": 1})
        self.assertEqual(self.q.records()[1]["state"], "blocked")
        self.assertEqual(self.q.claim(16), [])

    def test_transferred_holds_and_completed_unknown_errors_are_review_only(self):
        self.q.add([job(key) for key in ("held", "released", "unknown")])
        self.q.hold(["held", "released"], "private hold rationale")
        self.q.review_holds(["released"], "private release note")
        item, = self.q.claim()
        self.q.bind(item["ticket"], "private-agent")
        with patch.object(terminal, "read_terminal", return_value=terminal.Terminal("unknown", "private-turn")):
            self.q.settle(item["ticket"])
        self.assertCountEqual(self.q.status()["pending_review"], ["unknown", "released"])
        with patch.object(terminal, "read_terminal", side_effect=AssertionError):
            before = history_review.scan(self.root)
            self.assertEqual(before["by_original"], {"held": 1, "pending_review": 2})
            self.assertEqual(before["outcomes"], {"unclassified": 1})
            self.q.record_review("unknown", "deferred", "private review note")
            self.q.record_review("released", "gap", "private review note")
            after = history_review.scan(self.root)
        self.assertEqual(after["by_original"], {"held": 1, "previously_reviewed": 2})
        self.assertEqual(after["outcomes"], before["outcomes"])
        self.assertEqual(after["through_attempt"], before["through_attempt"])
        self.assertNotIn("private", str((before, after)))
        self.assertEqual(self.q.claim(16), [])

    def test_native_refusal_supplements_only_legacy_blocked_and_safety(self):
        keys = ("old", "safe", "wrong", "absent", "unbound", "access", "paused", "normal")
        self.q.add([job(key) for key in keys])
        items = {i["id"]: i for i in self.q.claim(len(keys))}
        for key, outcome in (("old", "blocked"), ("safe", "safety"), ("wrong", "safety"),
                             ("absent", "blocked"), ("access", "access")):
            self.legacy(items[key], outcome, "linked provider refused", "secret-" + key)
        self.legacy(items["unbound"], "blocked", "HTTP 529 upstream refusal")
        self.q.await_data_access(items["paused"]["ticket"], dataset_id="private", request_id="private")
        self.finish(items["normal"])
        sessions = self.home / "sessions"
        sessions.mkdir()
        with closing(sqlite3.connect(self.home / "state_5.sqlite")) as state, state:
            state.execute("CREATE TABLE threads(id,cwd,rollout_path)")
            for key in ("old", "safe", "wrong"):
                agent = "secret-" + key
                path = sessions / (agent + ".jsonl")
                state.execute("INSERT INTO threads VALUES(?,?,?)", (agent, str(self.root), str(path)))
                events = [
                    dict(type="session_meta", payload=dict(id=agent if key != "wrong" else "foreign",
                                                           cwd=str(self.root))),
                    dict(type="event_msg", payload=dict(type="task_started", turn_id="secret-turn")),
                    dict(type="event_msg", payload=dict(type="task_complete", turn_id="secret-turn",
                                                       error=dict(stop_reason="refusal"))),
                ]
                path.write_text("".join(json.dumps(ev) + "\n" for ev in events))
        before = self.q.status()
        with patch.object(terminal, "read_terminal", wraps=terminal.read_terminal) as inspect:
            result = history_review.scan(self.root)
        self.assertCountEqual(inspect.call_args_list, [call(self.root, "secret-" + key)
                                                       for key in ("old", "safe", "wrong", "absent")])
        self.assertEqual(result["legacy_native"], {"refused": 2, "unknown": 2, "unissued": 1})
        self.assertEqual(result["previously_refused_tasks"], {"blocked": 1, "failed": 1})
        entries = {entry["original"]: entry for entry in result["review"]}
        self.assertEqual(entries["old"]["refused_members"], {"old": 1})
        self.assertEqual(entries["old"]["member_states"], {"old": "blocked"})
        self.assertEqual(entries["safe"]["refused_members"], {"safe": 1})
        self.assertEqual(entries["safe"]["member_states"], {"safe": "failed"})
        for key in ("wrong", "absent", "access", "unbound"):
            self.assertEqual(entries[key]["refused_members"], {})
        self.assertEqual(result["by_original"], {"legacy_blocked": 3, "restricted_or_unresolved": 3,
                                                 "blocked": 1, "settled": 1})
        self.assertEqual(result["outcomes"], {"access": 1, "safety": 2, "blocked": 3,
                                              "user_data_request": 1, "report": 1})
        self.assertEqual(before, self.q.status())
        self.assertNotIn("secret", str(result))
        self.assertNotIn("provider", str(result))

    def test_receipt_only_inventory_ignores_all_error_and_delivery_text(self):
        self.q.add([job("model", "modeling"), job("panel", "methods"), job("old")])
        self.q.fail(self.q.claim(job_id="model")[0]["ticket"], "invalid", "no reissue")
        first, second = self.q.claim_group("panel")
        self.finish(first)
        self.q.fail(second["ticket"], "timeout", "no reissue")
        self.legacy(self.q.claim(job_id="old")[0], "blocked", "linked provider", "secret-agent")
        with self.q._transaction(write=True) as db:
            db.execute("PRAGMA query_only=ON")
            def reject_text(action, table, column, *args):
                if action == sqlite3.SQLITE_READ and column in {"detail", "result", "report", "reason", "note"}:
                    return sqlite3.SQLITE_DENY
                return sqlite3.SQLITE_OK
            db.set_authorizer(reject_text)
            with patch.object(Path, "read_bytes", side_effect=AssertionError):
                before = history_review.inventory(db, self.root)
        with self.q._transaction(write=True) as db:
            db.execute("UPDATE attempts SET detail='provider upstream 529 safety access timeout'")
        self.assertEqual(before, history_review.scan(self.root))
        self.assertEqual(before["by_original"], {"partial": 1, "technical_review": 1, "legacy_blocked": 1})
        self.assertEqual(before["legacy_native"], {"unknown": 1})

    def test_denial_stays_terminal_without_a_failure_or_replay(self):
        self.q.add([job("denied")])
        item, = self.q.claim()
        self.q.await_data_access(item["ticket"], dataset_id="data", request_id="access")
        self.q.resolve_data_access("access", "data", "denied")
        result = history_review.scan(self.root)
        self.assertEqual(result["by_original"], {"restricted_or_unresolved": 1})
        self.assertEqual(result["outcomes"], {"user_data_request": 1})
        self.assertEqual(self.q.claim(), [])

    def test_read_only_scan_and_no_replay(self):
        self.q.add([job("joined", "challenge"), job("kept"), job("paused"),
                    job("technical"), job("child", after=["joined"]), job("restricted")])
        self.q.hold(["paused"], "fixture")
        first, second, third = self.q.claim_group("joined")
        self.finish(second)
        self.q.fail(first["ticket"], "failed", "HTTP 529")
        self.q.fail(third["ticket"], "timeout", "timeout")
        kept, = self.q.claim(job_id="kept")
        self.q.fail(kept["ticket"], "failed", "overloaded")
        self.finish(self.q.claim(job_id="kept")[0])
        for i in range(2):
            item, = self.q.claim(job_id="technical")
            self.q.fail(item["ticket"], "failed", "HTTP 529")
        item, = self.q.claim(job_id="restricted")
        self.legacy(item, "access", "private detail", "secret-fixture")
        before = self.q.status()
        result = history_review.scan(self.root)
        self.assertEqual(before, self.q.status())
        self.assertEqual(result["originals"], 6)
        self.assertEqual(result["tasks"], 8)
        self.assertEqual(result["attempts"], 8)
        for action in ("partial", "settled_after_failure", "held", "technical_review", "restricted_or_unresolved"):
            self.assertEqual(result["by_original"][action], 1)
        self.assertNotIn("secret-fixture", str(result))
        self.assertNotIn("private detail", str(result))
        self.finish(self.q.claim(job_id="child")[0])
        later = history_review.scan(self.root)
        self.assertEqual(later["by_original"]["partial_already_used"], 1)
        used = next(row for row in later["review"] if row["original"] == "joined")
        self.assertEqual(used["evidence_status"], "unverified")
        self.assertEqual(used["recorded_deliveries"], [second["id"]])
