"""Offline examples. Run from the fork with
PYTHONPATH=src python -B -m unittest discover -s tests -p test_ag2_evidence.py
"""

import hashlib
import json
import os
import tempfile
import unittest
from copy import deepcopy
from pathlib import Path

from ag2_research import policy
from ag2_research.evidence import TRACKS, validate_candidate

# The comparison, external check and control are chosen before opening the test pool.
CASES = {
    "discovery": ("discovery_result", "new_cohort", "matched-null"),
    "model": ("strong_controls", "model_gain", "frozen-ensemble"),
    "method": ("prior_comparison", "method_superiority", "prior-pipeline"),
    "interpretation": ("alternative_contrast", "external_evidence", "sampling-bias"),
    "resource": ("incremental_utility", "independent_downstream_use", "existing-catalog"),
}


class EvidenceTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name) / "data"
        (self.root / "files").mkdir(parents=True)

        def artifact(key, kind, source, **extra):
            path = f"files/{key}.txt"
            content = f"Offline fixture for {key}\n".encode()
            (self.root / path).write_bytes(content)
            return dict(
                id=key,
                kind=kind,
                source=source,
                path=path,
                sha256=hashlib.sha256(content).hexdigest(),
                locator="row 1",
                **extra,
            )

        self.artifact = artifact
        # An original, untagged snapshot. Keep the old schema and scoring examples.
        self.record = dict(
            id="finding-1",
            claim="The association is positive in both cohorts.",
            ncbi_checked=True,
            limitations=["Only two cohorts were assessed."],
            evidence=[
                artifact("first", "observation", "GSE100001", cohort="cohort-A", result="positive"),
                artifact(
                    "second",
                    "independent_replication",
                    "PRJNA100002",
                    cohort="cohort-B",
                    result="positive",
                ),
                artifact("paper", "prior", "10.1234/example.3"),
                artifact(
                    "prediction", "model_prediction", "https://example.org/runs/4", origin="ag2_api"
                ),
                artifact("audit", "review", "https://example.org/reviews/5"),
            ],
            checks=dict(
                close_prior="paper",
                novel_difference="first",
                biological_importance="first",
                new_cohort="second",
                controls="first",
                falsification="second",
                ag2_gain="first",
                generalization="second",
                holdout="first",
                leakage="first",
                selection="first",
                multiplicity="first",
                independent_review="audit",
            ),
        )

    def assess(self):
        return validate_candidate(self.record, self.root)

    def candidate(self, track):
        contrast, external, comparator = CASES[track]
        record = deepcopy(self.record)
        record.update(
            id=f"{track}-1",
            track=track,
            claim={
                "discovery": "The association replicates against matched controls.",
                "model": "The candidate lowers held-out error versus the frozen ensemble.",
                "method": "The new procedure improves accuracy at equal compute cost.",
                "interpretation": "Sampling bias alone cannot explain the measured contrast.",
                "resource": "Adding the catalog improves independent retrieval accuracy.",
            }[track],
            limitations=["Only two independent pools were studied."],
        )
        first, second = record["evidence"][:2]
        first.update(comparator=comparator, ag2_prediction="prediction")
        second.update(comparator=comparator)
        record["evidence"].append(
            self.artifact(
                "plan",
                "preregistration",
                "https://example.org/plans/1",
                track=track,
                cohort=second["cohort"],
                comparator=comparator,
            )
        )
        record["checks"] = {
            "close_prior": "paper",
            "novel_difference": "first",
            "impact": "first",
            contrast: "first",
            external: "second",
            "controls": "first",
            "falsification": "second",
            "ag2_contribution": "first",
            "generalization": "second",
            "holdout": "plan",
            "leakage": "first",
            "selection": "first",
            "multiplicity": "first",
            "independent_review": "audit",
        }
        return record

    def test_rubric_determinism_and_json(self):
        before = deepcopy(self.record)
        summary = self.assess()
        self.assertEqual(self.record, before)
        self.assertEqual(
            summary["breakdown"],
            {
                "novelty": 25,
                "biological_importance": 20,
                "replication": 20,
                "alternative_explanations": 15,
                "ag2_value": 10,
                "generalization": 10,
            },
        )
        self.assertIs(type(summary["score"]), float)
        self.assertEqual(summary["score"], 100.0)
        self.assertIs(summary["eligible"], True)
        self.assertEqual(summary["reasons"], [])
        self.assertEqual(json.loads(json.dumps(summary)), summary)
        self.record["evidence"].reverse()
        self.record["checks"] = dict(reversed(self.record["checks"].items()))
        self.assertEqual(self.assess(), summary)

    def test_promotion_requires_review_linked_to_this_claim(self):
        from ag2_research.policy import PROJECT
        from ag2_research.queue import Queue, initialize

        candidate = self.candidate("method")
        root = self.root.parent / "research" / PROJECT
        initialize(root, "0" * 40)
        (self.root / "files").rename(root / "files")
        queue = Queue(root)
        queue.add(
            [
                {
                    "id": job,
                    "role": role,
                    "track": candidate["track"],
                    "heads": ["ATAC"],
                    "question": "test",
                }
                for job, role in (("review", "verification"), ("final", "synthesis"))
            ]
        )
        review, final = queue.claim(2)
        for item in (review, final):
            queue.bind(item["ticket"], "mock-" + item["id"])
            folder = Path(item["directory"])
            (folder / "report.md").write_bytes((root / "files/audit.txt").read_bytes())
        result = {"summary": "test", "sources": ["mock table 1"]}
        (Path(review["directory"]) / "result.json").write_text(
            json.dumps(
                {**result, "verified_candidate_id": candidate["id"], "disposition": "report"}
            )
        )
        submission = Path(final["directory"]) / "result.json"

        def submit(record):
            submission.write_text(
                json.dumps({**result, "disposition": "candidate", "candidate": record})
            )
            return queue.complete(final["ticket"])

        # The same untagged record still replays at 100, but cannot be newly submitted.
        self.assertEqual(validate_candidate(self.record, root)["score"], 100.0)
        with self.assertRaisesRegex(ValueError, "track"):
            submit(self.record)
        with self.assertRaisesRegex(ValueError, "track"):
            submit({**candidate, "track": "discovery"})
        with self.assertRaisesRegex(ValueError, "verification report"):
            submit(candidate)
        queue.complete(review["ticket"])
        with self.assertRaisesRegex(ValueError, "verification report"):
            submit({**candidate, "id": "different"})
        self.assertTrue(submit(candidate)["evaluation"]["eligible"])

    def test_all_tracks_have_the_same_rubric_and_threshold(self):
        self.assertIs(TRACKS, policy.TRACKS)
        self.assertEqual(TRACKS, tuple(CASES))
        for track in TRACKS:
            with self.subTest(track=track):
                record = self.candidate(track)
                before = deepcopy(record)
                grade = validate_candidate(record, self.root)
                self.assertEqual(record, before)
                self.assertEqual(
                    grade["breakdown"],
                    dict(
                        originality=25,
                        impact=20,
                        independent_validation=20,
                        competing_explanations=15,
                        ag2_contribution=10,
                        generalization=10,
                    ),
                )
                self.assertEqual(grade["score"], 100.0)
                self.assertTrue(grade["eligible"], grade["reasons"])
                record["evidence"].reverse()
                self.assertEqual(validate_candidate(record, self.root), grade)
                del record["checks"]["impact"]
                grade = validate_candidate(record, self.root)
                self.assertEqual(grade["score"], 80.0)
                self.assertTrue(grade["eligible"], grade["reasons"])
                del record["checks"]["generalization"]
                grade = validate_candidate(record, self.root)
                self.assertEqual(grade["score"], 70.0)
                self.assertFalse(grade["eligible"])
                self.assertEqual(grade["reasons"], ["score below 80"])

    def test_common_and_type_specific_checks_are_mandatory(self):
        for track, (contrast, external, _) in CASES.items():
            record = self.candidate(track)
            for gate, score in {
                "close_prior": 90,
                "novel_difference": 85,
                "controls": 90,
                "falsification": 95,
                "ag2_contribution": 90,
                "independent_review": 100,
                "holdout": 100,
                "selection": 100,
                "multiplicity": 100,
                "leakage": 100,
                contrast: 70,
                external: 70,
            }.items():
                with self.subTest(track=track, gate=gate):
                    ref = record["checks"].pop(gate)
                    grade = validate_candidate(record, self.root)
                    self.assertEqual(grade["score"], score)
                    self.assertFalse(grade["eligible"])
                    self.assertIn(f"unmet: {gate}", grade["reasons"])
                    record["checks"][gate] = ref

    def test_only_omission_replays_the_old_schema(self):
        for track in (None, "", "legacy", "Discovery", "discovery ", False, []):
            with self.subTest(track=track), self.assertRaisesRegex(ValueError, "track"):
                validate_candidate({**self.record, "track": track}, self.root)
        for track in TRACKS:
            with self.subTest(track=track):
                with self.assertRaises(ValueError):
                    validate_candidate({**self.record, "track": track}, self.root)
                record = self.candidate(track)
                del record["track"]
                with self.assertRaises(ValueError):
                    validate_candidate(record, self.root)
        # Before tracks, a documented difference was scored but optional.
        del self.record["checks"]["novel_difference"]
        self.assertEqual(self.assess()["score"], 85.0)
        self.assertTrue(self.assess()["eligible"])

    def test_relabeling_cannot_reuse_another_tracks_evidence(self):
        for track in TRACKS:
            record = self.candidate(track)
            for other in TRACKS:
                if other == track:
                    continue
                with self.subTest(track=track, other=other):
                    relabeled = {**record, "track": other}
                    with self.assertRaisesRegex(ValueError, "unexpected field or check"):
                        validate_candidate(relabeled, self.root)
                    # Even renaming both checks cannot change the registered track.
                    relabeled["checks"] = self.candidate(other)["checks"]
                    with self.assertRaisesRegex(ValueError, "preregistered track"):
                        validate_candidate(relabeled, self.root)

    def test_only_true_gains_support_performance_claims(self):
        for track in TRACKS:
            for result in ("measured_null", "negative", "unknown"):
                with self.subTest(track=track, result=result):
                    record = self.candidate(track)
                    first, second = record["evidence"][:2]
                    first["result"] = second["result"] = result
                    grade = validate_candidate(record, self.root)
                    valid = track in ("discovery", "interpretation") and result != "unknown"
                    self.assertEqual(grade["eligible"], valid)
                    points = grade["breakdown"]
                    self.assertEqual(points["independent_validation"], 20 if valid else 0)
                    self.assertEqual(points["generalization"], 10 if valid else 0)

    def test_checks_require_the_right_evidence_kind(self):
        for track, (contrast, external, _) in CASES.items():
            record = self.candidate(track)
            for name, ref in (
                (contrast, "second"),
                (external, "first"),
                ("holdout", "first"),
                ("controls", "paper"),
                ("independent_review", "plan"),
                ("generalization", "first"),
                ("ag2_contribution", "prediction"),
                ("impact", "prediction"),
                ("novel_difference", "paper"),
                ("falsification", "prediction"),
                ("controls", "missing"),
                ("controls", True),
            ):
                checks = {**record["checks"], name: ref}
                with self.subTest(track=track, name=name, ref=ref), self.assertRaises(ValueError):
                    validate_candidate({**record, "checks": checks}, self.root)

    def test_holdout_and_comparisons_must_match_the_preregistration(self):
        for index, changes, gate in (
            (0, {"comparator": "unknown"}, "controls"),
            (0, {"comparator": "weak-baseline"}, "strong_controls"),
            (1, {"comparator": "weak-baseline"}, "model_gain"),
            (-1, {"cohort": "other-pool"}, "holdout"),
            (-1, {"cohort": "unknown"}, "holdout"),
        ):
            with self.subTest(index=index, changes=changes):
                record = self.candidate("model")
                record["evidence"][index].update(changes)
                grade = validate_candidate(record, self.root)
                self.assertFalse(grade["eligible"])
                self.assertIn(f"unmet: {gate}", grade["reasons"])
                self.assertEqual(grade["breakdown"]["independent_validation"], 0)
        record = self.candidate("model")
        del record["evidence"][0]["comparator"]
        self.assertIn("unmet: controls", validate_candidate(record, self.root)["reasons"])
        for key in ("track", "cohort", "comparator"):
            record = self.candidate("model")
            del record["evidence"][-1][key]
            with self.subTest(missing=key), self.assertRaisesRegex(ValueError, "missing field"):
                validate_candidate(record, self.root)

    def test_registration_and_review_require_separate_artifacts(self):
        for index, gate in ((-1, "holdout"), (-2, "independent_review")):
            record = self.candidate("resource")
            first = record["evidence"][0]
            record["evidence"][index].update(path=first["path"], sha256=first["sha256"])
            grade = validate_candidate(record, self.root)
            self.assertFalse(grade["eligible"])
            self.assertIn(f"unmet: {gate}", grade["reasons"])

    def test_external_results_exclude_training_splits_and_conflicting_evidence(self):
        for track, (_, external, _) in CASES.items():
            record = self.candidate(track)
            first, second = record["evidence"][:2]
            train = self.artifact(
                "train", "observation", "GSE100003", cohort="pool-C", result="unknown",
                training=True,
            )
            record["evidence"].append(train)
            self.assertTrue(validate_candidate(record, self.root)["eligible"])
            for change in (
                dict(cohort="unknown"),
                dict(cohort="COHORT-A"),
                dict(cohort="POOL-c"),
                dict(source="https://www.ncbi.nlm.nih.gov/geo/query/acc.cgi?acc=GSE100003"),
                dict(source=first["source"]),
                dict(path=first["path"], sha256=first["sha256"]),
                dict(result="unknown"),
                dict(result="negative"),
            ):
                with self.subTest(track=track, change=change):
                    changed = deepcopy(record)
                    changed["evidence"][1].update(change)
                    grade = validate_candidate(changed, self.root)
                    self.assertFalse(grade["eligible"])
                    self.assertIn(f"unmet: {external}", grade["reasons"])
                    self.assertEqual(grade["breakdown"]["independent_validation"], 0)
                    self.assertEqual(grade["breakdown"]["generalization"], 0)
            conflict = dict(second, id="conflict", result="negative", locator="row 2")
            record["evidence"].append(conflict)
            self.assertIn(f"unmet: {external}", validate_candidate(record, self.root)["reasons"])

    def test_ag2_contribution_needs_a_link_to_actual_ag2_evidence(self):
        record = self.candidate("interpretation")
        first, second, _, prediction = record["evidence"][:4]
        # A measured null can refute the competing explanation. AG2 need not win.
        record["claim"] = "The predicted difference was absent in both measured pools."
        first["result"] = second["result"] = "measured_null"
        for origin in ("ag2_api", "ag2_atlas"):
            prediction["origin"] = origin
            grade = validate_candidate(record, self.root)
            self.assertTrue(grade["eligible"])
            self.assertEqual(grade["breakdown"]["ag2_contribution"], 10)
        record["evidence"].append(
            self.artifact("other", "model_prediction", "https://example.org/run/2", origin="other")
        )
        for ref in ("other", None):
            with self.subTest(ref=ref):
                if ref is None:
                    del first["ag2_prediction"]
                else:
                    first["ag2_prediction"] = ref
                grade = validate_candidate(record, self.root)
                self.assertEqual(grade["breakdown"]["ag2_contribution"], 0)
                self.assertEqual(grade["score"], 90.0)
                self.assertFalse(grade["eligible"])
                self.assertIn("unmet: ag2_contribution", grade["reasons"])
        for ref in ("missing", "first", "paper"):
            first["ag2_prediction"] = ref
            with self.subTest(ref=ref), self.assertRaisesRegex(ValueError, "ag2_prediction"):
                validate_candidate(record, self.root)

    def test_predictions_cannot_be_repackaged_for_training_or_measurement(self):
        record = self.candidate("model")
        prediction = record["evidence"][3]
        copied = "files/copied.txt"
        (self.root / copied).write_bytes((self.root / prediction["path"]).read_bytes())
        for origin in ("ag2_api", "ag2_atlas", "other"):
            prediction["origin"] = origin
            for changes in (dict(training=True), dict(result="positive"), dict(cohort="pool-Z")):
                changed = deepcopy(record)
                changed["evidence"][3].update(changes)
                with self.subTest(origin=origin, changes=changes), self.assertRaises(ValueError):
                    validate_candidate(changed, self.root)
            for kind, training in (
                ("observation", True),
                ("observation", False),
                ("independent_replication", False),
            ):
                alias = self.artifact(
                    "alias", kind, "GSE100004", cohort="pool-Z", result="positive",
                    training=training,
                )
                for changes in (
                    dict(path=copied, sha256=prediction["sha256"]),
                    dict(source="https://EXAMPLE.org/runs/4/?split=2"),
                ):
                    changed = deepcopy(record)
                    changed["evidence"].append({**alias, **changes})
                    with self.subTest(origin=origin, kind=kind, training=training, changes=changes):
                        with self.assertRaisesRegex(ValueError, "prediction reused"):
                            validate_candidate(changed, self.root)

    def test_new_records_require_verified_bytes_and_nontraining_checks(self):
        record = self.candidate("method")
        train = self.artifact(
            "train", "observation", "GSE100003", cohort="pool-C", result="positive", training=True
        )
        record["evidence"].append(train)
        record["checks"]["controls"] = "train"
        with self.assertRaisesRegex(ValueError, "training data"):
            validate_candidate(record, self.root)
        record["checks"]["controls"] = "first"
        duplicate = dict(train, id="copy", training=False)
        record["evidence"].append(duplicate)
        with self.assertRaisesRegex(ValueError, "training file"):
            validate_candidate(record, self.root)
        record["evidence"].pop()
        for index, row in enumerate(record["evidence"]):
            with self.subTest(kind=row["kind"]):
                changed = deepcopy(record)
                changed["evidence"][index]["sha256"] = "0" * 64
                with self.assertRaisesRegex(ValueError, "sha256 mismatch"):
                    validate_candidate(changed, self.root)

    def test_minimal_exploratory_record(self):
        del self.record["checks"]
        self.record["evidence"] = self.record["evidence"][:1]
        self.record["evidence"][0]["result"] = "unknown"
        summary = self.assess()
        self.assertEqual(summary["score"], 0.0)
        self.assertIs(summary["eligible"], False)
        self.assertIn("unmet: new_cohort", summary["reasons"])

    def test_threshold_inclusive(self):
        del self.record["checks"]["biological_importance"]
        self.assertEqual(self.assess()["score"], 80.0)
        self.assertTrue(self.assess()["eligible"])
        del self.record["checks"]["generalization"]
        self.assertEqual(self.assess()["score"], 70.0)
        self.assertEqual(self.assess()["reasons"], ["score below 80"])

    def test_every_gate_is_required(self):
        for gate in (
            "close_prior",
            "controls",
            "holdout",
            "leakage",
            "selection",
            "multiplicity",
            "falsification",
            "new_cohort",
            "independent_review",
        ):
            with self.subTest(gate=gate):
                ref = self.record["checks"].pop(gate)
                summary = self.assess()
                self.assertFalse(summary["eligible"])
                self.assertIn(f"unmet: {gate}", summary["reasons"])
                if gate == "independent_review":
                    self.assertEqual(summary["score"], 100.0)
                self.record["checks"][gate] = ref

    def test_reused_file_cannot_establish_review(self):
        first, *_, audit = self.record["evidence"]
        audit.update(path=first["path"], sha256=first["sha256"])
        self.assertIn("unmet: independent_review", self.assess()["reasons"])

    def test_unknown_is_not_a_null_or_replication(self):
        first, second = self.record["evidence"][:2]
        self.record["claim"] = "Both cohorts reported a measured null."
        first["result"] = second["result"] = "measured_null"
        self.assertTrue(self.assess()["eligible"])
        for result in ("unknown", "negative", "positive"):
            with self.subTest(result=result):
                second["result"] = result
                self.assertEqual(self.assess()["breakdown"]["replication"], 0)
                self.assertFalse(self.assess()["eligible"])
        first["result"] = second["result"] = "unknown"
        self.assertEqual(self.assess()["score"], 10.0)

    def test_split_aliases_and_copied_file(self):
        first, second = self.record["evidence"][:2]
        original = second.copy()
        (self.root / "copy.txt").write_bytes((self.root / first["path"]).read_bytes())
        for change in (
            dict(cohort="COHORT-a"),
            dict(source="https://www.ncbi.nlm.nih.gov/geo/query/acc.cgi?acc=GSE100001"),
            dict(source="gse100001"),
            dict(path="copy.txt", sha256=first["sha256"]),
        ):
            with self.subTest(change=change):
                second.update(original | change)
                summary = self.assess()
                self.assertEqual(summary["breakdown"]["replication"], 0)
                self.assertEqual(summary["breakdown"]["generalization"], 0)
                self.assertFalse(summary["eligible"])

    def test_doi_and_url_aliases(self):
        first, second = self.record["evidence"][:2]
        for source, alias in (
            ("10.1234/Study", "https://doi.org/10.1234/study#table-1"),
            ("https://example.org/1", "https://EXAMPLE.org/1/?split=2"),
        ):
            with self.subTest(source=source):
                first["source"], second["source"] = source, alias
                self.assertIn("unmet: new_cohort", self.assess()["reasons"])

    def test_cannot_select_only_concordant_replications(self):
        second = self.record["evidence"][1]
        self.record["evidence"].append(
            dict(second, id="another", locator="row 2", result="negative")
        )
        self.assertIn("unmet: new_cohort", self.assess()["reasons"])

    def test_training_cohort_is_also_excluded(self):
        first, second = self.record["evidence"][:2]
        train = dict(first, id="train", training=True, cohort=second["cohort"])
        self.record["evidence"].append(train)
        self.assertIn("unmet: new_cohort", self.assess()["reasons"])

    def test_unknown_cohort_cannot_establish_independence(self):
        for item in self.record["evidence"][:2]:
            with self.subTest(kind=item["kind"]):
                original = item["cohort"]
                item["cohort"] = "unknown"
                self.assertIn("unmet: new_cohort", self.assess()["reasons"])
                item["cohort"] = original

    def test_training_and_predictions_cannot_substitute_for_observations(self):
        first, _, _, prediction, _ = self.record["evidence"]
        for origin in ("ag2_api", "ag2_atlas"):
            with self.subTest(origin=origin):
                prediction.update(origin=origin, training=True)
                with self.assertRaisesRegex(ValueError, "training"):
                    self.assess()
                prediction["training"] = False
                self.assertEqual(self.assess()["breakdown"]["ag2_value"], 10)
        prediction["origin"] = "other"
        self.assertEqual(self.assess()["breakdown"]["ag2_value"], 0)
        prediction["origin"] = "ag2_api"
        self.record["checks"]["ag2_gain"] = "prediction"
        with self.assertRaises(ValueError):
            self.assess()
        self.record["checks"]["ag2_gain"] = "first"
        first["training"] = True
        with self.assertRaisesRegex(ValueError, "training"):
            self.assess()
        first.update(path=prediction["path"], sha256=prediction["sha256"])
        with self.assertRaisesRegex(ValueError, "AG2 output"):
            self.assess()
        first["training"] = False
        with self.assertRaisesRegex(ValueError, "AG2 output"):
            self.assess()

    def test_reject_untyped_or_untraceable_data(self):
        for field, invalid in {
            "id": ["", "bad id", 1],
            "claim": [None, "  ", "a\x00b"],
            "ncbi_checked": [1, "true", False],
            "limitations": [[], "", [" "]],
            "evidence": [[], {}, [None]],
            "checks": [
                [],
                {"controls": True},
                {"controls": "missing"},
                {"new_cohort": "first"},
                {"close_prior": "first"},
                {"independent_review": "paper"},
            ],
            "llm_score": [100],
            "eligible": [True],
        }.items():
            for value in invalid:
                with self.subTest(field=field, value=value), self.assertRaises(ValueError):
                    validate_candidate({**self.record, field: value}, self.root)
        first = self.record["evidence"][0]
        for key in list(first):
            value = first.pop(key)
            with self.subTest(missing=key), self.assertRaises(ValueError):
                self.assess()
            first[key] = value
        for field, invalid in {
            "id": ["second"],
            "kind": [[], "guess"],
            "locator": [" "],
            "source": [
                "text",
                "file:///tmp/data",
                "https://user:pass@example.org/data",
                "https://[",
                "http://example.org/data",
                "10.fake/doi",
            ],
            "sha256": ["bad", "0" * 64],
            "training": [1, "false"],
            "result": ["null", None, False],
            "cohort": ["", {}],
        }.items():
            for value in invalid:
                with self.subTest(field=field, value=value), self.assertRaises(ValueError):
                    record = deepcopy(self.record)
                    record["evidence"][0][field] = value
                    validate_candidate(record, self.root)

    def test_reject_tampering(self):
        first = self.record["evidence"][0]
        self.assess()
        (self.root / first["path"]).write_bytes(b"changed")
        with self.assertRaisesRegex(ValueError, "sha256 mismatch"):
            self.assess()

    def test_unsafe_paths_and_nonregular_files(self):
        first = self.record["evidence"][0]
        outside = self.root.parent / "outside.txt"
        outside.write_bytes((self.root / first["path"]).read_bytes())
        (self.root / "link").symlink_to(outside)
        (self.root / "parent").symlink_to(self.root.parent, target_is_directory=True)
        os.mkfifo(self.root / "pipe")
        for path in (
            "../outside.txt",
            str(outside),
            "link",
            "parent/outside.txt",
            "files/../files/first.txt",
            "files//first.txt",
            "./files/first.txt",
            "files\\first.txt",
            "C:/data",
            "files",
            "pipe",
            "missing",
            "x\x00",
        ):
            with self.subTest(path=path), self.assertRaises(ValueError):
                first["path"] = path
                self.assess()


if __name__ == "__main__":
    unittest.main()
