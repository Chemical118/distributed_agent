"""Read the latest native Codex turn without retaining conversation content."""

from contextlib import closing, ExitStack
from dataclasses import dataclass, field
import json
import os
from pathlib import Path
import re
import sqlite3
import stat


@dataclass(frozen=True)
class Terminal:
    kind: str
    turn_id: str = field(default="", repr=False)
    code: int | None = None
    retry_after: int | None = None


_TRANSPORT = {
    "http_connection_failed", "response_stream_connection_failed",
    "response_stream_disconnected", "response_too_many_failed_attempts",
}
_REFUSAL = re.compile(
    r"(?:the upstream model refused this request \()?upstream ended (?:the turn )?with "
    r"""stop_reason\s*[:=]?\s*["']refusal["']""", re.IGNORECASE,
)
_COMPACT = re.compile(r"Error running remote compact task: unexpected status 403 Forbidden\b", re.I)
_RETRY = re.compile(r"\bretry-after:\s*([0-9]{1,9})(?=\s|[,;]|$)", re.I)


def _complete(turn: str, error) -> Terminal:
    if error is None:
        return Terminal("returned", turn)
    unknown = Terminal("unknown", turn)
    if not isinstance(error, dict) or not isinstance(error.get("message", ""), str):
        return unknown

    message = error.get("message", "").strip()
    info = error.get("codex_error_info")
    if info in (None, "invalid_prompt") and (
        error.get("stop_reason") == "refusal" or _REFUSAL.match(message)
    ):
        return Terminal("refused", turn)

    # Only native transport variants supply a status.
    details = {}
    if isinstance(info, dict) and len(info) == 1:
        tag, details = next(iter(info.items()))
        if tag not in _TRANSPORT or not isinstance(details, dict):
            return unknown
    elif info not in ("server_overloaded", "internal_server_error"):
        return unknown
    code = details.get("http_status_code")
    if code is None:
        # A transport error with only a free-form diagnostic cannot
        # establish a specific status or a safe retry.
        if message and isinstance(info, dict) and tag == "http_connection_failed":
            return unknown
    else:
        if type(code) is not int or not 100 <= code <= 599:
            return unknown
        if code != 429 and code < 500 and not (code == 403 and _COMPACT.match(message)):
            return Terminal("unknown", turn, code)

    delay = details.get("retry_after", error.get("retry_after"))
    if delay is None and (header := _RETRY.search(message)):
        delay = int(header[1])
    return Terminal("service", turn, code, delay if type(delay) is int and delay >= 0 else None)


def _events(lines, cwd: str, agent: str) -> Terminal:
    header = json.loads(next(lines, ""))
    if not isinstance(header, dict) or header.get("type") != "session_meta":
        return Terminal("unknown")
    meta = header.get("payload")
    if not isinstance(meta, dict) or meta.get("id") != agent or meta.get("cwd") != cwd:
        return Terminal("unknown")

    result = Terminal("unknown")
    for line in lines:
        row = json.loads(line)
        if not isinstance(row, dict) or not isinstance(row.get("type"), str) or row["type"] == "session_meta":
            return Terminal("unknown")
        if row["type"] != "event_msg":
            continue
        payload = row.get("payload")
        if not isinstance(payload, dict) or not isinstance(payload.get("type"), str):
            return Terminal("unknown")
        event = payload["type"]
        if event not in ("task_started", "task_complete", "turn_aborted"):
            continue
        turn = payload.get("turn_id")
        if not isinstance(turn, str) or not turn.strip():
            return Terminal("unknown")
        if event == "task_started":
            result = Terminal("running", turn)
        elif turn != result.turn_id:
            continue
        elif event == "turn_aborted":
            result = Terminal("aborted", turn)
        else:
            result = _complete(turn, payload.get("error"))
    return result


def _regular(info: os.stat_result) -> bool:
    return stat.S_ISREG(info.st_mode) and info.st_nlink == 1


def _state_files(state: Path) -> dict:
    files = {"": state.lstat()}
    for suffix in ("-wal", "-shm", "-journal"):
        try:
            files[suffix] = state.with_name(state.name + suffix).lstat()
        except FileNotFoundError:
            pass
    if not all(map(_regular, files.values())) or ("-wal" in files) != ("-shm" in files):
        raise ValueError
    return {suffix: (s.st_ino, s.st_size, s.st_ctime_ns) for suffix, s in files.items()}


def _rollout(state: Path, cwd: str, agent: str) -> Path:
    files = _state_files(state)
    # Even mode=ro can create WAL sidecars. Use immutable only for a stable
    # standalone file, never when committed rows could be in a live WAL.
    standalone = len(files) == 1
    uri = state.as_uri() + "?mode=ro" + ("&immutable=1" if standalone else "")
    with closing(sqlite3.connect(uri, uri=True)) as db:
        db.execute("PRAGMA query_only = ON")
        rows = db.execute("SELECT cwd,rollout_path FROM threads WHERE id=?", (agent,)).fetchmany(2)
    if standalone and _state_files(state) != files:
        raise ValueError
    if len(rows) != 1 or rows[0][0] != cwd or not isinstance(rows[0][1], str):
        raise ValueError
    return Path(rows[0][1])


def read_terminal(root: Path, agent: str) -> Terminal:
    """Return unknown if the local thread, rollout or turn cannot be verified."""
    unknown = Terminal("unknown")
    if not isinstance(agent, str) or not agent.strip():
        return unknown
    try:
        cwd = str(root.absolute())
        home = Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex").absolute()
        if home.resolve(strict=True) != home:
            return unknown
        path = _rollout(home / "state_5.sqlite", cwd, agent)
        parts = path.relative_to(home).parts
        if len(parts) < 2 or parts[0] not in ("sessions", "archived_sessions") or ".." in parts:
            return unknown
        # Pin each directory so a replaced parent cannot redirect the final open.
        with ExitStack() as stack:
            parent = None
            for directory in (home, *parts[:-1]):
                parent = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent)
                stack.callback(os.close, parent)
            fd = os.open(parts[-1], os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent)
            stack.callback(os.close, fd)
            if not _regular(os.fstat(fd)):
                return unknown
            with open(fd, encoding="utf-8", closefd=False) as lines:
                return _events(lines, cwd, agent)
    except (OSError, ValueError, RuntimeError, sqlite3.Error):
        return unknown
