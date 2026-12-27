"""Local, synthetic state, jobs, routing and rollout fixtures. No live sessions."""

from datetime import datetime
from hashlib import sha256
import importlib.util
import json
from pathlib import Path
import sqlite3
import tempfile
import unittest

MODULE = Path(__file__).resolve().parents[1] / "scripts/ag2_workspace/usage_ledger.py"
spec = importlib.util.spec_from_file_location("usage_ledger", MODULE)
usage_ledger = importlib.util.module_from_spec(spec)
spec.loader.exec_module(usage_ledger)


BEFORE = "2026-01-01T02:59:59.999Z"
NOON = "2026-01-01T03:00:00Z"
MIDNIGHT = "2026-01-01T15:00:00Z"
PRIVATE = "SYNTHETIC_DO_NOT_PERSIST"


def millis(time):
    return int(datetime.fromisoformat(time).timestamp() * 1000)


def digest(value):
    return sha256(value.encode()).hexdigest()


def line(obj):
    return json.dumps(obj).encode() + b"\n"


def record(time=NOON, **other):
    usage = dict(input_tokens=100, cached_input_tokens=70, cache_write_input_tokens=10,
                 output_tokens=12, reasoning_output_tokens=5)
    return dict(timestamp=time, type="token_usage_record", payload=dict(usage=usage, **other))


def route(tid, **other):
    return dict(conversationId=digest(tid)[:32], requestedModel="provider/model-a",
                requestedEffort="high", servedModel="model-a", timestamp=millis(NOON),
                durationMs=90, requestBody=PRIVATE, accountLogLabel=PRIVATE, **other)


class UsageLedgerTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory(dir=Path(__file__).resolve().parent)
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.state = self.root / "state #5.sqlite"
        self.proxy = self.root / "usage.jsonl"
        self.proxy.touch()
        self.jobs = self.root / "jobs.sqlite3"
        self.db = sqlite3.connect(":memory:")
        self.addCleanup(self.db.close)
        self.db.row_factory = sqlite3.Row
        self.codex = sqlite3.connect(self.state)
        self.addCleanup(self.codex.close)
        self.codex.executescript("""
            CREATE TABLE threads(id TEXT PRIMARY KEY, rollout_path TEXT, first_user_message TEXT,
                                 model TEXT, reasoning_effort TEXT, created_at_ms INTEGER);
            CREATE TABLE thread_spawn_edges(parent_thread_id TEXT, child_thread_id TEXT);
        """)
        self.main = self.add("parent", parent=None)

    def add(self, tid, *, parent="parent", prompt=PRIVATE, model="default"):
        path = self.root / (tid + ".jsonl")
        path.touch()
        with self.codex:
            self.codex.execute("INSERT INTO threads VALUES(?,?,?,?,?,?)",
                               (tid, str(path), prompt, model, "medium", millis(BEFORE) - 1000))
            if parent:
                self.codex.execute("INSERT INTO thread_spawn_edges VALUES(?,?)", (parent, tid))
        return path

    def sync(self, session="ag_toy", thread="parent", jobs=None):
        stats = usage_ledger.sync(self.db, session=session, thread=thread, state_path=self.state,
                                  usage_path=self.proxy, jobs_path=jobs)
        self.assertTrue(all(type(n) is int for n in stats.values()))
        return stats

    def rows(self, query):
        return [tuple(row) for row in self.db.execute(query)]

    def assert_private(self):
        saved = "\n".join(self.db.iterdump())
        for marker in (PRIVATE, str(self.root), "ag2_output_discovery/", "Your role is"):
            self.assertNotIn(marker, saved)
        self.assertTrue(all(name.startswith(("usage_", "sqlite_"))
                            for name, in self.rows("SELECT name FROM sqlite_master")))

    def test_tree_context_privacy_and_kst(self):
        prompt = "Your role is reading. research/ag2_output_discovery/alpha-1/figures/ " + PRIVATE
        child = self.add("child", prompt=prompt)
        grand = self.add("nested", parent="child", prompt="Independent verification of "
                         "ag2_output_discovery/alpha-1/ and ag2_output_discovery/beta/")
        other = self.add("outside", parent=None)
        other.write_bytes(line(record(model="UNRELATED")))
        with self.codex:
            self.codex.execute("INSERT INTO thread_spawn_edges VALUES('nested','child')")
        self.main.write_bytes(line(record(BEFORE)) + line(record(NOON)) + line(record(MIDNIGHT)))
        child.write_bytes(line(dict(type="turn_context", payload=dict(model="new", effort="max")))
                          + line(record()) + line(record(MIDNIGHT, model="actual", reasoning_effort="low")))
        grand.write_bytes(line(record()))
        stats = self.sync()
        self.assertEqual((stats["threads"], stats["rollout_added"]), (3, 6))
        self.assertEqual(self.rows("""SELECT kind, role, topic, model, effort, prompt_hash FROM usage_events
                                      WHERE thread='child' ORDER BY ts_ms"""),
                         [("child", "reading", "alpha-1", "new", "max", digest(prompt)),
                          ("child", "reading", "alpha-1", "actual", "low", digest(prompt))])
        self.assertEqual(self.rows("SELECT role,topic FROM usage_threads WHERE thread='nested'"),
                         [("verification", "unknown")])
        self.assertEqual(self.rows("""SELECT kst_start, role, model, requests, input_tokens, read_tokens,
                                      write_tokens, output_tokens, reasoning_tokens, nonread_tokens,
                                      cost_tokens FROM usage_12h WHERE kind='main' ORDER BY kst_start"""),
                         [(t, "main", "default", 1, 100, 70, 10, 12, 5, 30, 42) for t in
                          ("2026-01-01 00:00:00", "2026-01-01 12:00:00", "2026-01-02 00:00:00")])
        self.assertEqual(self.rows("SELECT SUM(cost_tokens) FROM usage_12h"), [(252,)])
        self.assert_private()

    def test_korean_roles_ambiguous_openings_and_existing_threads(self):
        opus = "anthropic/claude-opus-5-6"
        sonnet = "anthropic/claude-sonnet-5-6"
        cases = [
            (opus, "관찰 연구에 대한 독립 검토입니다. " + "가" * 450 + " 검산", "verification"),
            (opus, "관찰 연구에 대한 독립 검토입니다.", "unknown"),
            (opus, "아래 내용을 정독하고 표를 정리하세요.", "reading"),
            (sonnet, "문헌 조사 담당입니다. 모델 개선 관련 논문을 찾으세요.", "survey"),
            (opus, "공개 데이터셋을 탐색하세요.", "data_discovery"),
            (opus, "표본 ID 매핑과 데이터 통합 담당입니다.", "data_integration"),
            (opus, "실증 분석을 수행하세요.", "empirical_analysis"),
            (opus, "예측 모델을 학습하세요.", "modeling"),
            (opus, "벤치마크 설계 담당입니다.", "benchmark"),
            (opus, "데이터 탐색과 모델링을 함께 진행하세요.", "unknown"),
            (opus, "역할: data_integration", "data_integration"),
            (opus, "공통 안내문입니다.", "unknown"),
        ]
        for i, (model, prompt, _) in enumerate(cases):
            self.add(f"worker-{i:02d}", model=model, prompt=prompt + " " + PRIVATE).write_bytes(line(record()))
        self.sync()
        with self.db:
            self.db.execute("UPDATE usage_threads SET role='unknown' WHERE kind='child'")
        stats = self.sync()
        self.assertEqual((stats["bytes_read"], stats["rollout_added"]), (0, 0))
        self.assertEqual(self.rows("SELECT role FROM usage_events WHERE kind='child' ORDER BY thread"),
                         [(expected,) for _, _, expected in cases])
        self.assert_private()

    def test_same_brief_panel_precedes_keywords_and_only_at_close_times(self):
        prompt = "관찰 연구에 대한 독립 검토입니다. 정독 및 검산 " + PRIVATE
        self.add("opus", model="anthropic/claude-opus-5-6", prompt=prompt).write_bytes(line(record()))
        self.add("fable", model="anthropic/claude-fable-5-2", prompt=prompt).write_bytes(line(record()))
        self.add("distant", model="gpt-6.3-astra", prompt=prompt).write_bytes(line(record()))
        self.add("different", model="gpt-6.3-astra", prompt=prompt+"!").write_bytes(line(record()))
        with self.codex:
            self.codex.execute("UPDATE threads SET reasoning_effort='max' WHERE model='gpt-6.3-astra'")
            self.codex.execute("UPDATE threads SET created_at_ms=created_at_ms+600000 WHERE id='distant'")
        self.sync()
        self.assertEqual(self.rows("SELECT DISTINCT role FROM usage_events"), [("verification",)])
        self.add("astra", model="gpt-6.3-astra", prompt=prompt).write_bytes(line(record()))
        self.sync()
        self.assertEqual(self.rows("SELECT DISTINCT role FROM usage_events"), [("verification",)])
        with self.codex:
            self.codex.execute("""UPDATE threads SET reasoning_effort='max', created_at_ms=created_at_ms+30000
                                  WHERE id='astra'""")
        stats = self.sync()
        self.assertEqual((stats["bytes_read"], stats["rollout_added"]), (0, 0))
        self.assertEqual(self.rows("SELECT thread FROM usage_events WHERE role='direction' ORDER BY thread"),
                         [("astra",), ("fable",), ("opus",)])
        self.assertEqual(self.rows("SELECT role,SUM(requests) FROM usage_12h GROUP BY role ORDER BY role"),
                         [("direction", 3), ("verification", 2)])
        previous_changes = self.db.total_changes
        self.assertEqual(self.sync()["bytes_read"], 0)
        self.assertEqual(self.db.total_changes, previous_changes)
        self.assert_private()

    def test_state_model_switch_and_separate_session_scopes(self):
        self.main.write_bytes(line(record()))
        dist = self.add("dist-parent", parent=None, model="distributed")
        dist.write_bytes(line(record()))
        self.proxy.write_bytes(line(route("parent", status=200)) + line(route("dist-parent", status=500)))
        self.sync()
        self.sync(session="ag_toy_dist_run", thread="dist-parent")
        with self.codex:
            self.codex.execute("UPDATE threads SET model='replacement', reasoning_effort='max' WHERE id='parent'")
        with self.main.open("ab") as f:
            f.write(line(record(MIDNIGHT)))
        self.sync()
        self.assertEqual(self.rows("SELECT session,model,effort FROM usage_events ORDER BY session,ts_ms"),
                         [("ag_toy", "default", "medium"), ("ag_toy", "replacement", "max"),
                          ("ag_toy_dist_run", "distributed", "medium")])
        self.assertEqual(self.rows("SELECT session, failed FROM usage_proxy ORDER BY session"),
                         [("ag_toy", 0), ("ag_toy_dist_run", 1)])

    def test_incremental_partial_replay_and_rotation(self):
        step = line(record(response_id="response-1"))
        later = line(record(MIDNIGHT, response_id="response-2"))
        context = line(dict(type="turn_context", payload=dict(model="onetime", effort="max")))
        self.main.write_bytes(context + step + later[:-1])
        stats = self.sync()
        self.assertEqual((stats["rollout_added"], stats["pending"]), (1, 1))
        self.assertEqual(self.sync()["bytes_read"], len(later) - 1)
        with self.main.open("ab") as f:
            f.write(b"\n" + step + line(record(MIDNIGHT, response_id="response-1")))
        stats = self.sync()
        self.assertEqual((stats["rollout_added"], stats["duplicates"]), (1, 2))
        self.assertEqual(self.rows("SELECT DISTINCT model, effort FROM usage_events"), [("onetime", "max")])
        self.assertEqual(self.sync()["bytes_read"], 0)
        fresh = line(record(response_id="response-3"))
        self.main.rename(self.root / "rotated")
        self.main.write_bytes(step + later + fresh)
        self.assertEqual(self.sync()["rollout_added"], 1)
        self.main.write_bytes(line(record(response_id="response-4")) * 4)
        self.assertEqual(self.sync()["rollout_added"], 1)
        self.main.write_bytes(line(record(response_id="response-5")))
        self.assertEqual(self.sync()["rollout_added"], 1)
        self.assertEqual(self.rows("SELECT COUNT(*), SUM(cost_tokens) FROM usage_events"), [(5, 210)])
        self.assertEqual(self.sync()["bytes_read"], 0)

    def test_bounded_lines_malformed_no_snapshots_or_foreign_replays(self):
        bad = record()
        bad["payload"]["usage"]["input_tokens"] = -1
        huge = b'{"type":"response_item","payload":"' + b"a" * (usage_ledger._LINE_LIMIT * 3) + b'"}\n'
        nested = dict(timestamp=NOON, type="event_msg", payload=dict(
            type="token_usage_record", input_tokens=73, output_tokens=15,
            input_tokens_details=dict(cached_tokens=30), output_tokens_details=dict(reasoning_tokens=9)))
        self.main.write_bytes(huge + line(bad) + line(dict(type="event_msg", payload=dict(
            type="token_count", info=dict(last_token_usage=record()["payload"]["usage"]))))
            + line(dict(type="response_item", payload=dict(type="token_usage_record", input_tokens=100)))
            + b'{"type":"token_usage_record", bad\n' + line(record(thread_id="foreign")) + line(nested))
        stats = self.sync()
        self.assertEqual((stats["oversized"], stats["invalid_rollout"], stats["rollout_added"]), (1, 2, 1))
        self.assertEqual(self.rows("SELECT cost_tokens, reasoning_tokens FROM usage_events"), [(58, 9)])
        self.assertEqual(self.sync()["bytes_read"], 0)
        with self.main.open("ab") as f:
            f.write(line(nested))
        self.assertEqual(self.sync()["bytes_read"], len(line(nested)))
        self.assertEqual(self.rows("SELECT COUNT(*) FROM usage_events"), [(1,)])

    def test_proxy_separate_shared_scope_failures_and_send_counts(self):
        child = self.add("child")
        child.write_bytes(line(record()))
        billed = dict(inputTokens=100, cachedInputTokens=70, cacheWriteTokens=10,
                      outputTokens=12, reasoningTokens=5)
        good = line(route("parent", status=200, usage=billed, requestId="request-1",
                          attempts=[dict(sendCount=2), dict(sendCount=1)]))
        failed = line(route("child", status=429, attempts=[dict(sendCount=1)], error=PRIVATE))
        other = line(route("outside", status=500, usage=billed))
        pending = line(route("parent", status=502))
        self.proxy.write_bytes(good + good + failed + other + pending[:-4])
        stats = self.sync()
        self.assertEqual((stats["proxy_added"], stats["duplicates"], stats["pending"]), (2, 1, 1))
        self.assertEqual(self.rows("""SELECT scope_thread, status, metered, failed, retries, cost_tokens
                                      FROM usage_proxy ORDER BY status"""),
                         [("parent", 200, 1, 0, 2, 42), ("child", 429, 0, 1, 0, 0)])
        with self.proxy.open("ab") as f:
            f.write(pending[-4:])
        self.assertEqual(self.sync()["proxy_added"], 1)
        self.assertEqual(self.rows("""SELECT kst_start,SUM(requests),SUM(metered_requests),SUM(failed),
                                       SUM(retries),SUM(unknown_sends),SUM(cost_tokens)
                                       FROM usage_proxy_12h GROUP BY kst_start"""),
                         [("2026-01-01 12:00:00", 3, 1, 2, 2, 1, 42)])
        self.assertEqual(self.rows("SELECT SUM(cost_tokens) FROM usage_events"), [(42,)])
        self.assertEqual(self.sync()["bytes_read"], 0)
        self.assert_private()

    def test_reused_proxy_request_id_legacy_key_replays_and_rotation(self):
        failed = route("parent", requestId="shared", responseId="overlap", status=529,
                       attempts=[dict(sendCount=1)])
        success = dict(failed, timestamp=failed["timestamp"] + 250, status=200,
                       usage=dict(inputTokens=100, cachedInputTokens=70, outputTokens=12))
        self.proxy.write_bytes(line(failed))
        self.assertEqual(self.sync()["proxy_added"], 1)
        legacy = digest(json.dumps([failed["conversationId"], "request", "shared"], separators=(",", ":")))
        self.assertEqual(self.rows("SELECT request_key FROM usage_requests"), [(legacy,)])
        with self.proxy.open("ab") as f:
            f.write(line(success) + line(failed) + line(success))
        stats = self.sync()
        self.assertEqual((stats["proxy_added"], stats["duplicates"]), (1, 2))
        self.assertEqual(self.rows("SELECT status,failed,cost_tokens FROM usage_proxy ORDER BY ts_ms"),
                         [(529, 1, 0), (200, 0, 42)])
        # Rotated history can be out of order. Replaying either identity is free.
        self.proxy.rename(self.root / "old-usage")
        self.proxy.write_bytes(line(success) + line(failed))
        stats = self.sync()
        self.assertEqual((stats["proxy_added"], stats["duplicates"]), (0, 2))
        self.assertEqual(self.rows("SELECT SUM(requests),SUM(failed),SUM(cost_tokens) FROM usage_proxy_12h"),
                         [(2, 1, 42)])
        self.assertEqual(self.sync()["bytes_read"], 0)

    def test_reused_rollout_response_distinct_usage_and_restamped_copies(self):
        first = record(response_id="overlap")
        copy = record(MIDNIGHT, response_id="overlap")
        other = record(MIDNIGHT, response_id="overlap")
        other["payload"]["usage"]["output_tokens"] = 20
        self.main.write_bytes(line(first))
        self.assertEqual(self.sync()["rollout_added"], 1)
        child = self.add("child")
        child.write_bytes(line(copy) + line(other) + line(other))
        stats = self.sync()
        self.assertEqual((stats["rollout_added"], stats["duplicates"]), (1, 2))
        self.assertEqual(self.rows("SELECT thread, cost_tokens FROM usage_events ORDER BY ts_ms"),
                         [("parent", 42), ("child", 50)])
        self.main.rename(self.root / "old-rollout")
        self.main.write_bytes(line(other) + line(first) + line(copy))
        self.assertEqual(self.sync()["rollout_added"], 0)
        self.assertEqual(self.rows("SELECT COUNT(*),SUM(cost_tokens) FROM usage_events"), [(2, 92)])

    def test_new_child_route_backfill_and_missing_files(self):
        self.proxy.write_bytes(line(route("late", status=200)))
        self.main.unlink()
        stats = self.sync()
        self.assertEqual((stats["missing_rollout"], stats["proxy_added"]), (1, 0))
        self.add("late")
        self.main.write_bytes(line(record()))
        stats = self.sync()
        self.assertEqual((stats["rollout_added"], stats["proxy_added"]), (1, 1))
        self.proxy.unlink()
        self.assertEqual(self.sync()["missing_proxy"], 1)
        self.assertFalse(self.proxy.exists())
        self.assertEqual(self.rows("SELECT scope_thread FROM usage_proxy"), [("late",)])

    def test_dist_exact_binding_late_update_and_failures_without_usage(self):
        first = self.add("first", prompt="Your role is survey. " + PRIVATE)
        self.add("second", prompt="Your role is survey. " + PRIVATE)
        self.add("third", prompt="Your role is survey. " + PRIVATE).write_bytes(line(record()))
        self.add("unbound", prompt="experiments/job-1/2").write_bytes(line(record()))
        first.write_bytes(line(record(BEFORE)) + line(record()))
        jobs = sqlite3.connect(self.jobs)
        self.addCleanup(jobs.close)
        jobs.executescript("""
            CREATE TABLE attempts(agent TEXT UNIQUE,task TEXT,number INTEGER,outcome TEXT,detail TEXT);
            CREATE TABLE tasks(id TEXT PRIMARY KEY,spec TEXT);
        """)
        with jobs:
            jobs.execute("INSERT INTO tasks VALUES(?,?)",
                         ("job-1", json.dumps(dict(role="analysis", track="method", question=PRIVATE))))
            jobs.executemany("INSERT INTO attempts VALUES(?, 'job-1', ?, ?, ?)",
                             [("first", 1, "failed", PRIVATE), ("second", 2, "refused", PRIVATE),
                              ("outsider", 4, "report", PRIVATE)])
        self.sync(session="ag_toy_dist_run", jobs=self.jobs)
        self.assertEqual(self.rows("SELECT attempts,failed_attempts,requests,cost_tokens FROM usage_task_cost"),
                         [(2, 2, 2, 84)])
        with jobs:
            jobs.execute("INSERT INTO attempts VALUES('third','job-1',3,'report',?)", (PRIVATE,))
        self.assertEqual(self.sync(session="ag_toy_dist_run", jobs=self.jobs)["bytes_read"], 0)
        self.sync(session="ag_toy_dist_run")
        self.assertEqual(self.rows("""SELECT task,role,track,attempts,failed_attempts,retries,requests,
                                       cost_tokens FROM usage_task_cost"""),
                         [("job-1", "analysis", "method", 3, 2, 2, 3, 126)])
        self.assertEqual(self.rows("SELECT topic,task,attempt FROM usage_events WHERE thread='unbound'"),
                         [("unknown", None, None)])
        self.assertEqual(self.rows("SELECT topic,task,attempt,outcome FROM usage_events WHERE thread='third'"),
                         [("job-1", "job-1", 3, "report")])
        self.assert_private()

    def test_repair_installed_view_and_count_blocked_costs_once(self):
        self.add("blocked").write_bytes(line(record()) + line(record(MIDNIGHT)))
        self.add("empty")
        self.add("failed").write_bytes(line(record()))
        self.add("success").write_bytes(line(record()))
        jobs = sqlite3.connect(self.jobs)
        self.addCleanup(jobs.close)
        with jobs:
            jobs.execute("CREATE TABLE attempts(agent TEXT UNIQUE, task TEXT, number INTEGER, outcome TEXT)")
            jobs.executemany("INSERT INTO attempts VALUES(?, 'fixture', ?, ?)",
                             [("blocked", 1, "blocked"), ("empty", 2, "blocked"),
                              ("failed", 3, "failed"), ("success", 4, "report")])
        self.sync(session="ag_toy_dist_run", jobs=self.jobs)
        self.db.execute("DROP VIEW usage_task_cost")
        self.db.execute("""CREATE VIEW usage_task_cost AS SELECT task,
                        count(DISTINCT CASE WHEN outcome IN
                        ('failed','refused','invalid','interrupted','timeout') THEN thread END)
                        AS failed_attempts FROM usage_threads WHERE task IS NOT NULL GROUP BY task""")
        self.assertEqual(self.rows("SELECT failed_attempts FROM usage_task_cost"), [(1,)])
        stats = self.sync(session="ag_toy_dist_run", jobs=self.jobs)
        self.assertEqual((stats["bytes_read"], stats["rollout_added"]), (0, 0))
        self.assertEqual(self.rows("""SELECT attempts,failed_attempts,blocked_attempts,requests,
                                   cost_tokens,failed_cost_tokens,blocked_cost_tokens FROM usage_task_cost"""),
                         [(4, 3, 2, 4, 168, 126, 84)])
        version = self.rows("PRAGMA schema_version")
        self.sync(session="ag_toy_dist_run", jobs=self.jobs)
        self.assertEqual(self.rows("PRAGMA schema_version"), version)

    def test_scope_source_readonly_and_transaction_ownership(self):
        with self.assertRaises(ValueError):
            self.sync(session="other")
        with self.assertRaises(ValueError):
            self.sync(thread="not-present")
        self.assertEqual(self.rows("SELECT name FROM sqlite_master"), [])
        self.main.write_bytes(line(record()))
        self.db.execute("CREATE TABLE unrelated(a)")
        self.db.execute("INSERT INTO unrelated VALUES(1)")
        prior = self.state.read_bytes()
        self.sync(jobs=self.jobs)  # the persistent project never opens a jobs database
        self.assertFalse(self.jobs.exists())
        self.assertEqual(self.state.read_bytes(), prior)
        self.assertTrue(self.db.in_transaction)
        self.db.rollback()
        self.assertEqual(self.rows("SELECT name FROM sqlite_master"), [("unrelated",)])
        self.sync()
        self.assertFalse(self.db.in_transaction)
        self.db.execute("""CREATE TRIGGER stop BEFORE INSERT ON usage_requests BEGIN
                           SELECT raise(ABORT, 'test'); END""")
        with self.main.open("ab") as f:
            f.write(line(record(MIDNIGHT)))
        self.proxy.write_bytes(line(route("parent", status=200)))
        with self.assertRaises(sqlite3.IntegrityError):
            self.sync()
        self.assertEqual(self.rows("SELECT COUNT(*) FROM usage_events"), [(1,)])
        self.db.execute("DROP TRIGGER stop")
        stats = self.sync()
        self.assertEqual((stats["rollout_added"], stats["proxy_added"]), (1, 1))


if __name__ == "__main__":
    unittest.main()
