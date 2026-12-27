"""Attach the existing AG2 reporter and coordinator lock to a manual Codex resume.

Run with /usr/bin/python3.9 (pidfd support). Never starts, stops or prompts Codex.
The regular ag2_session.sh launcher already supplies both of these services.
"""
import fcntl
import os
from pathlib import Path
import select
import subprocess
import sys


def supervise(pidfd, command, **kwargs):
    with subprocess.Popen(command, **kwargs) as reporter:
        try:
            with os.fdopen(os.pidfd_open(reporter.pid), 'rb', buffering=0) as child:
                ready, _, _ = select.select([pidfd, child], [], [])
                if pidfd not in ready:
                    raise RuntimeError(f"Reporter exited unexpectedly ({reporter.wait()})")
        finally:
            if reporter.poll() is None:
                reporter.terminate()
                try:
                    reporter.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    reporter.kill()
                    reporter.wait()


def main():
    _, pid, thread, interpreter = sys.argv
    root = Path(__file__).resolve().parents[1]
    if root.name != 'ag2_output_discover_dist' or root != Path.cwd():
        raise SystemExit('Unexpected project root')
    os.umask(0o077)
    proc = Path('/proc') / str(int(pid))
    try:
        pidfd = os.pidfd_open(int(pid))
    except ProcessLookupError:
        return
    try:
        if (proc / 'cwd').resolve() != root or proc.stat().st_uid != os.getuid():
            raise SystemExit('Wrong project or owner')
        args = (proc / 'cmdline').read_bytes().rstrip(b'\0').split(b'\0')
        if not args or os.path.basename(args[0]) != b'codex' or b'resume' not in args or thread.encode() not in args:
            raise SystemExit('Not the requested Codex resume process')
        with (root / '.coordinator.lock').open('r+') as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                raise SystemExit(73)
            if select.select([pidfd], [], [], 0)[0]:
                return
            src = root.parents[1] / 'distributed_agent' / 'src'
            env = dict(os.environ, PYTHONPATH=str(src), PYTHONNOUSERSITE='1')
            with (root / 'reports' / 'reporter.log').open('a') as log:
                supervise(pidfd, [interpreter, '-B', '-m', 'ag2_research.reporter'],
                          stdin=subprocess.DEVNULL, stdout=log, stderr=log, env=env)
    finally:
        os.close(pidfd)


if __name__ == '__main__':
    main()
