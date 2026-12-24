"""Generate a local summary every 12 hours while the interactive coordinator is alive."""

import os
import sqlite3
import time
from pathlib import Path

from .queue import Queue


def main():
    parent = os.getppid()
    queue = Queue(Path.cwd())
    while os.getppid() == parent and parent > 1:
        try:
            result = queue.report()
            if "path" in result:
                print(result["path"], flush=True)
                continue
            delay = max(1, result["next_report_utc_epoch"] - time.time())
        except (OSError, ValueError, sqlite3.Error) as exc:
            print(type(exc).__name__, flush=True)
            delay = 3600
        time.sleep(delay)


if __name__ == "__main__":
    main()
