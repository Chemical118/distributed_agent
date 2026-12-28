"""Ticket-independent human steps. Only the native coordinator sends questions."""

import json
import os
from pathlib import Path
import secrets
import stat

from .policy import identity, inside


STEPS = {
    "captcha": "사람 확인(CAPTCHA)",
    "mfa": "다단계 인증",
    "login": "본인 로그인",
    "email": "이메일 확인",
    "signature": "본인 서명",
    "institution": "기관 승인 확인",
    "consent": "추가 동의 검토",
    "missing_info": "필수 정보 직접 확인",
    "decision": "승인 범위를 벗어난 요청 검토",
}
BROWSER = {"captcha", "mfa", "login", "email"}
WORKER_GUIDE = """
If a source requests a human step, save progress, write access.json in your
assigned folder and stop. Do this even for optional sources. Include exactly
dataset_id and scope (public local identifiers, letters/digits/._- only) and
kind (captcha, mfa, login, email, signature, institution, consent, missing_info,
decision). For ordinary registration or an application use kind application
and hand off to the coordinator. Never include credentials, a URL or personal
information. No report files are needed until resumption. If resuming in the
same folder after a confirmed application, remove the obsolete marker first.
"""


def install(db):
    """Provision only on project creation or explicit policy upgrade."""
    db.execute("""CREATE TABLE IF NOT EXISTS access_questions(
        request_id TEXT PRIMARY KEY, dataset_id TEXT NOT NULL, scope TEXT NOT NULL,
        kind TEXT NOT NULL, created_at INTEGER NOT NULL, vm_tab TEXT,
        asked_at INTEGER, decision TEXT CHECK(decision IN ('granted','denied')),
        decided_at INTEGER
    )""")
    db.execute("""CREATE UNIQUE INDEX IF NOT EXISTS one_open_access_question
        ON access_questions(dataset_id,scope,kind) WHERE decision IS NULL""")
    db.execute("""CREATE TABLE IF NOT EXISTS access_main_steps(
        request_id TEXT NOT NULL REFERENCES access_questions(request_id),
        step TEXT NOT NULL, resumed_at INTEGER, PRIMARY KEY(request_id,step)
    )""")
    db.execute("""CREATE TABLE IF NOT EXISTS access_workers(
        ticket TEXT PRIMARY KEY REFERENCES attempts(ticket),
        request_id TEXT NOT NULL REFERENCES access_questions(request_id)
    )""")
    db.execute("""CREATE TABLE IF NOT EXISTS application_submissions(
        submission_id TEXT PRIMARY KEY, dataset_id TEXT NOT NULL, scope TEXT NOT NULL,
        procedure TEXT NOT NULL, created_at INTEGER NOT NULL, receipt TEXT,
        checked_at INTEGER
    )""")
    db.execute("""CREATE UNIQUE INDEX IF NOT EXISTS one_application
        ON application_submissions(dataset_id,scope,procedure)
        WHERE receipt IS NULL OR receipt='received'""")


def enabled(db):
    return db.execute("""SELECT 1 FROM sqlite_master
                         WHERE type='table' AND name='access_questions'""").fetchone() is not None


def require_enabled(db):
    if not enabled(db):
        raise ValueError("upgrade the distributed workspace before requesting human steps")


def _fields(pairs):
    if len(pairs) != len(dict(pairs)):
        raise ValueError("duplicate access field")
    return dict(pairs)


def read_object(path: Path):
    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as stream:
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_size > 4096:
            raise ValueError("expected a small regular JSON file")
        raw = stream.read(4097)
    if len(raw) > 4096:
        raise ValueError("oversized JSON file")
    result = json.loads(raw.decode("utf-8"), object_pairs_hook=_fields)
    if type(result) is not dict:
        raise ValueError("expected a JSON object")
    return result


def marker(root, row):
    path = inside(root, f"experiments/{row['task']}/{row['number']}/access.json")
    try:
        info = read_object(path)
    except FileNotFoundError:
        return None
    if info.keys() != {"dataset_id", "scope", "kind"} or info["kind"] not in (*STEPS, "application"):
        raise ValueError("invalid human step")
    return {k: identity(v) for k, v in info.items()}


def question(db, request_id):
    require_enabled(db)
    row = db.execute("SELECT * FROM access_questions WHERE request_id=?", (identity(request_id),)).fetchone()
    if not row:
        raise ValueError("unknown access question")
    return row


def pending_worker(db, ticket):
    if enabled(db):
        return db.execute("""SELECT q.* FROM access_workers w JOIN access_questions q USING(request_id)
            JOIN attempts a USING(ticket) WHERE w.ticket=? AND a.ended IS NULL""", (ticket,)).fetchone()


