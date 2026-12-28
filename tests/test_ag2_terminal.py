"""Synthetic Codex state and rollouts only."""

from contextlib import closing
from dataclasses import FrozenInstanceError
import json
import os
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

from ag2_research.terminal import Terminal, read_terminal


REFUSAL = ('The upstream model refused this request (upstream ended the turn with '
           'stop_reason "refusal", category="bio").')
COMPACT = ("Error running remote compact task: unexpected status 403 Forbidden: Antigravity ACP "
           "refuses memory, automatic compaction, combo and fallback requests., url: synthetic")


def event(kind, turn="turn", **fields):
    return dict(type="event_msg", payload=dict(type=kind, turn_id=turn, **fields))


def transport(code, message="", tag="http_connection_failed", **fields):
    return dict(message=message, codex_error_info={tag: dict(http_status_code=code, **fields)})


class TerminalTests(unittest.TestCase):
    def setUp(self):
        base = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.root = base / "project"
        self.root.mkdir()
        self.home = base / "local #1" / ".codex"
        self.enterContext(patch.dict(os.environ, CODEX_HOME=str(self.home), HOME=str(base)))
        self.path = self.home / "sessions" / "date" / "rollout.jsonl"
        self.path.parent.mkdir(parents=True)
        self.meta = dict(type="session_meta", payload=dict(id="agent", cwd=str(self.root)))
        self.state = self.home / "state_5.sqlite"
        with closing(sqlite3.connect(self.state)) as db:
            db.execute("CREATE TABLE threads(id TEXT PRIMARY KEY, cwd TEXT, rollout_path TEXT)")
        self.index(self.path)

    def index(self, path, cwd=None):
        with closing(sqlite3.connect(self.state)) as db, db:
            db.execute("INSERT OR REPLACE INTO threads VALUES ('agent', ?, ?)",
                       (str(cwd or self.root), str(path)))

    def write(self, *rows):
        self.path.write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")

    def read(self, *rows):
        self.write(self.meta, event("task_started"), *rows)
        return read_terminal(self.root, "agent")

    def finish(self, error):
        return self.read(event("task_complete", error=error))

    def test_latest_matching_turn_only(self):
        previous = event("task_complete", error=transport(429))
        start = event("task_started", "new")
        self.assertEqual(self.read(previous, start, previous), Terminal("running", "new"))
        self.assertEqual(self.read(previous, start, event("turn_aborted", "new")), Terminal("aborted", "new"))
        self.assertEqual(self.read(start, event("task_complete", "new"), event("turn_aborted")),
                         Terminal("returned", "new"))
        self.write(self.meta, previous)
        self.assertEqual(read_terminal(self.root, "agent"), Terminal("unknown"))

    def test_chat_tool_and_standalone_errors_are_not_evidence(self):
        noise = [
            dict(type="response_item", payload=event("task_complete", error=transport(503))["payload"]),
            dict(type="response_item", payload=dict(type="function_call_output", output=REFUSAL)),
            event("error", **transport(429)), event("agent_message", message=REFUSAL),
        ]
        self.assertEqual(self.read(*noise), Terminal("running", "turn"))
        done = event("task_complete", error=None, last_agent_message=REFUSAL)
        self.assertEqual(self.read(*noise, done), Terminal("returned", "turn"))

    def test_refusal_requires_native_stop_reason(self):
        result = self.finish(dict(message=REFUSAL, codex_error_info="invalid_prompt"))
        self.assertEqual(result, Terminal("refused", "turn"))
        for message in ("safety: refused", "The upstream model refused this request",
                        "file contents: " + REFUSAL, REFUSAL.replace('"refusal"', '"content_filter"')):
            self.assertEqual(self.finish(dict(message=message, codex_error_info="invalid_prompt")).kind,
                             "unknown")
        self.assertNotIn("turn", repr(result))
        with self.assertRaises(FrozenInstanceError):
            result.kind = "returned"

    def test_service_status_and_explicit_retry_delay(self):
        limited = transport(429, "exceeded retry limit, last status: 429 Too Many Requests",
                            "response_too_many_failed_attempts")
        self.assertEqual(self.finish(limited), Terminal("service", "turn", 429))
        self.assertEqual(self.finish(transport(503, "Retry-After: 12", "response_stream_disconnected")),
                         Terminal("service", "turn", 503, 12))
        self.assertEqual(self.finish(transport(500, retry_after=8)), Terminal("service", "turn", 500, 8))
        self.assertEqual(self.finish(transport(None, tag="response_stream_connection_failed")),
                         Terminal("service", "turn"))

    def test_only_remote_compact_403_is_service(self):
        self.assertEqual(self.finish(transport(403, COMPACT)), Terminal("service", "turn", 403))
        self.assertEqual(self.finish(transport(None, "403 Forbidden")).kind, "unknown")
        for message in ("403 Forbidden", "tool error: " + COMPACT, "access denied", "retry 429"):
            self.assertEqual(self.finish(transport(403, message)), Terminal("unknown", "turn", 403))

    def test_ambiguous_and_malformed_errors(self):
        for error in ("refused", {}, False, dict(message="GEO download HTTP 503"),
                      dict(message="tool failed", codex_error_info={"tool": {"http_status_code": 429}}),
                      dict(message=123), transport("429"), transport(400, REFUSAL)):
            self.assertEqual(self.finish(error).kind, "unknown")

    def test_malformed_log_cannot_replay_a_success(self):
        for row in ([], None, {}, event("task_started", " "), event("task_complete", None),
                    event("turn_aborted", 1), dict(type="event_msg", payload=[])):
            self.assertEqual(self.read(event("task_complete"), row), Terminal("unknown"))
        self.read(event("task_complete"))
        with self.path.open("ab") as stream:
            stream.write(b'{"type":')
        self.assertEqual(read_terminal(self.root, "agent"), Terminal("unknown"))

    def test_both_identities_and_exact_cwd_required(self):
        start = event("task_started")
        for header in ((), (dict(type="session_meta", payload=dict(id="other", cwd=str(self.root))),),
                       (dict(type="session_meta", payload=dict(id="agent", cwd=str(self.root / "sub"))),),
                       (self.meta, self.meta)):
            self.write(*header, start)
            self.assertEqual(read_terminal(self.root, "agent"), Terminal("unknown"))
        self.write(self.meta, start)
        self.assertEqual(read_terminal(self.root, "missing"), Terminal("unknown"))
        self.index(self.path, self.root / "sub")
        self.assertEqual(read_terminal(self.root, "agent"), Terminal("unknown"))

    def test_archive_and_default_home(self):
        self.path = self.home / "archived_sessions" / "saved.jsonl"
        self.path.parent.mkdir()
        self.index(self.path)
        del os.environ["CODEX_HOME"]
        os.environ["HOME"] = str(self.home.parent)
        self.assertEqual(self.read(), Terminal("running", "turn"))

    def test_live_wal_visible_and_closed_wal_creates_no_sidecars(self):
        self.index(self.path, self.root / "old")
        with closing(sqlite3.connect(self.state)) as writer:
            writer.execute("PRAGMA journal_mode=WAL")
            with writer:
                writer.execute("UPDATE threads SET cwd=?", (str(self.root),))
            with patch("sqlite3.connect", wraps=sqlite3.connect) as connect:
                self.assertEqual(self.read(), Terminal("running", "turn"))
                connect.assert_called_once_with(self.state.as_uri() + "?mode=ro", uri=True)
        before = self.state.read_bytes()
        self.assertEqual(read_terminal(self.root, "agent"), Terminal("running", "turn"))
        self.assertEqual(self.state.read_bytes(), before)
        self.assertEqual(list(self.home.glob("state_5.sqlite*")), [self.state])

    def test_no_linked_or_outside_rollouts(self):
        self.assertEqual(self.read(), Terminal("running", "turn"))
        folder = self.path.parent
        outside = self.home / "sessions-other" / self.path.name
        outside.parent.mkdir()
        outside.write_bytes(self.path.read_bytes())
        (folder / "link").symlink_to(self.path)
        (folder / "parent").symlink_to(folder, target_is_directory=True)
        (folder / "copy").write_bytes(self.path.read_bytes())
        (folder / "hard").hardlink_to(folder / "copy")
        traversal = folder / ".." / ".." / outside.relative_to(self.home)
        for path in (outside, traversal, folder / "link", folder / "parent" / self.path.name,
                     folder / "hard", folder / "missing", folder):
            with self.subTest(path=path.relative_to(self.home)):
                self.index(path)
                self.assertEqual(read_terminal(self.root, "agent"), Terminal("unknown"))

    def test_unavailable_or_linked_database(self):
        self.read()
        moved = self.state.rename(self.home / "moved")
        self.assertEqual(read_terminal(self.root, "agent"), Terminal("unknown"))
        self.assertFalse(self.state.exists())
        self.state.symlink_to(moved)
        self.assertEqual(read_terminal(self.root, "agent"), Terminal("unknown"))
