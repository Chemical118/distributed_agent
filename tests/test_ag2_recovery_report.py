"""Synthetic queue receipts only. No project, worker or filesystem access."""

import json
import sqlite3
import unittest

from ag2_research.policy import DATA_REQUEST
from ag2_research.recovery_report import recovery_lines


PRIVATE = "PRIVATE_refused_429_negative"


class RecoveryReportTests(unittest.TestCase):
    def setUp(self):
        self.db = sqlite3.connect(":memory:")
        self.addCleanup(self.db.close)
        self.db.row_factory = sqlite3.Row
        self.db.executescript("""
            CREATE TABLE tasks(id PRIMARY KEY, state, created, spec, result, report);
            CREATE TABLE attempts(ticket PRIMARY KEY, task, number, started, ended, outcome,
                                  detail, agent, UNIQUE(task,number));
        """)

    def job(self, key, state, role="analysis", **extra):
        spec = json.dumps(dict(role=role, question=PRIVATE, **extra))
        self.db.execute("INSERT INTO tasks VALUES(?,?,0,?,?,?)", (key, state, spec, PRIVATE, PRIVATE))

    def attempt(self, key, ended, outcome, number=1, started=None):
        ticket = f"{PRIVATE}-{key}-{number}"
        if started is None:
            started = ended - 1
        self.db.execute("INSERT INTO attempts VALUES(?,?,?,?,?,?,?,?)",
                        (ticket, key, number, started, ended, outcome, PRIVATE, PRIVATE))
        return ticket

    def requeue(self, key, at, prior=1):
        self.db.execute("""CREATE TABLE IF NOT EXISTS refusal_resumptions(
            task PRIMARY KEY, prior_number, prior_ticket, steps, queued_at, extra)""")
        self.db.execute("INSERT INTO refusal_resumptions VALUES(?,?,?,?,?,?)",
                        (key, prior, f"{PRIVATE}-{key}-{prior}", PRIVATE, at, PRIVATE))

    def reviewed_gap(self, key, held, released, reviewed):
        self.db.execute("""CREATE TABLE IF NOT EXISTS hold_reviews(
            task PRIMARY KEY,reason,held_at,released_at,release_reason)""")
        self.db.execute("""CREATE TABLE IF NOT EXISTS review_decisions(
            task PRIMARY KEY,decision,note,recorded_at)""")
        self.db.execute("INSERT INTO hold_reviews VALUES(?,?,?,?,?)", (key, PRIVATE, held, released, PRIVATE))
        self.db.execute("INSERT INTO review_decisions VALUES(?,'gap',?,?)", (key, PRIVATE, reviewed))

    def summary(self, start=100, end=200):
        before = self.db.in_transaction
        self.db.execute("PRAGMA query_only=ON")
        try:
            lines = recovery_lines(self.db, start, end)
        finally:
            self.db.execute("PRAGMA query_only=OFF")
        self.assertEqual(self.db.in_transaction, before)
        text = "\n".join(lines)
        self.assertNotIn(PRIVATE, text)
        rows = {}
        for line in lines:
            if line.startswith("|") and not line.startswith("|---"):
                name, *values = [cell.strip() for cell in line.split("|")[1:-1]]
                if values[0].isdigit():
                    rows[name] = tuple(map(int, values))
        return rows, text

    def test_no_optional_tables_boundaries_and_old_resolutions(self):
        self.job("carried", "negative")
        self.attempt("carried", 90, "refused")
        self.attempt("carried", 100, "negative", 2)
        self.job("clean", "negative")
        self.attempt("clean", 101, "negative")
        self.job("retrying", "done")
        self.attempt("retrying", 100, "refused")
        self.attempt("retrying", 199, "timeout", 2)
        self.attempt("retrying", 200, "report", 3)
        self.job("future", "failed")
        self.attempt("future", 200, "refused")
        self.job("unstarted", "queued")
        self.job("active", "active")
        self.attempt("active", None, None, started=105)

        rows, text = self.summary()
        self.assertEqual(rows["모델 거절 시도"], (1, 2))
        self.assertEqual(rows["실행·산출물 실패"], (1, 1))
        self.assertEqual(rows["과학적 음성 보고"], (2, 2))
        self.assertEqual(rows["원 과제 · 기간"], (1, 0, 1, 0, 0, 0, 0))
        self.assertIn("이전 기간 이월 1건", text)
        self.assertIn("`carried`(음성 보고 포함)", text)
        self.assertIn("`retrying`", text)
        self.assertNotIn("clean", text)
        self.assertNotIn("future", text)
        self.assertNotIn("메인 해석", text)
        self.assertNotIn("과거 거절 과제 재개", text)
        following, text = self.summary(200, 300)
        self.assertEqual(following["원 과제 · 기간"], (1, 0, 1, 0, 0, 0, 0))
        self.assertEqual(following["원 과제 · 누적"], (2, 0, 1, 0, 0, 0, 0))
        self.assertNotIn("carried", text)

    def test_only_explicit_groups_and_structured_outcomes(self):
        self.db.execute("CREATE TABLE task_groups(task PRIMARY KEY,source)")
        for key, source, at, outcome in [
            ("panel", "panel", 120, "negative"), ("b", "panel", 125, "refused"),
            ("c", "panel", 130, "refused"), ("prior", "prior", 80, "invalid"),
            ("d", "prior", 150, "candidate"), ("solo", None, 130, "blocked"),
            ("parallel-opus-solo", None, 130, "failed"), ("odd", None, 125, "covered"),
        ]:
            state = {"negative": "negative", "candidate": "done", "blocked": "blocked"}.get(outcome, "failed")
            self.job(key, state, "methods" if source or "solo" in key else "analysis")
            if source:
                self.db.execute("INSERT INTO task_groups VALUES(?,?)", (key, source))
            self.attempt(key, at, outcome)
        self.attempt("prior", 95, "report", 2)
        self.job("held", "held")
        self.job("denied", "failed")
        self.attempt("denied", 85, "access")

        rows, text = self.summary()
        self.assertEqual(rows["모델 거절 시도"], (2, 2))
        self.assertEqual(rows["서비스 재시도 예약"], (0, 0))
        self.assertEqual(rows["기존 차단·결과 미상"], (2, 2))
        self.assertEqual(rows["원 과제 · 기간"], (1, 1, 0, 0, 1, 0, 0))
        self.assertEqual(rows["원 과제 · 누적"], (1, 1, 1, 0, 1, 1, 0))
        self.assertEqual(rows["그룹 미상 ID · 누적"], (0, 0, 1, 0, 1, 0, 0))
        self.assertIn("메인 해석 필요", text)
        self.assertIn("`panel`(부분 해결)", text)
        self.assertIn("`prior`", text)
        self.assertNotIn("`b`", text)
        self.assertNotIn("`d`", text)
        self.assertNotIn("held", text)

    def test_service_and_repair_receipts_have_distinct_clocks(self):
        self.db.executescript("""
            CREATE TABLE attempt_recovery(ticket,action,turn_id,ready_at,http_code,
                                          PRIMARY KEY(ticket,action));
            CREATE TABLE repair_delivery(ticket PRIMARY KEY,submission,submitted_at);
        """)
        self.job("service", "done")
        failed = self.attempt("service", 90, "failed")
        self.attempt("service", 130, "report", 2, started=110)
        self.job("repair", "active")
        open_ticket = self.attempt("repair", None, None, started=85)
        self.job("again", "failed")
        closed = self.attempt("again", 125, "failed", started=110)
        self.db.executemany("INSERT INTO attempt_recovery VALUES(?,?,?,?,?)", [
            (failed, "retry_same", PRIVATE, 110, 429), (open_ticket, "send_input", PRIVATE, 99, None),
            (closed, "send_input", PRIVATE, 115, None), (closed, "defer_fallback", PRIVATE, 130, 429),
        ])
        self.db.execute("INSERT INTO repair_delivery VALUES(?,?,100)", (open_ticket, PRIVATE))
        rows, text = self.summary()
        self.assertEqual(rows["서비스 재시도 예약"], (0, 1))
        self.assertEqual(rows["동일 작업자 보완 요청"], (1, 2))
        self.assertEqual(rows["보완 요청 전송 확인"], (1, 1))
        self.assertEqual(rows["실행·산출물 실패"], (1, 2))
        self.assertEqual(rows["원 과제 · 기간"], (1, 0, 2, 0, 0, 0, 0))
        self.assertIn("`service`", text)
        self.assertNotIn("`repair`", text)
        self.db.execute("ALTER TABLE attempt_recovery ADD COLUMN extra")
        self.db.execute("UPDATE attempt_recovery SET extra=?", (PRIVATE,))
        self.assertEqual(self.summary(), (rows, text))
        self.db.execute("UPDATE attempts SET ended=170,outcome='negative' WHERE ticket=?", (open_ticket,))
        rows, text = self.summary()
        self.assertEqual(rows["원 과제 · 기간"], (2, 0, 1, 0, 0, 0, 0))
        self.assertIn("`repair`", text)

    def test_grant_is_not_a_started_resume_or_a_resolution(self):
        self.db.execute("CREATE TABLE data_access_requests(ticket PRIMARY KEY,dataset_id,request_id,decision,decided_at)")
        for key, at, decision, when in [
            ("old", 80, "granted", 90), ("granted", 105, "granted", 120),
            ("pending", 110, "granted", 200), ("denied", 115, "denied", 150),
        ]:
            self.job(key, "failed" if decision == "denied" else "queued")
            ticket = self.attempt(key, at, DATA_REQUEST)
            self.db.execute("INSERT INTO data_access_requests VALUES(?,?,?,?,?)",
                            (ticket, PRIVATE, PRIVATE, decision, when))
        self.attempt("old", None, None, 2, started=100)
        self.attempt("granted", 250, "report", 2, started=200)
        rows, text = self.summary()
        self.assertEqual(rows["데이터 접근 대기"], (3, 4))
        self.assertEqual(rows["접근 허용"], (1, 2))
        self.assertEqual(rows["접근 후 재개 착수"], (1, 1))
        self.assertEqual(rows["접근 불허"], (1, 1))
        self.assertEqual(rows["원 과제 · 기간"], (0, 0, 4, 0, 0, 0, 0))
        self.assertNotIn("이번 기간 해결", text)

    def test_review_timeline_keeps_holds_unknown_errors_and_decisions_separate(self):
        self.db.executescript("""
            CREATE TABLE task_holds(task PRIMARY KEY,reason,held_at);
            CREATE TABLE hold_reviews(task PRIMARY KEY,reason,held_at,released_at,release_reason);
            CREATE TABLE review_decisions(task PRIMARY KEY,decision,note,recorded_at);
        """)
        self.job("stays", "held")
        self.db.execute("INSERT INTO task_holds VALUES(?,?,80)", ("stays", PRIVATE))
        for key in ("covered", "gap", "deferred", "restricted", "undecided"):
            self.job(key, "review" if key == "undecided" else "reviewed")
            self.db.execute("INSERT INTO hold_reviews VALUES(?,?,80,110,?)", (key, PRIVATE, PRIVATE))
            if key != "undecided":
                self.db.execute("INSERT INTO review_decisions VALUES(?,?,?,130)", (key, key, PRIVATE))
        self.job("error", "review", decision_impact=PRIVATE)
        self.attempt("error", 120, "unclassified")
        self.assertEqual(self.summary(80, 110)[0]["원 과제 · 누적"], (0, 0, 0, 0, 0, 6, 0))
        self.assertEqual(self.summary(110, 130)[0]["원 과제 · 기간"], (0, 0, 0, 6, 0, 0, 0))
        rows, text = self.summary(130, 200)
        self.assertEqual(rows["미분류 종료 오류"], (0, 1))
        self.assertEqual(rows["모델 거절 시도"], (0, 0))
        self.assertEqual(rows["실행·산출물 실패"], (0, 0))
        self.assertEqual(rows["원 과제 · 기간"], (1, 0, 2, 0, 0, 0, 1))
        self.assertEqual(rows["원 과제 · 누적"], (1, 0, 2, 2, 0, 1, 1))
        self.assertIn("충족 1/1 · 공백 1/1 · 유보 1/1 · 제한 1/1", text)
        self.assertIn("이전 기간 이월 1건", text)
        self.assertIn("`covered`(기존 근거로 충족)", text)
        self.assertIn("`restricted`(제한)", text)
        self.assertNotIn("`restricted`", text.split("메인 해석 필요")[-1])
        self.assertIn("메인 해석 필요 · `gap`, `error`", text)

    def test_historical_gap_requeue_start_and_delivery_have_separate_dates(self):
        self.job("old", "negative", decision_impact=PRIVATE)
        self.attempt("old", 90, "refused")
        self.reviewed_gap("old", 100, 120, 130)
        self.requeue("old", 150)
        self.attempt("old", 200, "negative", 2, started=160)

        # Replay earlier windows against the same already-completed task.
        rows, text = self.summary(90, 100)
        self.assertEqual(rows["모델 거절 시도"], (1, 1))
        self.assertEqual(rows["원 과제 · 기간"], (0, 0, 1, 0, 0, 0, 0))
        self.assertNotIn("검토 판정", text)
        self.assertEqual(self.summary(100, 120)[0]["원 과제 · 기간"], (0, 0, 0, 0, 0, 1, 0))
        self.assertEqual(self.summary(120, 130)[0]["원 과제 · 기간"], (0, 0, 0, 1, 0, 0, 0))
        rows, text = self.summary(130, 150)
        self.assertEqual(rows["원 과제 · 기간"], (0, 0, 1, 0, 0, 0, 0))
        self.assertIn("공백 1/1", text)
        self.assertNotIn("과거 거절 과제 재개", text)
        for start, end, counts in [
            (150, 160, "대기열 재등록 1/1 · 첫 시도 착수 0/0 · 원 과제 완료 0/0"),
            (160, 200, "대기열 재등록 0/1 · 첫 시도 착수 1/1 · 원 과제 완료 0/0"),
        ]:
            rows, text = self.summary(start, end)
            self.assertIn(counts, text)
            self.assertEqual(rows["원 과제 · 기간"], (0, 0, 1, 0, 0, 0, 0))
            self.assertNotIn("신규 공백", text)
            self.assertNotIn("이번 기간 해결", text)

        rows, text = self.summary(200, 201)
        self.assertIn("대기열 재등록 0/1 · 첫 시도 착수 0/1 · 원 과제 완료 1/1", text)
        self.assertIn("공백 0/1", text)
        self.assertEqual(rows["모델 거절 시도"], (0, 1))
        self.assertEqual(rows["과학적 음성 보고"], (1, 1))
        self.assertEqual(rows["원 과제 · 기간"], (1, 0, 0, 0, 0, 0, 0))
        self.assertIn("이전 기간 이월 1건 포함) · `old`(음성 보고 포함)", text)
        self.assertNotIn("메인 해석", text)
        rows, text = self.summary(201, 300)
        self.assertEqual(rows["원 과제 · 기간"], (0,) * 7)
        self.assertEqual(rows["원 과제 · 누적"], (1, 0, 0, 0, 0, 0, 0))
        self.assertIn("원 과제 완료 0/1", text)

    def test_same_second_delivery_supersedes_only_the_resumed_history(self):
        for key in ("report", "candidate", "negative", "pending"):
            self.job(key, {"negative": "negative", "pending": "reviewed"}.get(key, "done"))
            self.attempt(key, 100, "refused", started=100)
            self.reviewed_gap(key, 100, 100, 100)
            if key != "pending":
                self.requeue(key, 100)
                self.attempt(key, 100, key, 2, started=100)
        rows, text = self.summary(100, 101)
        self.assertIn("공백 4/4", text)
        self.assertIn("대기열 재등록 3/3 · 첫 시도 착수 3/3 · 원 과제 완료 3/3", text)
        self.assertEqual(rows["모델 거절 시도"], (4, 4))
        self.assertEqual(rows["과학적 음성 보고"], (1, 1))
        self.assertEqual(rows["원 과제 · 기간"], (3, 0, 1, 0, 0, 0, 0))
        self.assertIn("메인 해석 필요 · `pending`", text)

    def test_follow_up_review_supersedes_unknown_without_erasing_the_original_gap(self):
        self.db.execute("CREATE TABLE resumption_decisions(task PRIMARY KEY,decision,note,recorded_at)")
        self.job("again", "reviewed")
        self.attempt("again", 50, "refused")
        self.reviewed_gap("again", 60, 70, 80)
        self.requeue("again", 90)
        self.attempt("again", 110, "unclassified", 2, started=100)
        self.db.execute("INSERT INTO resumption_decisions VALUES('again','covered',?,120)", (PRIVATE,))

        rows, text = self.summary(110, 120)
        self.assertEqual(rows["원 과제 · 기간"], (0, 0, 0, 1, 0, 0, 0))
        self.assertEqual(rows["미분류 종료 오류"], (1, 1))
        self.assertIn("충족 0/0 · 공백 0/1", text)
        rows, text = self.summary(120, 130)
        self.assertEqual(rows["원 과제 · 기간"], (1, 0, 0, 0, 0, 0, 0))
        self.assertIn("충족 1/1 · 공백 0/1", text)
        self.assertIn("`again`(기존 근거로 충족)", text)
        self.assertIn("원 과제 완료 0/0", text)

        # A second review has explicit precedence even with no clock separation.
        self.db.execute("UPDATE resumption_decisions SET decision='deferred', recorded_at=110")
        rows, text = self.summary(80, 111)
        self.assertEqual(rows["원 과제 · 기간"], (0, 0, 0, 0, 0, 0, 1))
        self.assertIn("공백 1/1 · 유보 1/1", text)

    def test_requeue_counts_exclude_retries_ordinary_deliveries_and_review_coverage(self):
        self.db.executescript("""
            CREATE TABLE attempt_recovery(ticket,action,ready_at);
            CREATE TABLE review_decisions(task PRIMARY KEY,decision,note,recorded_at);
        """)
        for key, state in [("retry", "done"), ("active", "active"), ("waiting", "queued"),
                           ("review", "reviewed"), ("normal", "negative")]:
            self.job(key, state)
            self.attempt(key, 50, "refused")
            if key != "normal":
                self.requeue(key, 90, prior=2 if key == "retry" else 1)
        self.attempt("retry", 80, "timeout", 2)
        failed = self.attempt("retry", 105, "failed", 3, started=100)
        self.db.execute("INSERT INTO attempt_recovery VALUES(?,'retry_same',120)", (failed,))
        self.attempt("retry", 210, "report", 4, started=120)
        self.attempt("active", None, None, 2, started=110)
        self.attempt("review", 110, "unclassified", 2)
        self.db.execute("INSERT INTO review_decisions VALUES('review','covered',?,130)", (PRIVATE,))
        self.attempt("normal", 140, "negative", 2)
        rows, text = self.summary()
        self.assertIn("대기열 재등록 0/4 · 첫 시도 착수 3/3 · 원 과제 완료 0/0", text)
        self.assertEqual(rows["서비스 재시도 예약"], (1, 1))
        self.assertEqual(rows["실행·산출물 실패"], (1, 2))
        self.assertEqual(rows["과학적 음성 보고"], (1, 1))
        self.assertEqual(rows["원 과제 · 누적"], (2, 0, 3, 0, 0, 0, 0))
        self.assertIn("`review`(기존 근거로 충족)", text)
        rows, text = self.summary(200, 300)
        self.assertIn("대기열 재등록 0/4 · 첫 시도 착수 0/3 · 원 과제 완료 1/1", text)
        self.assertEqual(rows["원 과제 · 기간"], (1, 0, 0, 0, 0, 0, 0))
        self.assertIn("`retry`", text)

    def test_new_gaps_on_older_tasks_are_not_lost_or_repeated(self):
        self.db.execute("CREATE TABLE data_access_requests(ticket PRIMARY KEY,decision,decided_at)")
        self.job("fallback", "failed")
        self.attempt("fallback", 70, "timeout")
        self.attempt("fallback", 101, "refused", 2)
        self.job("waiting", "failed")
        ticket = self.attempt("waiting", 80, DATA_REQUEST)
        self.db.execute("INSERT INTO data_access_requests VALUES(?, 'denied', 100)", (ticket,))
        rows, text = self.summary()
        self.assertEqual(rows["데이터 접근 대기"], (0, 1))
        self.assertIn("`fallback`(미해결)", text)
        self.assertIn("`waiting`(접근 불허)", text)
        rows, text = self.summary(200, 300)
        self.assertEqual(rows["원 과제 · 기간"], (0,) * 7)
        self.assertEqual(rows["원 과제 · 누적"], (0, 0, 2, 0, 0, 0, 0))
        self.assertNotIn("신규 공백", text)

    def test_recent_ids_bounded_and_untrusted_values_omitted(self):
        self.assertEqual(self.summary()[0]["원 과제 · 누적"], (0,) * 7)
        for index in range(7):
            key = f"item{index}-negative"
            self.job(key, "failed")
            self.attempt(key, 110 + index, "invalid")
        self.job("`\n" + PRIVATE, "failed")
        self.attempt("`\n" + PRIVATE, 140, "blocked")
        rows, text = self.summary()
        self.assertEqual(rows["과학적 음성 보고"], (0, 0))
        self.assertIn("(ID 미상), `item6-negative`(미해결), `item5-negative`(미해결), "
                      "`item4-negative`(미해결) 외 4건", text)
        self.assertNotIn("item3-negative", text)
        self.assertNotIn("메인 해석", text)