def register(db, *, dataset_id, scope, kind, now, ticket=None, step=None):
    """Serialize one unanswered question for all work with exactly the same scope."""
    require_enabled(db)
    dataset_id, scope = identity(dataset_id), identity(scope)
    if kind not in STEPS or (ticket is None) == (step is None):
        raise ValueError("one main step or one worker required")
    existing = db.execute("""SELECT * FROM access_questions
        WHERE dataset_id=? AND scope=? AND kind=? AND decision IS NULL""", (dataset_id, scope, kind)).fetchone()
    key = existing["request_id"] if existing else "ask-" + secrets.token_hex(12)
    if not existing:
        db.execute("""INSERT INTO access_questions(request_id,dataset_id,scope,kind,created_at)
                      VALUES(?,?,?,?,?)""", (key, dataset_id, scope, kind, now))
    if step is not None:
        db.execute("INSERT OR IGNORE INTO access_main_steps(request_id,step) VALUES(?,?)", (key, identity(step)))
    else:
        prior = pending_worker(db, ticket)
        if prior and prior["request_id"] != key:
            raise ValueError("worker already waiting on a different question")
        db.execute("INSERT OR IGNORE INTO access_workers(ticket,request_id) VALUES(?,?)", (ticket, key))
    return question(db, key), existing is None


def describe(q):
    return {k: q[k] for k in ("request_id", "dataset_id", "scope", "kind")}


def needs_vm(q):
    return q["kind"] in BROWSER and q["vm_tab"] is None


def prompt(q, *, new=True):
    info = describe(q)
    if q["decision"]:
        raise ValueError("access question already closed")
    if q["asked_at"] is not None:
        return dict(info, state="blocked", action="wait_for_access")
    if not new:
        return dict(info, action="check_access_question")
    if needs_vm(q):
        return dict(info, action="prepare_vm", question_required=True)
    title = f"{q['dataset_id']} ({q['scope']}) 자료에 {STEPS[q['kind']]} 단계가 필요합니다. "
    if q["vm_tab"]:
        title += f"Windows VM의 Chrome 탭 {q['vm_tab']}에서 직접 진행해 주세요. "
    elif q["vm_tab"] == "":
        title += "VM에 인증 화면을 준비할 수 없었습니다. 공식 사이트에서 직접 처리할 수 있는지 알려 주세요. "
    title += "인증정보는 보내지 마세요. 이 자료를 어떻게 처리할까요?"
    options = ["직접 처리 완료", "나중에 진행", "해당 자료 제외"]
    if q["kind"] in {"institution", "decision", "consent", "signature", "missing_info"} or q["vm_tab"] == "":
        options = ["나중에 진행", "직접 처리 완료", "해당 자료 제외"]
    return dict(info, action="request_user_input_async",
                request_user_input_async={"questions": [{"title": title, "options": options}]})


def prepare(db, key, vm_tab=None, unavailable=False):
    row = question(db, key)
    if vm_tab is not None and unavailable:
        raise ValueError("choose a tab or mark VM unavailable")
    if row["asked_at"] is None and row["decision"] is None and (vm_tab is not None or unavailable):
        db.execute("UPDATE access_questions SET vm_tab=? WHERE request_id=?",
                   (identity(vm_tab) if vm_tab is not None else "", key))
        row = question(db, key)
    return prompt(row)


def pending(db):
    """Keep unsent questions and verified main continuations visible across restarts."""
    actions, waiting, resumes = [], [], []
    for q in db.execute("SELECT * FROM access_questions WHERE decision IS NULL ORDER BY rowid"):
        if q["asked_at"] is None:
            actions.append(dict(describe(q), action="prepare_vm" if needs_vm(q) else "request_user_input_async"))
    for row in db.execute("""SELECT q.*,s.step FROM access_questions q JOIN access_main_steps s USING(request_id)
            WHERE q.asked_at IS NOT NULL AND s.resumed_at IS NULL
            AND (q.decision IS NULL OR q.decision='granted') ORDER BY s.rowid"""):
        dest = resumes if row["decision"] == "granted" else waiting
        dest.append(dict(describe(row), origin="main", task=row["step"],
                         state="ready" if row["decision"] else "blocked"))
    for row in db.execute("""SELECT q.*,a.task FROM access_questions q JOIN access_workers w USING(request_id)
            JOIN attempts a USING(ticket) WHERE a.ended IS NULL AND q.asked_at IS NOT NULL"""):
        actions.append(dict(describe(row), action="check_access_worker", task=row["task"]))
    applications = [dict(r) for r in db.execute("""SELECT submission_id,dataset_id,scope,procedure
        FROM application_submissions a WHERE receipt IS NULL AND NOT EXISTS (
            SELECT 1 FROM access_questions q WHERE q.dataset_id=a.dataset_id AND q.scope=a.scope
            AND q.decision='denied') ORDER BY a.rowid""")]
    return actions, waiting, resumes, applications


def reserve_application(db, dataset_id, scope, procedure, now, receipt="not_submitted"):
    """A crash following submission requires a receipt check before any new send."""
    prior = db.execute("""SELECT submission_id FROM application_submissions
        WHERE dataset_id=? AND scope=? AND procedure=? AND (receipt IS NULL OR receipt='received')""",
        (dataset_id, scope, procedure)).fetchone()
    if prior:
        key = prior[0]
    else:
        key = "application-" + secrets.token_hex(12)
        db.execute("""INSERT INTO application_submissions(submission_id,dataset_id,scope,procedure,created_at)
                      VALUES(?,?,?,?,?)""", (key, dataset_id, scope, procedure, now))
    if receipt == "submitted":
        db.execute("""UPDATE application_submissions SET receipt='received', checked_at=?
            WHERE submission_id=? AND receipt IS NULL""", (now, key))
    action = "check_status" if prior or receipt != "not_submitted" else "submit_application"
    return {"action": action, "submission_id": key}
