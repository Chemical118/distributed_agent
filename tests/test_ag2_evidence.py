"""Offline examples. Run from the fork with
PYTHONPATH=src python3.11 -m unittest discover -s tests -p test_ag2_evidence.py
"""

import hashlib
import json
import os
import tempfile
import unittest
from copy import deepcopy
from pathlib import Path

from ag2_research.evidence import validate_candidate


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

        root = self.root.parent / "research" / PROJECT
        initialize(root, "0" * 40)
        (self.root / "files").rename(root / "files")
        queue = Queue(root)
        queue.add(
            [
                {"id": job, "role": role, "heads": ["ATAC"], "question": "test"}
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
                {**result, "verified_candidate_id": self.record["id"], "disposition": "report"}
            )
        )
        submission = Path(final["directory"]) / "result.json"

        def submit():
            submission.write_text(
                json.dumps({**result, "disposition": "candidate", "candidate": self.record})
            )
            return queue.complete(final["ticket"])

        with self.assertRaisesRegex(ValueError, "verification report"):
            submit()
        queue.complete(review["ticket"])
        original = self.record["id"]
        self.record["id"] = "different"
        with self.assertRaisesRegex(ValueError, "verification report"):
            submit()
        self.record["id"] = original
        self.assertTrue(submit()["evaluation"]["eligible"])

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
