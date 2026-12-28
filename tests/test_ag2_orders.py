"""Offline model order history, dispatch and first-claim boundaries."""

import json
import sqlite3
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch

from ag2_research.policy import ASTRA, FABLE, OPUS, PROJECT, ROLES, SONNET, SONNET_55, profile
from ag2_research.queue import Queue, initialize


ORDER_DIR = Path(__file__).resolve().parents[1] / "scripts/ag2_workspace/model-orders"
V5 = json.loads((ORDER_DIR / "user-20261226-1727.json").read_text())
V6 = json.loads((ORDER_DIR / "user-20261228-0109.json").read_text())


def order(minute, routes):
    return {
        "id": f"user-20261226-17{minute:02}",
        "effective_kst": f"2026-12-26T17:{minute:02}:00+09:00",
        "routes": routes,
    }


INITIAL = order(
    27,
    {
        "hypothesis": [["gpt-6.3-astra", "xhigh"]],
        "parallel-opus": [["anthropic/claude-opus-5-6", "xhigh"]],
        "reading": [["anthropic/claude-opus-5-6", "xhigh"], ["gpt-6.3-astra", "high"]],
    },
)


def job(name, role="reading"):
    return {"id": name, "role": role, "heads": ["CAGE"], "question": "Synthetic check"}


class OrderTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name) / "research" / PROJECT
        initialize(self.root, "1" * 40)
        self.queue = Queue(self.root)

    def claim(self, name, number, model, effort="xhigh"):
        (claim,) = self.queue.claim(job_id=name)
        spawn = claim["spawn"]
        self.assertEqual((spawn["model"], spawn["reasoning_effort"]), (model, effort))
        self.assertFalse(spawn["fork_context"])
        self.assertEqual(Path(claim["directory"]).name, str(number))
        (receipt,) = [a for a in self.queue.status()["active"] if a["ticket"] == claim["ticket"]]
        self.assertEqual(
            (receipt["task"], receipt["number"], receipt["model"], receipt["effort"]),
            (name, number, model, effort),
        )
        return claim

    def fail(self, claim, expected, cause="failed"):
        result = self.queue.fail(claim["ticket"], cause, "mock")
        self.assertEqual(result, {"id": claim["id"], "state": expected})

    def test_history_is_explicit_idempotent_and_cumulative(self):
        cfg = self.root / "config/profile.json"
        original = cfg.read_bytes()
        fresh = self.queue.orders()
        self.assertEqual(fresh["history"], [])
        base = fresh["effective_routes"]
        self.assertEqual(set(base), set(ROLES))
        self.assertEqual(base["reading"], [[OPUS, "xhigh"], [FABLE, "high"]])
        with self.queue._transaction() as db:
            table = db.execute("SELECT 1 FROM sqlite_master WHERE name='model_orders'").fetchone()
            self.assertIsNone(table)

        self.assertIs(self.queue.record_order(INITIAL)["changed"], True)
        second = order(28, {"reading": [[ASTRA, "max"]]})
        self.assertIs(self.queue.record_order(second)["changed"], True)
        self.queue = Queue(self.root)
        replay = {**INITIAL, "routes": dict(reversed(INITIAL["routes"].items()))}
        self.assertIs(self.queue.record_order(replay)["changed"], False)
        self.assertIs(self.queue.record_order(second)["changed"], False)
        expected = {
            "history": [INITIAL, second],
            "effective_routes": base | INITIAL["routes"] | second["routes"],
        }
        self.assertEqual(self.queue.orders(), expected)
        self.assertEqual(json.loads(json.dumps(self.queue.orders())), expected)
        self.assertEqual(cfg.read_bytes(), original)
        self.assertEqual(profile(), json.loads(original))
        self.assertEqual(self.queue.records(), [])

    def test_concurrent_installers_append_once(self):
        with ThreadPoolExecutor(max_workers=4) as pool:
            results = list(pool.map(self.queue.record_order, [INITIAL] * 4))
        self.assertCountEqual([r["changed"] for r in results], [True, False, False, False])
        self.assertEqual(self.queue.orders()["history"], [INITIAL])

    def test_sqlite_refuses_modifying_or_replacing_existing_orders(self):
        self.queue.record_order(INITIAL)
        with self.queue._transaction(write=True) as db:
            for sql in (
                "UPDATE model_orders SET routes='{}'",
                "DELETE FROM model_orders",
                """INSERT OR REPLACE INTO model_orders
                   SELECT id, '2026-12-27T00:00:00+09:00', '{}', 0 FROM model_orders""",
            ):
                with self.subTest(sql=sql), self.assertRaises(sqlite3.IntegrityError):
                    db.execute(sql)
        self.assertEqual(self.queue.orders()["history"], [INITIAL])

    def test_rejects_conflicts_and_outdated_patches_atomically(self):
        self.queue.record_order(INITIAL)
        before = self.queue.orders()
        for changed in (
            {**INITIAL, "routes": {"reading": [[ASTRA, "high"]]}},
            {**order(28, INITIAL["routes"]), "id": INITIAL["id"]},
            {**INITIAL, "id": "different"},
            order(26, {"survey": [[SONNET, "xhigh"]]}),
        ):
            with self.subTest(changed=changed), self.assertRaises(ValueError):
                self.queue.record_order(changed)
        self.assertEqual(self.queue.orders(), before)

    def test_requires_exact_fields_kst_and_safe_identifier(self):
        invalid = [None, [], {}, {**INITIAL, "extra": 1}]
        invalid.extend({k: v for k, v in INITIAL.items() if k != field} for field in INITIAL)
        invalid.extend({**INITIAL, "id": key} for key in ("", " ../id", "id\n", "a" * 97, 123))
        invalid.extend({**INITIAL, "effective_kst": stamp} for stamp in (
            None, "2026-02-30T17:27:00+09:00", "2026-12-26T17:27:00", "2026-12-26T08:27:00Z",
            "2026-12-26T17:27:00+08:00", "2026-12-26T17:27:00+0900", "bad+09:00",
        ))
        for bad in invalid:
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                self.queue.record_order(bad)
        self.assertEqual(self.queue.orders()["history"], [])

    def test_rejects_unknown_roles_and_malformed_or_repeated_steps(self):
        self.queue.record_order(INITIAL)
        invalid = [None, {}, [], {"parallel-opus-": [[OPUS, "high"]]}, {"main": [[ASTRA, "max"]]}]
        invalid.extend({"reading": steps} for steps in (
            None, [], "opus", [[OPUS]], [[OPUS, "high", "extra"]], [(OPUS, "high")],
            [{"model": OPUS, "effort": "high"}], [[[], "high"]], [[OPUS, None]],
            [["other", "xhigh"]], [[OPUS, "unknown"]], [[OPUS, "high"], [OPUS, "high"]],
            [[OPUS, "high"], [ASTRA, "high"], [OPUS, "xhigh"]],
            [[SONNET, "xhigh"], [SONNET_55, "xhigh"], [FABLE, "medium"], [ASTRA, "high"]],
        ))
        for bad in invalid:
            with self.subTest(routes=bad), self.assertRaises(ValueError):
                self.queue.record_order(order(28, bad))
        self.assertEqual(self.queue.orders()["history"], [INITIAL])

    def test_active_and_queued_legacy_retries_keep_the_base_route(self):
        self.queue.add([
            job("active"), job("waiting"), job("fresh"), job("parallel-opus-old", "challenge")
        ])
        with patch("ag2_research.queue._now", return_value=100):
            active = self.claim("active", 1, OPUS)
            self.fail(self.claim("waiting", 1, OPUS), "queued")
            companion = self.claim("parallel-opus-old", 1, FABLE)
            before = self.queue.status()
            self.queue.record_order(INITIAL)
            self.assertEqual(self.queue.status(), before)
            fresh = self.claim("fresh", 1, OPUS)
        self.queue = Queue(self.root)
        for claim in (active, fresh, companion):
            self.fail(claim, "queued", "refused")
        for name in ("active", "waiting"):
            self.fail(self.claim(name, 2, FABLE, "high"), "failed")
        self.fail(self.claim("parallel-opus-old", 2, ASTRA), "failed")
        self.fail(self.claim("fresh", 2, ASTRA, "high"), "failed")
        self.assertEqual(self.queue.claim(), [])

    def test_legacy_survey_already_on_fable_stays_terminal(self):
        self.queue.add([job("old", "survey")])
        self.fail(self.claim("old", 1, SONNET), "queued")
        prior = self.claim("old", 2, SONNET_55)
        # A v2 receipt had Fable medium at attempt two, without Sonnet 5.5.
        with self.queue._transaction(write=True) as db:
            db.execute(
                "UPDATE attempts SET model=?, effort='medium' WHERE ticket=?",
                (FABLE, prior["ticket"]),
            )
        survey = [[SONNET, "xhigh"], [FABLE, "medium"], [ASTRA, "high"]]
        self.queue.record_order(order(28, {"survey": survey}))
        self.fail(prior, "failed")
        self.assertEqual(self.queue.claim(), [])

    def test_replacements_do_not_shorten_or_extend_started_routes(self):
        self.queue.record_order(INITIAL)
        self.queue.add([job(name) for name in ("active", "waiting", "three", "single", "latest")])
        active = self.claim("active", 1, OPUS)
        self.fail(self.claim("waiting", 1, OPUS), "queued", "timeout")
        reading = [[OPUS, "xhigh"], [SONNET_55, "xhigh"], [FABLE, "medium"]]
        self.queue.record_order(order(28, {"reading": reading}))
        three = self.claim("three", 1, OPUS)
        self.queue.record_order(order(29, {"reading": [[ASTRA, "max"]]}))
        single = self.claim("single", 1, ASTRA, "max")
        self.queue.record_order(order(30, {"reading": [[ASTRA, "max"], [FABLE, "high"]]}))
        self.queue = Queue(self.root)
        self.fail(single, "failed")
        self.fail(active, "queued", "interrupted")
        self.fail(three, "queued", "invalid")
        for name in ("active", "waiting"):
            self.fail(self.claim(name, 2, ASTRA, "high"), "failed")
        self.fail(self.claim("three", 2, SONNET_55), "queued", "refused")
        self.fail(self.claim("three", 3, FABLE, "medium"), "failed")
        self.fail(self.claim("latest", 1, ASTRA, "max"), "queued")
        self.fail(self.claim("latest", 2, FABLE, "high"), "failed")
        self.assertEqual(self.queue.claim(16), [])

    def test_only_explicit_companions_of_three_roles_use_the_parallel_route(self):
        jobs = [
            job("ordinary", "hypothesis"),
            job("parallel-opus", "synthesis"),
            job("other-parallel-opus-x", "challenge"),
            job("parallel-opus-reading"),
            job("parallel-opus-survey", "survey"),
        ]
        roles = ("hypothesis", "synthesis", "challenge")
        jobs.extend(job("parallel-opus-" + role, role) for role in roles)
        self.queue.add(jobs)
        self.queue.record_order(INITIAL)
        self.fail(self.claim("ordinary", 1, ASTRA), "failed")
        self.claim("parallel-opus", 1, FABLE)
        self.claim("other-parallel-opus-x", 1, FABLE)
        self.claim("parallel-opus-survey", 1, SONNET)
        self.fail(self.claim("parallel-opus-reading", 1, OPUS), "queued")
        self.claim("parallel-opus-reading", 2, ASTRA, "high")
        for role in roles:
            companion = self.claim("parallel-opus-" + role, 1, OPUS)
            self.assertIn(f"Your role is {role}.", companion["spawn"]["message"])
            self.fail(companion, "failed", "refused")
        self.assertCountEqual([r["id"] for r in self.queue.records()], [j["id"] for j in jobs])
        self.assertEqual(self.queue.claim(16), [])

    def test_parallel_and_ordinary_patches_are_independent(self):
        self.queue.record_order(INITIAL)
        self.queue.record_order(order(28, {"hypothesis": [[SONNET, "xhigh"]]}))
        keys = ("plain", "parallel-opus-a", "parallel-opus-b")
        self.queue.add([job(key, "hypothesis") for key in keys])
        first = self.claim("parallel-opus-a", 1, OPUS)
        self.queue.record_order(order(29, {"parallel-opus": [[OPUS, "xhigh"], [ASTRA, "high"]]}))
        self.fail(first, "failed")
        self.fail(self.claim("parallel-opus-b", 1, OPUS), "queued")
        self.fail(self.claim("parallel-opus-b", 2, ASTRA, "high"), "failed")
        self.fail(self.claim("plain", 1, SONNET), "failed")
        self.assertEqual(self.queue.status()["counts"], {"failed": 3})

    def test_order_change_preserves_access_wait_and_original_route_after_grant(self):
        self.queue.record_order(INITIAL)
        self.queue.add([job("access")])
        opus = self.claim("access", 1, OPUS)
        self.queue.await_data_access(opus["ticket"], dataset_id="source", request_id="ask")
        self.queue.record_order(order(28, {"reading": [[SONNET, "xhigh"], [ASTRA, "high"]]}))
        self.assertEqual(self.queue.claim(), [])
        self.assertEqual(self.queue.status()["counts"], {"blocked": 1})
        self.queue = Queue(self.root)
        self.assertEqual(self.queue.resolve_data_access("ask", "source", "granted")["changed"], ["access"])
        resumed = self.claim("access", 2, OPUS)
        self.assertNotEqual(resumed["ticket"], opus["ticket"])
        status = self.queue.status()
        self.assertEqual(status["pending_data_access"], [])
        self.assertEqual(status["failures"], [])
        wait, = status["access_waits"]
        self.assertEqual((wait["ticket"], wait["number"], wait["model"], wait["outcome"]),
                         (opus["ticket"], 1, OPUS, "user_data_request"))
        access = wait["data_access"]
        self.assertEqual((access["request_id"], access["dataset_id"], access["decision"]),
                         ("ask", "source", "granted"))
        self.assertIsNotNone(access["decided_at"])
        self.fail(resumed, "queued", "refused")
        self.claim("access", 3, ASTRA, "high")
        self.assertEqual([a["ticket"] for a in self.queue.status()["failures"]], [resumed["ticket"]])

    def test_v6_order_complete_standalone_and_after_v5(self):
        self.assertEqual(V6["id"], "user-20261228-0109")
        self.assertEqual(V6["effective_kst"], "2026-12-28T01:09:00+09:00")
        expected = dict(V5["routes"])
        expected.update(
            direction=[[ASTRA, "xhigh"]],
            methods=[[ASTRA, "xhigh"]],
            data_discovery=[[SONNET, "xhigh"], [SONNET_55, "xhigh"], [ASTRA, "medium"]],
            data_integration=[[OPUS, "xhigh"], [ASTRA, "high"]],
            empirical_analysis=[[OPUS, "xhigh"], [ASTRA, "high"]],
            benchmark=[[OPUS, "xhigh"], [ASTRA, "high"]],
            modeling=[[ASTRA, "xhigh"]],
        )
        expected["parallel-fable"] = [[FABLE, "high"]]
        self.assertEqual(V6["routes"], expected)
        self.assertEqual(set(expected), set(ROLES) | {"parallel-opus", "parallel-fable"})
        for install_prior in (False, True):
            with self.subTest(v5=install_prior), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp) / "research" / PROJECT
                initialize(root, "1" * 40)
                queue = Queue(root)
                if install_prior:
                    queue.record_order(V5)
                self.assertTrue(queue.record_order(V6)["changed"])
                self.assertFalse(Queue(root).record_order(V6)["changed"])
                if install_prior:
                    self.assertFalse(queue.record_order(V5)["changed"])
                effective = queue.orders()
                self.assertEqual(effective["history"], [V5, V6] if install_prior else [V6])
                self.assertEqual(effective["effective_routes"], expected)
                pair = [[ASTRA, "xhigh"], [OPUS, "xhigh"]]
                triple = [*pair, [FABLE, "high"]]
                self.assertEqual(effective["effective_groups"], {
                    "direction": pair, "methods": pair, "hypothesis": triple,
                    "synthesis": triple, "challenge": triple,
                })

    def test_v5_only_replay_keeps_manual_pairs_and_original_pending_routes(self):
        self.queue.record_order(V5)
        self.assertNotIn("effective_groups", self.queue.orders())
        self.queue.add([
            job("base", "hypothesis"), job("parallel-opus-base", "hypothesis"),
            job("live", "methods"), job("pending", "direction"),
            job("parallel-opus-legacy", "direction"), job("new", "direction"),
        ])
        with self.assertRaisesRegex(ValueError, "order"):
            self.queue.claim_group("base")
        base = self.claim("base", 1, ASTRA)
        companion = self.claim("parallel-opus-base", 1, OPUS)
        active = self.claim("live", 1, OPUS)
        self.fail(self.claim("pending", 1, SONNET), "queued")
        prefixed = self.claim("parallel-opus-legacy", 1, SONNET)
        before = self.queue.status()
        self.queue.record_order(V6)
        self.assertEqual(Queue(self.root).status(), before)
        for issued in (base, companion):
            self.fail(issued, "failed")
        self.fail(active, "queued")
        self.fail(prefixed, "queued")
        self.fail(self.claim("live", 2, ASTRA, "high"), "failed")
        self.assertEqual(self.queue.claim_group("pending"), [])
        for name in ("pending", "parallel-opus-legacy"):
            self.fail(self.claim(name, 2, SONNET_55), "queued")
            self.fail(self.claim(name, 3, ASTRA, "medium"), "failed")
        self.assertEqual(self.queue.claim(16), [])
        self.assertEqual(len(self.queue.claim_group("new")), 2)

    def test_unpatched_group_role_started_before_v6_stays_on_its_legacy_route(self):
        self.queue.add([job("pre", "synthesis"), job("next", "synthesis")])
        first = self.claim("pre", 1, FABLE)
        self.queue.record_order(V6)
        self.fail(first, "queued")
        self.fail(self.claim("pre", 2, ASTRA), "failed")
        self.assertEqual(self.queue.claim_group("pre"), [])
        self.assertEqual(len(self.queue.claim_group("next")), 3)

    def test_no_missing_duplicate_or_fallback_parallel_assignments(self):
        for missing in ("parallel-opus", "parallel-fable", "methods", "synthesis"):
            short = {k: v for k, v in V6["routes"].items() if k != missing}
            with self.subTest(missing=missing), self.assertRaisesRegex(ValueError, "parallel"):
                self.queue.record_order(dict(V6, routes=short))
        self.queue.record_order(V6)
        before = self.queue.orders()
        for role in ("parallel-opus", "parallel-fable", "hypothesis", "methods", "direction"):
            for steps in ([*V6["routes"][role], [SONNET, "xhigh"]],
                          [[ASTRA if role.startswith("parallel-") else OPUS, "xhigh"]]):
                with self.subTest(role=role, steps=steps), self.assertRaisesRegex(ValueError, "parallel"):
                    self.queue.record_order(dict(id="change", effective_kst="2026-12-28T02:00:00+09:00",
                                                 routes={role: steps}))
        self.assertEqual(self.queue.orders(), before)

    def test_v6_single_routes_end_after_declared_attempts(self):
        self.queue.record_order(V6)
        groups = self.queue.orders()["effective_groups"]
        for role, steps in V6["routes"].items():
            if role in groups or role.startswith("parallel-"):
                continue
            with self.subTest(role=role):
                self.queue.add([job(role, role)])
                for number, (model, effort) in enumerate(steps, 1):
                    expected = "queued" if number < len(steps) else "failed"
                    self.fail(self.claim(role, number, model, effort), expected, cause="refused")
                self.assertEqual(self.queue.claim(job_id=role), [])
