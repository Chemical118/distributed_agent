"""Exercise the private local reporting path using a fake home and tiny logs."""
from contextlib import closing
from datetime import datetime
import hashlib
import json
from pathlib import Path
import sqlite3
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts/ag2_workspace"))
import check_bundle
import ledger


class ReportingTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(dir=Path(__file__).resolve().parent)
        self.addCleanup(temporary.cleanup)
        self.home = Path(temporary.name).resolve()
        self.work = self.home / "95_genome_research"
        (self.home / ".opencodex").mkdir()
        (self.home / ".opencodex/usage.jsonl").touch()
        codex = self.home / ".codex"
        codex.mkdir()
        self.base = self.work / "research/ag2_output_discovery"
        self.folder = self.work / ".codex/ag2-ledger/ag_toy"
        self.file = self.base / "topic/README.md"
        self.file.parent.mkdir(parents=True)
        self.file.write_text("# Question\nGSE012345\n")
        self.instant = int(datetime.fromisoformat("2026-01-02T04:51:00+09:00").timestamp())
        with closing(sqlite3.connect(codex / "goals_1.sqlite")) as db:
            db.executescript("""CREATE TABLE thread_goals(thread_id,status,objective);
            INSERT INTO thread_goals VALUES('parent','active','ag_toy initial');
            INSERT INTO thread_goals VALUES('other','active','ag_toy_dist_run initial');""")
        roll = codex / "usage.jsonl"
        roll.write_text(json.dumps(dict(timestamp="2026-01-02T04:49:00+09:00",
            type="token_usage_record", payload=dict(usage=dict(input_tokens=120,
            cached_input_tokens=80, output_tokens=10)))) + "\n")
        with closing(sqlite3.connect(codex / "state_5.sqlite")) as db, db:
            db.executescript("""CREATE TABLE threads(id,rollout_path);
            CREATE TABLE thread_spawn_edges(parent_thread_id,child_thread_id);""")
            db.execute("INSERT INTO threads VALUES('parent',?)", (str(roll),))

    def refresh(self, delta=0):
        return ledger.sync(self.work, self.home, ledger.A, self.instant + delta)

    def test_window_boundary_archive_is_stable_and_rollout_not_counted_twice(self):
        first = self.refresh()
        self.assertEqual(first["index"]["topics"], 1)
        self.assertEqual(first["report"], "20260102-0450.md")
        path = self.folder / "reports" / first["report"]
        body = path.read_text()
        self.assertIn("50토큰", body)
        self.assertIn("\n## 모델 사용량\n", body)
        self.assertGreater(len(body.splitlines()), 20)
        self.assertEqual(self.refresh(600)["sync"]["rollout_added"], 0)
        self.assertEqual(path.read_text(), body)
        self.assertEqual(self.refresh(43200)["report"], "20260102-1650.md")
        self.assertEqual(self.refresh(74000)["report"], "20260102-1650.md")
        self.assertEqual(sorted(self.base.rglob("*")), [self.file.parent, self.file])

    def test_report_counts_failed_attempts_once_and_only_costs_in_window(self):
        # A read-only pre-migration report has usage_threads but no resume table.
        fixture = self.refresh()
        outcomes = ("blocked", "user_data_request", "access", "safety", "failed", "negative", "report")
        with closing(ledger.connect(self.folder / "index.sqlite3")) as db:
            db.executemany("""INSERT INTO usage_threads
                (session,root_thread,thread,kind,role,topic,task,attempt,outcome)
                VALUES (?,'other',?,'child','analysis','job','job',?,?)""",
                [(ledger.D, outcome, i, outcome) for i, outcome in enumerate(outcomes, 1)])
            steps = [(outcome, -1, 10) for outcome in outcomes]
            steps.extend([("user_data_request", -2, 7), ("safety", 0, 100)])
            db.executemany("""INSERT INTO usage_records
                (session,thread,event_key,ts_ms,input_tokens,read_tokens,write_tokens,output_tokens,reasoning_tokens)
                VALUES (?,?,?,?,?,0,0,0,0)""",
                [(ledger.D, thread, str(i), self.instant * 1000 + offset, cost)
                 for i, (thread, offset, cost) in enumerate(steps)])
            db.execute("PRAGMA query_only=ON")
            self.assertIsNone(db.execute("SELECT 1 FROM sqlite_master WHERE name='usage_dist_resumes'").fetchone())
            body = ledger.report(db, ledger.D, self.instant, fixture["index"], fixture["sync"])
        self.assertIn("대기열 재시도 5개, 실패한 시도 4개, 실패한 시도에 기록된 비교 토큰 40.", body)
        self.assertIn("자료 요청 대기 1개(17토큰)", body)
        self.assertIn("합하면 77토큰", body)

    def test_dist_report_counts_only_metered_attempts_in_window_and_preserves_v7(self):
        persistent = self.refresh()
        archived = self.folder / "reports" / persistent["report"]
        original = archived.read_bytes()
        self.assertIn("실패·차단된 시도", original.decode())
        self.assertNotIn("자료 요청 대기", original.decode())
        base = self.work / "research/ag2_output_discover_dist"
        (base / "database").mkdir(parents=True)
        attempts = [
            ("blocked", "old", 1, "blocked"), ("access", "access", 1, "access"),
            ("safety", "safety", 1, "safety"), ("unknown", "unknown", 1, "unclassified"),
            ("wait", "ask", 1, "user_data_request"), ("resumed", "ask", 2, "report"),
            ("failed", "fallback", 1, "failed"), ("retry", "fallback", 2, "negative"),
            ("earlier", "later", 1, "user_data_request"), ("later", "later", 2, "report"),
            ("unmetered", "unmetered", 1, "unclassified"),
        ]
        with closing(sqlite3.connect(base / "database/jobs.sqlite3")) as db, db:
            db.executescript("""CREATE TABLE tasks(id TEXT PRIMARY KEY,state,spec,result);
                CREATE TABLE attempts(agent TEXT UNIQUE, task, number, outcome);""")
            db.executemany("INSERT INTO attempts VALUES(?,?,?,?)", attempts)
            db.executemany("INSERT INTO tasks VALUES(?,?,?,NULL)",
                           [(task, "review" if outcome == "unclassified" else "failed",
                             json.dumps(dict(role="analysis"))) for _, task, number, outcome in attempts
                            if number == 1])
        earlier = -ledger.PERIOD * 1000 - 1
        with closing(sqlite3.connect(self.home / ".codex/state_5.sqlite")) as db, db:
            db.execute("INSERT INTO threads VALUES('other',?)", (str(self.home / ".opencodex/usage.jsonl"),))
            for tid, *_ in attempts:
                path = self.home / (tid + ".jsonl")
                steps = {"earlier": [(earlier, 13)], "unmetered": [],
                         "wait": [(-1, 10), (-2, 7)], "unknown": [(-1, 10), (-3, 3)],
                         "safety": [(-1, 10), (0, 100)]}.get(tid, [(-1, 10)])
                path.write_text("".join(json.dumps(dict(type="token_usage_record",
                    timestamp=self.instant * 1000 + offset, payload=dict(usage=dict(input_tokens=cost))))
                    + "\n" for offset, cost in steps))
                db.execute("INSERT INTO threads VALUES(?,?)", (tid, str(path)))
                db.execute("INSERT INTO thread_spawn_edges VALUES('other',?)", (tid,))
        folder = base / "checkpoints/ag2-ledger"
        ledger.sync(self.work, self.home, ledger.D, self.instant)
        body = (folder / "latest.md").read_text()
        self.assertIn("합하면 100토큰", body)
        self.assertIn("대기열 재시도 1개, 실패한 시도 5개, 실패한 시도에 기록된 비교 토큰 53.", body)
        self.assertIn("자료 요청 대기 1개(17토큰)", body)
        self.assertIn("과거 차단 1개(10토큰), 접근 제한 1개(10토큰), 안전 제한 1개(10토큰), 미분류 오류 1개(13토큰)", body)
        with closing(ledger.connect(folder / "index.sqlite3", readonly=True)) as db:
            self.assertEqual(db.execute("""SELECT sum(retries),sum(failed_attempts),sum(unclassified_attempts),
                sum(data_request_attempts),sum(cost_tokens) FROM usage_task_cost""").fetchone(), (1, 6, 2, 2, 213))
        self.assertEqual(ledger.sync(self.work, self.home, ledger.D, self.instant)["revisions"], [])
        self.assertEqual(self.refresh()["revisions"], [])
        self.assertEqual(archived.read_bytes(), original)

    def test_evidence_binding_no_double_count_no_cross_read(self):
        self.refresh()
        receipt = dict(id="case-1", topic="topic", at="2026-01-02T04:40:00+09:00",
            data_type="observational", result="negative", validation="verified", ag2_comparison=True,
            human=True, independent=True, source_count=2, trained=False, late_error=False,
            locator="topic/README.md", sha256=hashlib.sha256(self.file.read_bytes()).hexdigest())
        with closing(ledger.connect(self.folder / "index.sqlite3")) as db, db:
            ledger.record(db, self.base, receipt)
            ledger.record(db, self.base, receipt)
            for patch in (dict(id="repeat"), dict(sha256="0"*64), dict(topic="absent"),
                          dict(locator=str(self.file)),dict(locator="../out.md"),
                          dict(validation="local"),dict(data_type="prediction"),
                          dict(result="hold"), dict(human=1)):
                with self.assertRaises(ValueError):
                    ledger.record(db, self.base, receipt | patch)
        original = self.folder / "reports/20260102-0450.md"
        previous = original.read_bytes()
        correction = self.refresh(30)
        self.assertEqual(correction["revisions"], ["20260102-0450.r001.md"])
        self.assertIn("AG2 비교 주제 1개", (self.folder / "latest.md").read_text())
        amended = original.with_name(correction["revisions"][0])
        self.assertIn("AG2 비교 주제 1개", amended.read_text())
        self.assertEqual(previous, original.read_bytes())
        self.assertEqual(self.refresh(43200)["revisions"], [])
        self.assertIn(amended.name, (self.folder / "latest.md").read_text())
        self.assertIn(amended.name, (original.parent / "INDEX.md").read_text())
        self.assertEqual(previous, original.read_bytes())

    def test_active_goals_must_be_unique(self):
        with closing(sqlite3.connect(self.home / ".codex/goals_1.sqlite")) as db, db:
            db.execute("INSERT INTO thread_goals VALUES('copy','active','ag_toy duplicate')")
        with self.assertRaisesRegex(ValueError, "one active goal"):
            self.refresh()

    def test_tables(self):
        table = self.home / "table.tsv"
        table.write_text("k\tv\nsample1\t2\nsample2\t3\n")
        done = check_bundle.check(table, rows=2, key=["k"], numeric=["v"])
        self.assertNotIn("sample", str(done))
        for change in (dict(rows=4), dict(digest="0"*64), dict(key=["typo"])):
            with self.assertRaises(ValueError):
                check_bundle.check(table, **change)
        for rows in ("a\t2\na\t9\n", "a\tNaN\n", "a\t1\t2\n", "\t0\n"):
            table.write_text("k\tv\n" + rows)
            with self.assertRaises(ValueError):
                check_bundle.check(table, key=["k"], numeric=["v"])
