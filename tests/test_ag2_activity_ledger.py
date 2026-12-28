"""Synthetic decision files, topic indexes and queue rows only."""
from contextlib import closing
from datetime import datetime
import hashlib
import json
from pathlib import Path
import sqlite3
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts/ag2_workspace"))
import activity_ledger as activity
import ledger
import research_ledger


START = int(datetime.fromisoformat("2026-01-01T04:50:00+09:00").timestamp())
END = START + 43200


def table(lines):
    rows = [[cell.strip() for cell in line.split("|")[1:-1]]
            for line in lines if line.startswith("|")]
    return {name: dict(zip(rows[0][1:], map(int, counts), strict=True))
            for name, *counts in rows[2:]}


class ActivityTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(dir=ROOT)
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.folder = self.root / "ledger"
        self.folder.mkdir(mode=0o700)
        self.index = self.folder / "index.sqlite3"
        self.db = sqlite3.connect(self.index)
        self.addCleanup(self.db.close)
        self.db.row_factory = sqlite3.Row
        self.db.execute(ledger._DECISIONS)
        self.db.execute("CREATE TABLE usage_events(session,topic,ts_ms,role,outcome)")
        self.session = ledger.A

    def topics(self, **topics):
        records = [dict(topic_id=key, data_type=kind) for key, kind in topics.items()]
        (self.root / "research_ledger.json").write_text(json.dumps({"topics": records}))
        research_ledger.sync(self.db, session=self.session, study_root=self.root)

    def queue(self, groups=True):
        self.session = ledger.D
        path = self.root / "database/jobs.sqlite3"
        path.parent.mkdir()
        with closing(sqlite3.connect(path)) as jobs, jobs:
            jobs.execute("CREATE TABLE tasks(id PRIMARY KEY,state,spec,result,report)")
            for key in ("first", "peer", "other"):
                spec = dict(role="modeling", heads=["CAGE"], data_sources=["GSE000001"],
                            data_type="literature" if key == "first" else "observational")
                result = dict(sources=["GSE000002"], candidate=dict(evidence=[
                    dict(kind="observation", source="GSE000003", training=True)]))
                jobs.execute("INSERT INTO tasks VALUES(?,?,?,?,?)",
                             (key, "done", json.dumps(spec), json.dumps(result), "PRIVATE_BODY"))
            if groups:
                jobs.execute("CREATE TABLE task_groups(task PRIMARY KEY,source)")
                jobs.executemany("INSERT INTO task_groups VALUES(?,?)",
                                 [("first", "first"), ("peer", "first")])
        metadata = dict(datasets=[dict(topic_id="first", dataset_id="GSE000001",
                                       availability="available", access="open", uses="training")])
        (self.root / "research_ledger.json").write_text(json.dumps(metadata))
        research_ledger.sync(self.db, session=self.session, study_root=self.root)
        return path

    def event(self, topic, ts=START * 1000, session=None):
        self.db.execute("INSERT INTO usage_events VALUES(?,?,?,?,?)",
                        (session or self.session, topic, ts, "reading", "report"))

    def decision(self, key, topic="first", at=START, **fields):
        path = self.root / "receipts" / (key + ".md")
        path.parent.mkdir(exist_ok=True)
        path.write_text("PRIVATE_BODY " + key)
        doc = dict(id=key, topic=topic, at=datetime.fromtimestamp(at, ledger.KST).isoformat(),
                   data_type="observational", result="hold", validation="verified",
                   ag2_comparison=False, human=False, independent=False, source_count=1,
                   trained=False, late_error=False, locator=path.relative_to(self.root).as_posix(),
                   sha256=hashlib.sha256(path.read_bytes()).hexdigest()) | fields
        with self.db:
            ledger.record(self.db, self.root, doc)
        return doc

    def sync(self, **kwargs):
        return activity.sync(self.db, session=self.session, study_root=self.root,
                             folder=self.folder, **kwargs)

    def report(self):
        return activity.report(self.db, START, END)

    def test_direct_decisions_input_and_steps_are_separate(self):
        self.topics(first="literature", second="synthetic")
        self.decision("old", result="negative", ag2_comparison=True, human=True,
                      trained=True, independent=True)
        self.decision("local", validation="local", activities=["db_search", "download"])
        self.decision("main", data_type="mixed", activities=["literature_review",
                      "observation_analysis", "ag2_prediction_analysis", "db_search"])
        self.decision("other", "second", data_type="prediction", ag2_comparison=True,
                      human=True, source_count=0)
        stats = self.sync()
        self.assertEqual(stats, dict(topics=2, originals=2, matched=4, excluded=0))
        lines = self.report()
        rows = table(lines)
        self.assertEqual(rows["원본 주제"]["합계"], 2)
        self.assertEqual(rows["AG2 비교"]["합계"], 2)
        self.assertEqual(rows["다운로드 수신 확인"]["검산 완료"], 0)
        self.assertEqual(rows["DB 검색"]["검산 완료"], 1)
        for label in activity.ACTIVITIES.values():
            self.assertEqual(rows[label]["문헌"], 1)
            self.assertEqual(rows[label]["실측"], 0)
            self.assertEqual(rows[label]["합성"], int(label == "AG2 비교"))
        text = "\n".join(lines)
        self.assertIn("판단만 기록한 주제 2개", text)
        self.assertIn("사람 실측 AG2 비교 주제는 1개", text)
        for value in ("PRIVATE_BODY", "first", "receipts", "second", str(self.root)):
            self.assertNotIn(value, text)
        self.assertEqual(self.sync(), stats)
        with closing(sqlite3.connect(self.index.as_uri() + "?mode=ro", uri=True)) as read:
            self.assertEqual(activity.report(read, START, END), lines)

    def test_window_edges_ms_retries_and_same_receipt_requirement(self):
        self.topics(first="unknown", second="prediction", third="mixed", fourth="synthetic")
        self.event("first", START * 1000 - 1)
        self.event("first", session=ledger.D)
        self.event("first", END * 1000)
        self.event("second")
        self.event("second")
        self.event("third", END * 1000 - 1)
        self.event("unknown")
        self.decision("before", at=START - 1, trained=True)
        self.decision("human", "fourth", at=START, human=True, activities=["db_search"])
        self.decision("comparison", "fourth", at=END - 1, ag2_comparison=True)
        self.decision("after", at=END, trained=True)
        self.sync()
        lines = self.report()
        rows = table(lines)
        self.assertEqual(rows["원본 주제"]["합계"], 3)
        self.assertEqual(rows["원본 주제"]["미상"], 0)
        self.assertEqual(rows["DB 검색"]["합계"], 1)
        self.assertEqual(rows["AG2 비교"]["합계"], 1)
        self.assertEqual(rows["모델 학습"]["합계"], 0)
        self.assertEqual(rows["실측 자료 분석"]["합계"], 0)
        self.assertEqual(rows["AG2 예측 분석"]["합계"], 0)
        self.assertIn("사람 실측 AG2 비교 주제는 0개", "\n".join(lines))
        after = table(activity.report(self.db, END, END + 43200))
        self.assertEqual(after["모델 학습"]["합계"], 1)
        self.assertEqual(after["원본 주제"]["합계"], 1)

    def test_queue_references_roles_and_access_do_not_establish_activity(self):
        jobs = self.queue()
        before = jobs.read_bytes(), jobs.stat().st_mtime_ns
        self.event("first")
        self.event("peer")
        self.event("other")
        with patch.dict(sys.modules, usage_ledger=SimpleNamespace()):
            self.sync(jobs_path=jobs)
            mapping = activity.original_topics(self.db, ledger.D)
            self.assertEqual(mapping, {"first": "first", "peer": "first", "other": "other"})
            rows = table(self.report())
            self.assertEqual(rows["원본 주제"]["합계"], 2)
            self.assertTrue(all(rows[label]["합계"] == 0 for label in activity.ACTIVITIES.values()))
            self.decision("one", trained=True, activities=["model_training", "download"])
            self.decision("two", "peer", trained=True, activities=["download", "db_search"])
            self.sync()
        rows = table(self.report())
        for label in ("모델 학습", "다운로드 수신 확인", "DB 검색"):
            self.assertEqual(rows[label]["합계"], 1)
            self.assertEqual(rows[label]["문헌"], 1)
        self.assertEqual((jobs.read_bytes(), jobs.stat().st_mtime_ns), before)

    def test_lazy_shared_group_map_and_fallback_without_group_table(self):
        self.queue(groups=False)
        with patch.dict(sys.modules, usage_ledger=None):
            self.assertEqual(self.sync()["originals"], 3)

        def legacy(jobs):
            self.assertEqual(jobs.execute("PRAGMA query_only").fetchone()[0], 1)
            self.assertEqual(jobs.execute("SELECT count(*) FROM tasks").fetchone()[0], 3)
            return {"peer": "first"}

        with patch.dict(sys.modules, usage_ledger=SimpleNamespace(group_sources=legacy)):
            self.assertEqual(self.sync()["originals"], 2)
            self.assertEqual(activity.original_topics(self.db, ledger.D)["peer"], "first")
        with patch.dict(sys.modules, usage_ledger=SimpleNamespace(
                group_sources=lambda db: {"peer": "other", "other": "peer"})):
            with self.assertRaisesRegex(ValueError, "original"):
                self.sync()
        self.assertEqual(activity.original_topics(self.db, ledger.D)["peer"], "first")

    def test_real_queue_task_column_and_confirmed_legacy_peer(self):
        path = self.queue()
        legacy = {"id": "initial", "role": "reading", "question": "Synthetic question"}
        with closing(sqlite3.connect(path)) as jobs, jobs:
            for name in ("initial", "parallel-opus-initial", "parallel-opus-other"):
                spec = legacy | dict(id=name)
                jobs.execute("INSERT INTO tasks VALUES(?,?,?,?,?)",
                             (name, "done", json.dumps(spec), None, "PRIVATE_BODY"))
        research_ledger.sync(self.db, session=self.session, study_root=self.root)
        self.sync()
        original = activity.original_topics(self.db, self.session)
        self.assertEqual(original["peer"], "first")
        self.assertEqual(original["parallel-opus-initial"], "initial")
        self.assertEqual(original["parallel-opus-other"], "parallel-opus-other")

    def test_checkpointed_queue_creates_no_files_and_active_wal_is_visible(self):
        path = self.queue()
        with closing(sqlite3.connect(path)) as jobs:
            jobs.execute("PRAGMA journal_mode=WAL")
        self.assertEqual(self.sync()["originals"], 2)
        self.assertEqual(list(path.parent.iterdir()), [path])
        with closing(sqlite3.connect(path)) as jobs:
            with jobs:
                jobs.execute("DELETE FROM task_groups")
            self.assertEqual(self.sync()["originals"], 3)
        Path(str(path) + "-shm").symlink_to(path)
        with self.assertRaises(ValueError):
            self.sync()
        self.assertEqual(activity.original_topics(self.db, ledger.D)["peer"], "peer")

    def test_declarations_are_closed_and_replays_are_immutable(self):
        self.topics(first="unknown")
        doc = self.decision("one", activities=["download", "db_search"])
        ledger.record(self.db, self.root, doc | dict(activities=["db_search", "download"]))
        for invalid in (["db_search"], []):
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                ledger.record(self.db, self.root, doc | dict(activities=invalid))
        for invalid in (["free text"], ["download", "download"], "download", None, [True],
                        [{}], ["comparison"], ["model_training"], ["external_validation"]):
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                self.decision("bad", activities=invalid)
        for invalid in (dict(source_count=0), dict(data_type="synthetic")):
            with self.assertRaises(ValueError):
                activity.validate_activities(doc | invalid | dict(activities=["observation_analysis"]))
        old = self.decision("legacy")
        ledger.record(self.db, self.root, old)
        with self.assertRaises(ValueError):
            ledger.record(self.db, self.root, old | dict(activities=["download"]))
        self.assertEqual(self.db.execute("SELECT count(*) FROM decisions").fetchone()[0], 2)
        self.assertEqual(self.db.execute("SELECT count(*) FROM decision_activities").fetchone()[0], 2)

    def test_persistent_scope_and_invalid_locator_with_matching_digest(self):
        self.topics(first="observational")
        doc = self.decision("direct", human=True, ag2_comparison=True, activities=["download"])
        with patch.object(activity, "_groups", side_effect=AssertionError("unexpected queue access")):
            self.assertEqual(self.sync(jobs_path=self.root / "unused")["matched"], 1)
        for locator in (str(self.root / doc["locator"]), "receipts/../" + doc["locator"]):
            self.db.execute("UPDATE decisions SET locator=?", (locator,))
            self.assertEqual(self.sync()["excluded"], 1)
            lines = self.report()
            self.assertIn("제외한 판단 1건", "\n".join(lines))
            self.assertEqual(table(lines)["다운로드 수신 확인"]["합계"], 0)
            self.assertEqual(self.db.execute("SELECT count(*) FROM activity_decisions").fetchone()[0], 0)

    def test_changed_missing_or_linked_evidence_excluded_on_refresh(self):
        self.topics(first="observational")
        doc = self.decision("one", trained=True, activities=["download"])
        path = self.root / doc["locator"]
        original = path.read_bytes()
        self.assertEqual(self.sync()["matched"], 1)
        path.write_text("CHANGED")
        self.assertEqual(self.sync()["excluded"], 1)
        self.assertIn("근거 변경·유실 1건", " ".join(self.report()))
        self.assertEqual(table(self.report())["모델 학습"]["합계"], 0)
        path.unlink()
        self.assertEqual(self.sync()["matched"], 0)
        copy = self.root / "copy.md"
        copy.write_bytes(original)
        path.symlink_to(copy)
        self.assertEqual(self.sync()["matched"], 0)
        path.unlink()
        path.hardlink_to(copy)
        self.assertEqual(self.sync()["matched"], 0)
        copy.unlink()
        self.assertEqual(self.sync()["matched"], 1)
        folder = self.root / "moved"
        path.parent.rename(folder)
        path.parent.symlink_to(folder, target_is_directory=True)
        self.assertEqual(self.sync()["matched"], 0)
        self.assertEqual(self.db.execute("SELECT count(*) FROM decisions").fetchone()[0], 1)

    def test_savepoint_keeps_outer_transaction_and_sources(self):
        self.topics(first="prediction")
        self.decision("one", activities=["download"])
        self.event("first")
        self.sync()
        self.assertTrue(self.db.in_transaction)
        self.db.rollback()
        self.assertEqual(self.db.execute("SELECT count(*) FROM usage_events").fetchone()[0], 0)
        self.assertEqual(self.sync()["matched"], 1)
        self.assertFalse(self.db.in_transaction)
        self.assertEqual(activity.original_topics(self.db, ledger.A), {"first": "first"})
        with self.assertRaises(ValueError):
            activity.sync(self.db, session="other", study_root=self.root, folder=self.folder)
