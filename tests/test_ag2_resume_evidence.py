"""Synthetic audit snapshots and in-memory queue receipts only."""

import csv
import hashlib
import json
import sqlite3
import tempfile
import unittest
from pathlib import Path

from ag2_research.resume_evidence import actual_overrides, review_exclusions


def original(key, **changes):
    return dict(original=key, role="analysis", history="refused", state="failed=1",
                refused_attempts=1, evidence="미해결", reason="private-note") | changes


class ResumeEvidenceTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(dir=Path(__file__).absolute().parent)
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.ledger = self.root / "checkpoints/ag2-ledger"
        self.overrides = self.root / "checkpoints/fallback-override.jsonl"
        self.db = sqlite3.connect(":memory:")
        self.addCleanup(self.db.close)
        self.db.row_factory = sqlite3.Row
        self.receipts = {}

    def attempt(self, key, seq, outcome="refused", *, member_state="failed"):
        rows = self.receipts.setdefault(key, [])
        number = len(rows) + 1
        rows.append(self.db.execute(
            "SELECT ? task, ? seq, ? number, 'old/model' model, 'high' effort, ? outcome, ? ticket",
            (key, seq, number, outcome, f"ticket-{seq}")).fetchone())
        return dict(original=key, member=key, seq=seq, number=number, recorded=outcome,
                    refusal=int(outcome == "refused"), native="-", member_state=member_state)

    def snapshot(self, through, originals, events):
        folder = self.ledger / f"review-{through}-v8"
        folder.mkdir(parents=True, exist_ok=True)
        entries = []
        for name, fields, rows in (
            ("originals.tsv", "original role declared_track history refused_attempts state verified_files "
             "later_declared receipt_links explicit_mentions handed_review evidence basis reason output", originals),
            ("events.tsv", "seq started_kst ended_kst original member number recorded native refusal "
             "member_state judgment source", events),
        ):
            path = folder / name
            with path.open("w", encoding="utf8", newline="") as stream:
                writer = csv.DictWriter(stream, fieldnames=fields.split(), delimiter="\t")
                writer.writeheader()
                writer.writerows(rows)
            entries.append(f"{hashlib.sha256(path.read_bytes()).hexdigest()}  {path.relative_to(self.root)}\n")
        (folder / "manifest.sha256").write_text("".join(entries))
        return folder

    def review(self):
        return review_exclusions(self.root, self.receipts)

    def test_only_v8_covers_prior_refusals_inclusive_of_rowid(self):
        self.attempt("old", 1)
        self.attempt("old", 4, "failed")
        self.attempt("edge", 3)
        self.attempt("later", 2, "invalid")
        self.attempt("later", 5)
        self.assertEqual(self.review(), {})
        for other in ("review-99-v7", "review-other-v8", "review-99-v8.bak"):
            (self.ledger / other).mkdir(parents=True)
        self.assertEqual(self.review(), {})
        self.snapshot(3, [], [])
        self.assertEqual(self.review(), {"old": "review_missing", "edge": "review_missing"})

    def test_ordinary_failures_and_reviewed_hold_match_only_historical_attempts(self):
        events = [self.attempt("stop", 1), self.attempt("retry", 2), self.attempt("retry", 3, "invalid"),
                  self.attempt("hold", 4, member_state="reviewed"), self.attempt("tech", 5, "failed")]
        self.attempt("stop", 7)
        self.snapshot(5, [
            original("stop", reason="해결\t제한", basis="private-note"),
            original("retry", history="technical_review"),
            original("hold", history="pending_review", state="reviewed=1"),
            original("tech", history="technical_review", refused_attempts=0),
        ], reversed(events))
        self.assertEqual(self.review(), {})

    def test_decisions_are_exact_and_a_later_review_cannot_clear_a_veto(self):
        cases = ["해결", "부분 해결", "미상", "보류", "미해결(제한)", "미해결 ", "", "private-note"]
        events = [self.attempt(f"job-{i}", i) for i in range(1, len(cases) + 1)]
        self.snapshot(8, [original(e["original"], evidence=d, basis="미해결", reason="미해결")
                          for e, d in zip(events, cases)], events)
        self.snapshot(9, [original(k) for k in self.receipts], events)
        self.assertEqual(self.review(), dict.fromkeys(self.receipts, "review_disposition"))

    def test_only_single_ordinary_members_with_matching_state_can_pass(self):
        cases = [
            ({"history": "restricted_or_unresolved"}, {}), ({"history": "unknown"}, {}),
            ({"state": "failed=2"}, {}), ({"state": "reviewed=1", "history": "pending_review"}, {}),
            ({}, {"member_state": "done"}), ({}, {"native": "refused"}), ({}, {"member": "peer"}),
        ]
        originals, events = [], []
        for i, (change, event) in enumerate(cases, 1):
            key = f"case-{i}"
            originals.append(original(key, **change))
            events.append(self.attempt(key, i) | event)
        for i, outcome in enumerate(("blocked", "access", "safety", "report", "negative", "unknown"), 10):
            originals.append(original(outcome, refused_attempts=0, history="technical_review"))
            events.append(self.attempt(outcome, i, outcome))
        self.snapshot(20, originals, events)
        self.assertEqual(set(self.review()), set(self.receipts))

    def test_missing_and_inconsistent_rows_are_excluded_by_original(self):
        event = self.attempt("task", 2)
        earlier = self.attempt("other", 1)
        later = self.attempt("other", 3)
        for change in ({"seq": 4}, {"number": 2}, {"recorded": "failed"},
                       {"original": "elsewhere"}, {"member": "elsewhere"}):
            with self.subTest(change=change):
                self.snapshot(4, [original("task"), original("other", refused_attempts=2)],
                              [event | change, earlier, later])
                self.assertEqual(set(self.review()), {"task"})
        self.snapshot(4, [original("task", refused_attempts=2), original("other", refused_attempts=2)],
                      [event, earlier])
        self.assertEqual(set(self.review()), {"task", "other"})

    def test_manifest_pins_both_exact_paths_and_raw_bytes(self):
        event = self.attempt("task", 1)
        for name in ("events.tsv", "originals.tsv"):
            for fault in ("missing", "bytes", "path", "duplicate"):
                with self.subTest(name=name, fault=fault):
                    folder = self.snapshot(1, [original("task")], [event])
                    table, manifest = folder / name, folder / "manifest.sha256"
                    if fault == "missing":
                        table.unlink()
                    elif fault == "bytes":
                        table.write_bytes(table.read_bytes().replace(b"\r\n", b"\n"))
                    elif fault == "path":
                        manifest.write_text(manifest.read_text().replace(f"v8/{name}", f"v8/some/{name}"))
                    else:
                        manifest.write_text(manifest.read_text() * 2)
                    with self.assertRaises(ValueError):
                        self.review()
        manifest.unlink()
        with self.assertRaises(ValueError):
            self.review()

    def test_matching_hash_does_not_authorize_a_malformed_table(self):
        folder = self.snapshot(1, [original("job")], [self.attempt("job", 1)])
        path, manifest = folder / "events.tsv", folder / "manifest.sha256"
        raw, entries = path.read_bytes(), manifest.read_text()
        digest = hashlib.sha256(raw).hexdigest()
        for bad in (raw.replace(b"native", b"recorded"), raw + b"private-short-row\n"):
            path.write_bytes(bad)
            manifest.write_text(entries.replace(digest, hashlib.sha256(bad).hexdigest()))
            with self.assertRaises(ValueError):
                self.review()

    def test_invalid_ids_and_ambiguous_rows_fail_without_private_details(self):
        e = self.attempt("job", 1)
        row = original("job")
        for originals, events in (([row, row], [e]), ([row], [e, e]), ([row], [e | {"member": "../private"}])):
            self.snapshot(1, originals, events)
            with self.assertRaises(ValueError) as caught:
                self.review()
            self.assertNotIn("private", str(caught.exception))

    def test_unlinked_directories_and_files_required_even_for_optional_inputs(self):
        folder = self.snapshot(1, [original("job")], [self.attempt("job", 1)])
        self.overrides.write_text("")
        for path in (folder / "events.tsv", folder / "manifest.sha256", folder, self.ledger,
                     self.overrides, self.root / "checkpoints"):
            target = path.rename(path.with_name("fixture"))
            path.symlink_to(target)
            with self.subTest(path=path.name), self.assertRaises(ValueError):
                (actual_overrides if path == self.overrides else review_exclusions)(self.root, self.receipts)
            path.unlink()
            target.rename(path)
        (folder / "second-name").hardlink_to(folder / "originals.tsv")
        with self.assertRaises(ValueError):
            self.review()

    def override(self, **changes):
        return dict(id="job", ticket="ticket-2", role="analysis", attempt=2, ledger_model="old/model",
                    ledger_effort="high", actual_model="new/model", actual_effort="medium",
                    basis="private-note", t=123) | changes

    def read_models(self, *items):
        self.overrides.parent.mkdir(exist_ok=True)
        self.overrides.write_text("".join(json.dumps(item) + "\n" for item in items))
        return actual_overrides(self.root, self.receipts)

    def test_only_matching_overrides_return_actual_models_by_ticket(self):
        self.attempt("job", 1)
        self.attempt("job", 2)
        self.assertEqual(actual_overrides(self.root, self.receipts), {})
        other = self.override(id="elsewhere", ticket="not-ours", ledger_model="other")
        self.assertEqual(self.read_models(other, {"id": "unrelated"}, self.override()),
                         {"ticket-2": "new/model"})

    def test_any_ambiguous_override_invalidates_the_entire_read(self):
        self.attempt("job", 1)
        self.attempt("job", 2)
        good = self.override(ticket="ticket-1", attempt=1)
        for change in ({"id": "elsewhere"}, {"ticket": "wrong"}, {"attempt": 1}, {"attempt": "2"},
                       {"attempt": 2.0}, {"ledger_model": "different"}, {"ledger_effort": "medium"},
                       {"actual_model": ""}, {"actual_effort": None}, {"t": None}, {"extra": "private-note"}):
            with self.subTest(field=next(iter(change))), self.assertRaises(ValueError) as caught:
                self.read_models(good, self.override(**change))
            self.assertNotIn("private", str(caught.exception))
        with self.assertRaises(ValueError):
            self.read_models(good | {"attempt": True})
        with self.assertRaises(ValueError):
            self.read_models({k: v for k, v in good.items() if k != "ledger_model"})

    def test_duplicate_tickets_fields_and_corrupt_json_fail_closed(self):
        self.attempt("job", 1)
        good = self.override(ticket="ticket-1", attempt=1)
        for item in (good, good | {"actual_model": "different"}):
            with self.assertRaises(ValueError):
                self.read_models(item, good)
        for text in (json.dumps(good)[:-1] + ', "attempt": 1}', json.dumps(good) + "\nprivate-broken"):
            self.overrides.write_text(text)
            with self.assertRaises(ValueError) as caught:
                actual_overrides(self.root, self.receipts)
            self.assertNotIn("private", str(caught.exception))
