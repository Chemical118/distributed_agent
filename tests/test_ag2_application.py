"""Synthetic, offline application decisions."""

import unittest

from ag2_research.application import plan_application


def routine(**changes):
    return {
        "procedure": "data_request",
        "free": True,
        "academic": True,
        "noncommercial": True,
        "minimum_fields_verified": True,
        "service_allows": True,
        "scope_checked": True,
        "receipt": "not_submitted",
        "human": "none",
        "outage": False,
        **changes,
    }


class ApplicationTests(unittest.TestCase):
    def test_routine_procedures(self):
        for procedure in ("registration", "data_request"):
            facts = routine(procedure=procedure)
            self.assertEqual(plan_application(facts), {"action": "submit_application"})
            self.assertEqual(facts, routine(procedure=procedure))

    def test_prior_or_uncertain_receipt_prevents_reapplication(self):
        for receipt in ("submitted", "unknown"):
            for changes in ({}, {"outage": True}):
                facts = routine(receipt=receipt, **changes)
                self.assertEqual(plan_application(facts), {"action": "check_status"})

    def test_receipt_check_can_itself_need_interactive_verification(self):
        for receipt in ("submitted", "unknown"):
            self.assertEqual(plan_application(routine(receipt=receipt, human="captcha")),
                             {"action": "human_required", "kind": "captcha"})

    def test_policy_and_minimum_fields(self):
        for key in ("free", "academic", "noncommercial", "service_allows", "scope_checked"):
            with self.subTest(key=key):
                self.assertEqual(
                    plan_application(routine(**{key: False})),
                    {"action": "human_required", "kind": "decision"},
                )
        self.assertEqual(
            plan_application(routine(minimum_fields_verified=False)),
            {"action": "human_required", "kind": "missing_info"},
        )

    def test_human_steps_and_technical_outage(self):
        self.assertEqual(plan_application(routine(outage=True)), {"action": "retry_later"})
        for kind in (
            "captcha", "mfa", "login", "email", "signature", "institution",
            "consent", "missing_info", "decision",
        ):
            for outage in (False, True):
                with self.subTest(kind=kind, outage=outage):
                    self.assertEqual(
                        plan_application(routine(human=kind, outage=outage)),
                        {"action": "human_required", "kind": kind},
                    )

    def test_exact_fields_and_strict_types_even_for_status_checks(self):
        for invalid in (None, [], {}, routine(extra="unused"), routine(receipt="unknown", extra=1)):
            with self.assertRaises(ValueError):
                plan_application(invalid)
        for key, value in routine().items():
            missing = routine()
            del missing[key]
            with self.subTest(key=key), self.assertRaises(ValueError):
                plan_application(missing)
            invalid = (0, 1, "true", "false") if type(value) is bool else (True, "unlisted")
            for bad in (*invalid, None, [], {}):
                with self.subTest(key=key, bad=bad), self.assertRaises(ValueError) as error:
                    plan_application(routine(**{key: bad}))
                self.assertNotIn("unlisted", str(error.exception))
