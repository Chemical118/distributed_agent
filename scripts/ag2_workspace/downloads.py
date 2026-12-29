#!/usr/bin/env python3
"""Public download storage for two independent projects. No model calls."""

import argparse
import csv
import fcntl
import hashlib
import importlib.util
import ipaddress
import json
import os
import re
import shutil
import signal
import socket
import sqlite3
import stat
import subprocess
import sys
import tempfile
import time
from collections import Counter
from contextlib import closing, contextmanager
from pathlib import Path
from urllib.parse import unquote, urljoin, urlsplit

import requests

# Also runs in Python isolated mode under the user service.
_spec = importlib.util.spec_from_file_location(
    "ag2_retention", Path(__file__).with_name("retention.py")
)
retention = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(retention)

PROJECTS = {
    "ag_toy": "ag2_output_discovery",
    "ag_toy_dist_run": "ag2_output_discover_dist",
}
WORK = Path(__file__).resolve().parents[3]
SHARED = "shared"
TTL = 48 * 3600
FREE = 20 * 2**30
CHUNK = 4 * 2**20
SCHEMA = """
CREATE TABLE IF NOT EXISTS objects(
  key TEXT PRIMARY KEY, rel TEXT UNIQUE NOT NULL, url TEXT NOT NULL,
  version TEXT NOT NULL, size INTEGER NOT NULL, identity TEXT NOT NULL,
  sha256 TEXT, validator TEXT, used REAL NOT NULL, state TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS pins(key TEXT, holder TEXT, PRIMARY KEY(key, holder));
CREATE TABLE IF NOT EXISTS events(
  at REAL, key TEXT, action TEXT, bytes INTEGER, detail TEXT
);
CREATE TABLE IF NOT EXISTS settings(k TEXT PRIMARY KEY, v TEXT NOT NULL);
"""


def fingerprint(st):
    return f"{st.st_dev}:{st.st_ino}:{st.st_size}:{st.st_mtime_ns}:{st.st_ctime_ns}"


def latest(st):
    return max(st.st_atime, st.st_mtime, st.st_ctime)


def digest(path):
    with path.open("rb") as src:
        return hashlib.file_digest(src, "sha256").hexdigest()


def mkdir(path):
    path.mkdir(mode=0o700, exist_ok=True, parents=True)
    if path.resolve() != path or not path.is_dir() or path.stat().st_uid != os.getuid():
        raise ValueError("unexpected directory or owner")
    return path


def atomic(path, data):
    with tempfile.NamedTemporaryFile("w", dir=path.parent, delete=False) as tmp:
        json.dump(data, tmp, ensure_ascii=False)
        tmp.flush()
        os.fsync(tmp.fileno())
    os.replace(tmp.name, path)


@contextmanager
def lock(path, wait=True):
    # Stable lock files. A waiter must never lock a different inode.
    fd = os.open(path, os.O_CREAT | os.O_NOFOLLOW | os.O_RDWR, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | (0 if wait else fcntl.LOCK_NB))
        yield
    finally:
        os.close(fd)


def public_url(url, *, redirect=False):
    u = urlsplit(url)
    if (
        u.scheme != "https"
        or not u.hostname
        or u.username is not None
        or u.password is not None
        or u.port not in (None, 443)
        or u.fragment
        or re.search(r"[\x00-\x20\\]", url)
        or (
            not redirect
            and re.search(
                r"(?i)(token|signature|credential|[?&](?:key|auth|pass|sig|x-amz-|x-goog-))",
                "?" + unquote(u.query),
            )
        )
    ):
        raise ValueError("use an unsigned public HTTPS source")
    return url


@contextmanager
def get(url, headers):
    """No cookies, API tokens, login, netrc or credentials across redirects."""
    public_url(url)
    with requests.Session() as s:
        s.trust_env = False
        for _ in range(6):
            host = urlsplit(public_url(url, redirect=True)).hostname
            ips = socket.getaddrinfo(host, 443, type=socket.SOCK_STREAM)
            if not ips or any(not ipaddress.ip_address(i[4][0]).is_global for i in ips):
                raise ValueError("public hosts only")
            s.cookies.clear()
            with s.get(
                url,
                headers={"Accept-Encoding": "identity", **headers},
                timeout=(10, 90),
                stream=True,
                allow_redirects=False,
            ) as r:
                if r.is_redirect:
                    url = urljoin(url, r.headers["Location"])
                    continue
                if r.status_code not in (200, 206):
                    raise ValueError(f"source unavailable (HTTP {r.status_code})")
                if (
                    r.headers.get("Content-Encoding", "identity") != "identity"
                    or "html" in r.headers.get("Content-Type", "").lower()
                ):
                    raise ValueError("unexpected encoding or browser page")
                yield r
                return
    raise ValueError("too many redirects")


def length(r, offset=0):
    if r.status_code == 206:
        m = re.fullmatch(r"bytes (\d+)-(\d+)/(\d+)", r.headers.get("Content-Range", ""))
        if not m or int(m[1]) != offset or not offset <= int(m[2]) < int(m[3]):
            raise ValueError("invalid range")
        return int(m[3])
    if offset or int(r.headers.get("Content-Length", 0)) <= 0:
        raise ValueError("no reliable file size")
    return int(r.headers["Content-Length"])


def validator(headers):
    etag = headers.get("ETag", "")
    return etag if etag.startswith('"') else headers.get("Last-Modified", "")


def regular(path):
    st = path.lstat()
    if (
        not stat.S_ISREG(st.st_mode)
        or st.st_uid != os.getuid()
        or st.st_nlink != 1
        or path.resolve() != path
    ):
        raise ValueError("not an owned regular file with a unique path")
    return st


def relative(name):
    p = Path(name)
    if (
        not name
        or p.is_absolute()
        or ".." in p.parts
        or str(p) != name
        or not p.parts
        or any(c in name for c in "*?[]\\\n\r\t")
        or any(s.startswith(".") for s in p.parts)
    ):
        raise ValueError("expected a single relative download path")
    return p


class Store:
    fingerprint = staticmethod(fingerprint)
    length = staticmethod(length)

    def __init__(self, work, scope, *, create=False):
        self.scope = scope
        self.review = None
        self.project = None
        self.work = work
        if scope == SHARED:
            link = work / "shared_data"
            if not link.is_dir():
                raise ValueError("shared_data is not mounted")
            self.root = link.resolve(strict=True)
            self.admin = self.root
            self.files = self.root / "public"
        else:
            folder = work / "research" / PROJECTS[scope]
            self.project = folder
            if folder.resolve() != folder:
                raise ValueError("unexpected project link")
            self.root = (folder / "data").resolve(strict=True)
            self.admin = self.root / ".downloads"
            self.files = self.root / "downloads"
        if not self.root.is_dir() or self.root.stat().st_uid != os.getuid():
            raise ValueError("wrong data root")
        self.db = self.admin / "catalog.sqlite3"
        self.staging = self.admin / "staging"
        self.locks = self.admin / "locks"
        if create:
            for p in (self.admin, self.files, self.staging, self.locks):
                mkdir(p)
            if self.db.is_symlink():
                raise ValueError("unexpected catalog link")
            with closing(sqlite3.connect(self.db)) as db, db:
                db.executescript(SCHEMA)
                db.execute(
                    "INSERT OR IGNORE INTO settings VALUES('root',?)", (str(self.root),)
                )
                db.execute(
                    "INSERT OR IGNORE INTO settings VALUES('holder',?)",
                    (os.urandom(16).hex(),),
                )
        regular(self.db)
        with self.conn() as db:
            values = dict(db.execute("SELECT k,v FROM settings"))
            if values["root"] != str(self.root):
                raise ValueError("changed data root")
            self.holder = values["holder"]
        for p in (self.files, self.staging, self.locks):
            if p.resolve(strict=True) != p:
                raise ValueError("linked cache directory")

    @contextmanager
    def conn(self):
        with (
            closing(
                sqlite3.connect(self.db.as_uri() + "?mode=rw", uri=True, timeout=30)
            ) as db,
            db,
        ):
            db.row_factory = sqlite3.Row
            yield db

    def item(self, key):
        with self.conn() as db:
            return db.execute("SELECT * FROM objects WHERE key=?", (key,)).fetchone()

    def mutex(self, key, wait=True):
        if not re.fullmatch("[a-f0-9]{64}", key):
            raise ValueError("bad key")
        return lock(self.locks / key, wait)

    def path(self, row):
        p = self.root / relative(row["rel"])
        if p.resolve() != p:
            raise ValueError("linked object")
        return p

    @staticmethod
    def event(db, key, action, size, detail=""):
        db.execute(
            "INSERT INTO events VALUES(?,?,?,?,?)",
            (time.time(), key, action, size, detail),
        )

    def use(self, holder, key, *, pin=None, checksum=None, verify=False):
        with self.mutex(key):
            return self._use(holder, key, pin, checksum, verify)

    def _use(self, holder, key, pin, checksum=None, verify=False):
        row = self.item(key)
        if not row or row["state"] not in ("ready", "released", "restored"):
            raise ValueError("object not available")
        p = self.path(row)
        if fingerprint(regular(p)) != row["identity"]:
            raise ValueError("file identity changed")
        if checksum and row["sha256"] != checksum:
            raise ValueError("wrong checksum for requested version")
        if verify and (not row["sha256"] or digest(p) != row["sha256"]):
            raise ValueError("verification failed")
        with self.conn() as db:
            if pin is True:
                db.execute("INSERT OR IGNORE INTO pins VALUES(?,?)", (key, holder))
            if pin is False:
                db.execute("DELETE FROM pins WHERE key=? AND holder=?", (key, holder))
            db.execute("UPDATE objects SET used=? WHERE key=?", (time.time(), key))
            self.event(
                db,
                key,
                "reuse" if pin is None else ("pin" if pin else "unpin"),
                row["size"],
            )
        return {
            "key": key,
            "path": str(p),
            "bytes": row["size"],
            "sha256": row["sha256"],
            "reused": True,
        }

    def fetch(self, holder, url, version, *, checksum=None, pin=False):
        public_url(url)
        if checksum and not re.fullmatch("[a-f0-9]{64}", checksum):
            raise ValueError("expected a SHA-256")
        if not re.fullmatch(r"[\w.+-]{1,100}", version):
            raise ValueError("provide a stable public release identifier")
        key = hashlib.sha256((url + "\n" + version).encode()).hexdigest()
        # Private objects never migrate between teams. An already public blob
        # with the exact requested hash can also serve another public mirror.
        if checksum and self.scope == SHARED and self.item(key) is None:
            with self.conn() as db:
                matches = list(
                    db.execute(
                        "SELECT key FROM objects WHERE sha256=? AND state='ready'",
                        (checksum,),
                    )
                )
            for (blob,) in matches:
                try:
                    reused = self.use(
                        holder,
                        blob,
                        pin=True if pin else None,
                        checksum=checksum,
                        verify=True,
                    )
                except (FileNotFoundError, ValueError):
                    continue
                with self.conn() as db:
                    self.event(db, blob, "mirror", reused["bytes"], key)
                return reused
        name = re.sub(r"[^a-zA-Z0-9_.-]", "_", Path(urlsplit(url).path).name).lstrip(
            "."
        )
        name = name[-155:].lstrip(".") or "download"
        with self.mutex(key):
            row = self.item(key)
            if row and row["state"] == "ready":
                return self._use(holder, key, True if pin else None, checksum, True)
            if row and row["sha256"]:
                if checksum and checksum != row["sha256"]:
                    raise ValueError("use a distinct version for changed data")
                checksum = row["sha256"]
            final = mkdir(self.files / key) / name
            if final.is_symlink() or final.exists():
                raise ValueError("unregistered destination exists")
            part = self.staging / (key + ".part")
            note = self.staging / (key + ".json")
            offset, tag, total = 0, "", 0
            if part.is_symlink() or note.is_symlink():
                raise ValueError("staging link refused")
            if part.exists():
                size = regular(part).st_size
                if note.exists():
                    previous = json.loads(note.read_text())
                    tag, total = previous["validator"], previous["size"]
                    if tag and 0 < size < total:
                        offset = size
            headers = {"Range": f"bytes={offset}-", "If-Range": tag} if offset else {}
            with get(url, headers) as r:
                if r.status_code == 200:
                    offset = 0
                count = length(r, offset)
                ident = validator(r.headers)
                if offset and (ident != tag or count != total):
                    raise ValueError("source changed while resuming")
                self.preflight(count - offset)
                if not offset and part.exists():
                    part.unlink()
                atomic(
                    note,
                    {"validator": ident, "size": count, "url": url, "version": version},
                )
                # Allocate without extending the logical length used by the resume request.
                with part.open("ab" if offset else "xb") as dst:
                    with lock(self.locks / "reserve"):
                        allocated = os.fstat(dst.fileno()).st_blocks * 512
                        if shutil.disk_usage(part.parent).free < FREE + max(
                            0, count - allocated
                        ):
                            raise ValueError(
                                "insufficient space for file and 20 GiB reserve"
                            )
                        subprocess.run(
                            ["fallocate", "--keep-size", "-l", str(count), str(part)],
                            check=True,
                        )
                    for chunk in r.iter_content(CHUNK):
                        if dst.tell() + len(chunk) > count:
                            raise ValueError("excess response data")
                        dst.write(chunk)
                    dst.flush()
                    os.fsync(dst.fileno())
            if part.stat().st_size != count:
                raise ValueError("incomplete download")
            sha = digest(part)
            if checksum and checksum != sha:
                raise ValueError("unexpected file digest")
            part.chmod(0o400)
            os.replace(part, final)
            try:
                with self.conn() as db:
                    db.execute(
                        """INSERT OR REPLACE INTO objects VALUES(?,?,?,?,?,?,?,?,?,?)""",
                        (
                            key,
                            str(final.relative_to(self.root)),
                            url,
                            version,
                            count,
                            fingerprint(regular(final)),
                            sha,
                            ident,
                            time.time(),
                            "ready",
                        ),
                    )
                    if pin:
                        db.execute(
                            "INSERT OR IGNORE INTO pins VALUES(?,?)", (key, holder)
                        )
                    self.event(db, key, "download", count, "resumed" if offset else "")
            except BaseException:
                os.replace(final, part)
                part.chmod(0o600)
                raise
            note.unlink(missing_ok=True)
            return {
                "key": key,
                "path": str(final),
                "bytes": count,
                "sha256": sha,
                "reused": False,
            }

    def release(self, manifest, *, apply=False):
        """Accept explicit legacy receipts alongside independently discovered downloads."""
        if self.scope == SHARED:
            raise ValueError("legacy review belongs to an individual project")
        result = Counter()
        regular(manifest)
        with manifest.open(encoding="utf-8-sig", newline="") as src:
            records = csv.reader(src, delimiter="\t")
            if next(records, []) != ["path", "url"]:
                raise ValueError("expected header path TAB url")
            seen = set()
            batch = []
            for line in records:
                if len(line) != 2:
                    raise ValueError("expected two columns")
                rel, url = line
                if rel in seen:
                    raise ValueError("duplicate path in review")
                seen.add(rel)
                try:
                    path = self.root / relative(rel)
                    if any(
                        re.search(
                            r"(?i)(sealed|hold.?out|unopened|restricted|protected|private|blind|validation)",
                            x,
                        )
                        for x in Path(rel).parts
                    ) or path.is_relative_to(self.files):
                        raise ValueError("protected path")
                    public_url(url)
                    st = regular(path)
                    if not st.st_size:
                        raise ValueError("empty file")
                except (OSError, ValueError):
                    result["protected_or_missing"] += 1
                    continue
                key = hashlib.sha256(("local\n" + rel).encode()).hexdigest()
                result["reviewed"] += 1
                result["bytes"] += st.st_size
                batch.append(
                    (
                        key,
                        rel,
                        url,
                        "legacy",
                        st.st_size,
                        fingerprint(st),
                        None,
                        None,
                        latest(st),
                        "released",
                    )
                )
        if apply:
            with self.conn() as db:
                before = db.total_changes
                db.executemany(
                    """INSERT INTO objects VALUES(?,?,?,?,?,?,?,?,?,?)
                    ON CONFLICT(key) DO UPDATE SET identity=excluded.identity, used=excluded.used,
                    url=excluded.url, size=excluded.size, state='released'
                    WHERE objects.state='removed' AND objects.version='legacy'""",
                    batch,
                )
                result["registered"] = db.total_changes - before
        return dict(result)

    def protected(self, key):
        with self.conn() as db:
            return bool(db.execute("SELECT 1 FROM pins WHERE key=?", (key,)).fetchone())

    def stats(self):
        with self.conn() as db:
            rows = db.execute(
                "SELECT state, count(*) n, sum(size) bytes FROM objects GROUP BY state"
            )
            return {
                "free": shutil.disk_usage(self.root).free,
                "objects": [dict(r) for r in rows],
                "pinned": db.execute("SELECT count(DISTINCT key) FROM pins").fetchone()[
                    0
                ],
            }

    def registered_inputs(self):
        if self.scope != "ag_toy_dist_run":
            return set()
        parent = self.root.parent
        queue = parent / "database/jobs.sqlite3"
        protected = set()
        with closing(sqlite3.connect(queue.as_uri() + "?mode=ro", uri=True)) as db:
            for (name,) in db.execute(
                "SELECT j.key FROM tasks t, json_each(t.spec, '$.inputs') j"
            ):
                if name.startswith("data/"):
                    protected.add(name[5:])
        for directory in ("checkpoints", "hypotheses"):
            for file in (parent / directory).glob("*.sha256"):
                for line in file.read_text().splitlines():
                    _, _, name = line.partition("  data/")
                    if name:
                        protected.add(name)
        return protected

    def check_one(self, key, fixed, apply, partial=False, *, source=None, quick=False):
        with self.mutex(key, wait=False):
            if source is not None:
                row = source
            elif partial:
                note = self.staging / (key + ".json")
                path = self.staging / (key + ".part")
                if (
                    max(latest(regular(path)), regular(note).st_mtime)
                    > time.time() - TTL
                ):
                    return "recent"
                row = json.loads(note.read_text())
                if (
                    hashlib.sha256(
                        (row["url"] + "\n" + row["version"]).encode()
                    ).hexdigest()
                    != key
                ):
                    return "changed"
                row.update(
                    state="partial",
                    rel=None,
                    used=0,
                    identity=fingerprint(regular(path)),
                )
            else:
                row = self.item(key)
            if not row or row["state"] == "removed":
                return "gone"
            if row["rel"] in fixed or self.protected(key):
                return "protected"
            if (
                row["rel"]
                and self.review
                and (self.review.guard(row["rel"]) or retention.excluded(row["rel"]))
            ):
                return "protected"
            if not partial:
                path = self.path(row)
            st = regular(path)
            if fingerprint(st) != row["identity"]:
                return "changed"
            if max(row["used"], latest(st)) > time.time() - TTL:
                return "recent"
            # Never update atime by probing. If the origin has changed or is
            # unreachable, keep the local copy. Never follow an approval flow.
            prefix = None
            if source is not None:
                reason = self.review.probe(row, path, get, quick=quick)
                if reason:
                    return reason
            else:
                with get(row["url"], {"Range": "bytes=0-4095"}) as r:
                    if length(r) != row["size"]:
                        return "different_size"
                    if row["validator"] and validator(r.headers) != row["validator"]:
                        return "different_version"
                    prefix = r.raw.read(min(st.st_size, 4096))
                if len(prefix) != min(st.st_size, 4096):
                    return "source_unverified"
                if not partial and (row["sha256"] or self.review):
                    if quick:
                        return "needs_local_verification"
                    sha = retention.hash_no_touch(path)
                    if row["sha256"] and sha != row["sha256"]:
                        return "different_content"
                    if self.review and (
                        not row["validator"] or not row["validator"].startswith('"')
                    ):
                        if row["size"] > retention.MAX_SMALL:
                            return "unconfirmed_version"
                        with get(row["url"], {}) as r:
                            if (
                                hashlib.sha256(r.raw.read(row["size"] + 1)).hexdigest()
                                != sha
                            ):
                                return "different_content"
                    if self.review and not row["sha256"] and apply:
                        with self.conn() as db:
                            db.execute(
                                "UPDATE objects SET sha256=? WHERE key=? AND identity=? AND sha256 IS NULL",
                                (sha, key, row["identity"]),
                            )
            fd = os.open(
                path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NOATIME | os.O_NONBLOCK
            )
            try:
                if os.fstat(fd).st_size != st.st_size or (
                    prefix is not None and os.read(fd, 4096) != prefix
                ):
                    return "different_content"
                # A kernel write lease fails if anyone else has the file open
                # or mapped. Keep the lease through the identity check and unlink.
                try:
                    fcntl.fcntl(fd, fcntl.F_SETLEASE, fcntl.F_WRLCK)
                except OSError:
                    return "busy"
                st = os.fstat(fd)
                if (
                    fingerprint(st) != row["identity"]
                    or latest(st) > time.time() - TTL
                    or fingerprint(regular(path)) != row["identity"]
                    or fcntl.fcntl(fd, fcntl.F_GETLEASE) != fcntl.F_WRLCK
                ):
                    return "changed"
                if self.review and not self.review.still_current(row["rel"]):
                    return "policy_changed"
                if not apply:
                    return "eligible"
                with self.conn() as db:
                    db.execute("BEGIN IMMEDIATE")
                    if (
                        db.execute("SELECT 1 FROM pins WHERE key=?", (key,)).fetchone()
                        or (self.review and not self.review.still_current())
                        or fingerprint(regular(path)) != row["identity"]
                        or latest(os.fstat(fd)) > time.time() - TTL
                        or fcntl.fcntl(fd, fcntl.F_GETLEASE) != fcntl.F_WRLCK
                    ):
                        return "changed"
                    if source is not None:
                        # The recovery record is durable before unlink, even if
                        # the process stops before SQLite commits the removal.
                        self.save_recovery(source, db)
                    if source and source.get("original"):
                        original = self.root / source["original"]
                        if (
                            fingerprint(regular(original))
                            != self.review.urls[source["original"]]["identity"]
                        ):
                            raise ValueError("source changed")
                    if (
                        self.review
                        and not self.review.still_current()
                        or fingerprint(regular(path)) != row["identity"]
                        or latest(os.fstat(fd)) > time.time() - TTL
                        or fcntl.fcntl(fd, fcntl.F_GETLEASE) != fcntl.F_WRLCK
                    ):
                        raise ValueError("file or protections changed")
                    path.unlink()
                    if partial:
                        note.unlink(missing_ok=True)
                    else:
                        db.execute(
                            "UPDATE objects SET state='removed' WHERE key=?", (key,)
                        )
                    self.event(
                        db,
                        key,
                        "removed_part" if partial else "removed",
                        st.st_size,
                        source["receipt"] if source else "",
                    )
                return "removed"
            finally:
                os.close(fd)

    def save_recovery(self, item, db):
        receipts = mkdir(self.admin / "recovery")
        target = receipts / (item["key"] + "-" + item["sha256"] + ".json")
        atomic(target, item)
        directory = os.open(receipts, os.O_DIRECTORY | os.O_RDONLY | os.O_NOFOLLOW)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)
        if item["state"] == "redundant_part":
            return
        db.execute(
            """INSERT INTO objects VALUES(:key,:rel,:url,:version,:size,
                     :identity,:sha256,:validator,:used,'removed')
                     ON CONFLICT(key) DO UPDATE SET url=excluded.url, version=excluded.version,
                     size=excluded.size,identity=excluded.identity,sha256=excluded.sha256,
                     validator=excluded.validator, used=excluded.used, state='removed'
                     WHERE objects.state IN ('removed','restored')""",
            item,
        )
        if not db.execute("SELECT changes()").fetchone()[0]:
            raise ValueError("registration changed during verification")

    def restore(self, key):
        """Rehydrate an evicted original at its recorded path. Never clobber a replacement."""
        with self.mutex(key):
            row = self.item(key)
            if not row or row["state"] != "removed" or not row["sha256"]:
                raise ValueError("no removed public object with a recorded hash")
            dest = self.path(row)
            if os.path.lexists(dest):
                raise ValueError("destination already exists")
            mkdir(dest.parent)
            if shutil.disk_usage(dest.parent).free < row["size"] + FREE:
                raise ValueError("insufficient space to restore")
            with tempfile.NamedTemporaryFile(dir=dest.parent) as tmp:
                sha = hashlib.sha256()
                if (
                    row["version"].startswith("gzip-")
                    and key
                    == hashlib.sha256(("local\n" + row["rel"]).encode()).hexdigest()
                ):
                    original = Path(str(dest) + ".gz")
                    regular(original)
                    retention.inflate(original, row, tmp)
                else:
                    with get(row["url"], {}) as src:
                        if length(src) != row["size"]:
                            raise ValueError("restore size mismatch")
                        for chunk in src.iter_content(CHUNK):
                            if tmp.tell() + len(chunk) > row["size"]:
                                raise ValueError("excess data")
                            tmp.write(chunk)
                            sha.update(chunk)
                    if tmp.tell() != row["size"] or sha.hexdigest() != row["sha256"]:
                        raise ValueError("restore hash mismatch")
                tmp.flush()
                os.fsync(tmp.fileno())
                os.fchmod(tmp.fileno(), 0o400)
                if self.path(row) != dest:
                    raise ValueError("destination changed")
                os.link(tmp.name, dest)
            automatic = key == hashlib.sha256(
                ("local\n" + row["rel"]).encode()
            ).hexdigest() and row["version"].startswith(("source-", "gzip-"))
            state = (
                "restored"
                if automatic
                else ("released" if row["version"] == "legacy" else "ready")
            )
            with self.conn() as db:
                db.execute(
                    "UPDATE objects SET identity=?,used=?,state=? WHERE key=?",
                    (fingerprint(regular(dest)), time.time(), state, key),
                )
                self.event(db, key, "restored", row["size"])
            return {
                "key": key,
                "path": str(dest),
                "bytes": row["size"],
                "sha256": row["sha256"],
            }

    def sweep(
        self, *, apply=False, discover=False, quick=False, plan=False, limit=None
    ):
        if apply and (quick or plan):
            raise ValueError("inventory and origin preview cannot apply removals")
        # Direct callers on a live workspace must use the same protection
        # checks as the timer, even if they only expect managed items.
        discover = discover or self.work == WORK
        fixed = self.registered_inputs()
        self.review = None
        sources = {}
        if discover:
            snapshots = retention.add_fixed_inputs(self, fixed)
            self.review = retention.Review(self, fixed, snapshots)
            if self.scope != SHARED:
                sources = {r["key"]: r for r in self.review.discover(time.time(), TTL)}
        with self.conn() as db:
            rows = list(
                db.execute(
                    "SELECT key,size,0 FROM objects WHERE state IN ('ready','released')"
                )
            )
        for part in self.staging.glob("*.part"):
            if (
                re.fullmatch("[0-9a-f]{64}", part.stem)
                and (self.staging / (part.stem + ".json")).is_file()
            ):
                try:
                    rows.append((part.stem, part.lstat().st_size, 1))
                except FileNotFoundError:
                    pass
        totals = Counter()
        if discover:
            rows.extend((r["key"], r["size"], 0) for r in sources.values())
            rows.sort(
                key=lambda r: (
                    sources.get(r[0], {}).get("state") != "redundant_part",
                    -r[1],
                )
            )
            totals.update({"scan_" + k: v for k, v in self.review.totals.items()})
        old = signal.signal(signal.SIGIO, signal.SIG_IGN)
        try:
            for key, size, partial in rows:
                if plan:
                    retention.tally(
                        totals, "proposed" if key in sources else "registered", size
                    )
                    continue
                if limit is not None and totals["removed_bytes"] >= limit:
                    break
                try:
                    outcome = self.check_one(
                        key, fixed, apply, partial, source=sources.get(key), quick=quick
                    )
                except BlockingIOError:
                    outcome = "busy"
                except FileNotFoundError:
                    outcome = "missing"
                except (
                    OSError,
                    KeyError,
                    TypeError,
                    ValueError,
                    requests.RequestException,
                ):
                    outcome = "unverified"
                retention.tally(totals, outcome, size)
                if apply and outcome not in ("removed", "recent", "protected"):
                    with self.conn() as db:
                        self.event(db, key, "keep", size, outcome)
        finally:
            signal.signal(signal.SIGIO, old)
        return dict(totals)

    def pressure(self):
        vol = shutil.disk_usage(self.root)
        pct = 100 * vol.used / (vol.used + vol.free)
        return {
            "percent": round(pct, 2),
            "free": vol.free,
            "level": (
                "critical"
                if pct >= 95
                else "high"
                if pct >= 90
                else "prioritize_large"
                if pct >= 80
                else "normal"
            ),
        }

    def preflight(self, amount):
        """Request separate maintenance without blocking an in-flight transfer."""
        pressure = self.pressure()
        if amount < 1024**3 or pressure["level"] not in ("critical", "high"):
            return
        if pressure["level"] == "critical":
            print(
                "AG2 disk usage >=95%, check free space and pinned downloads",
                file=sys.stderr,
            )
        # One catch-up request per hour and scope. Normal downloads must still
        # reserve space even if the timer or the user bus is unavailable.
        if self.work != WORK:
            return
        marker = self.admin / "pressure-check.json"
        with lock(self.locks / "pressure"):
            if marker.exists() and time.time() - marker.stat().st_mtime < 3600:
                return
            try:
                job = subprocess.run(
                    [
                        "systemctl",
                        "--user",
                        "start",
                        "--no-block",
                        "ag2-downloads-preflight@" + self.scope + ".service",
                    ],
                    capture_output=True,
                    timeout=6,
                    check=False,
                )
                if job.returncode == 0:
                    atomic(marker, dict(at=time.time(), bytes=amount, **pressure))
                    return
            except (OSError, subprocess.TimeoutExpired):
                pass
            print(
                "Preflight service unavailable, retaining the free space check",
                file=sys.stderr,
            )

    def inventory(self):
        # Read names and stat only. Never read data, traverse links or infer that
        # an unknown file is disposable based on age alone.
        stats = Counter()

        def skip(_):
            stats["unreadable"] += 1

        for base, dirs, files in os.walk(
            self.root if self.scope != SHARED else self.files, onerror=skip
        ):
            dirs[:] = [s for s in dirs if Path(base) / s != self.admin]
            for name in files:
                try:
                    st = (Path(base) / name).lstat()
                except OSError as exc:
                    skip(exc)
                    continue
                if stat.S_ISREG(st.st_mode):
                    stats["files"] += 1
                    stats["bytes"] += st.st_size
        return dict(stats)


def maintenance(
    work, apply, scopes, inventory=True, *, plan=False, quick=False, preflight=False
):
    results = {}
    if apply and (plan or quick):
        raise ValueError("cannot delete in preview mode")
    for scope in scopes:
        s = Store(work, scope)
        with lock(s.locks / "sweep", wait=not preflight):
            report = {"scope": scope, "at": time.time(), "apply": apply}
            report["disk"] = s.pressure()
            report["sweep"] = s.sweep(
                apply=apply,
                discover=True,
                plan=plan,
                quick=quick,
                limit=10 * 1024**3 if preflight else None,
            )
            report["usage"] = s.stats()
            if inventory and scope == SHARED:
                report["inventory"] = s.inventory()
            elif inventory:
                report["inventory"] = {
                    "files": report["sweep"].get("scan_examined", 0),
                    "bytes": report["sweep"].get("scan_examined_bytes", 0),
                }
            if apply:
                atomic(
                    s.admin
                    / ("last-pressure.json" if preflight else "last-cleanup.json"),
                    report,
                )
            results[scope] = report
    return results


def cli(argv=None):
    os.umask(0o077)
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="action", required=True)
    sub.add_parser("init")
    restore_path = sub.add_parser(
        "restore-path",
        help="restore an evicted private file by its former data-relative path",
    )
    restore_path.add_argument("session", choices=PROJECTS)
    restore_path.add_argument("path")
    sweep = sub.add_parser("sweep")
    mode = sweep.add_mutually_exclusive_group()
    mode.add_argument("--apply", action="store_true")
    mode.add_argument(
        "--plan", action="store_true", help="inventory and discovery only"
    )
    mode.add_argument(
        "--quick",
        action="store_true",
        help="probe versions without hashing large local downloads",
    )
    sweep.add_argument(
        "--preflight",
        action="store_true",
        help="prioritize a limited pass on a busy volume",
    )
    sweep.add_argument("--scope", choices=[*PROJECTS, SHARED])
    sweep.add_argument("--no-inventory", action="store_true")
    for verb in ("fetch", "use", "pin", "unpin", "review", "stats", "restore"):
        p = sub.add_parser(verb)
        p.add_argument("session", choices=PROJECTS)
        if verb == "review":
            p.add_argument("manifest", type=Path)
            p.add_argument("--apply", action="store_true")
            continue
        p.add_argument("--private", action="store_true")
        if verb == "fetch":
            p.add_argument("url")
            p.add_argument("--version", required=True)
            p.add_argument("--sha256")
            p.add_argument("--pin", action="store_true")
        elif verb != "stats":
            p.add_argument("key")
    args = parser.parse_args(argv)
    if args.action == "init":
        return {
            name: str(Store(WORK, name, create=True).db) for name in [*PROJECTS, SHARED]
        }
    if args.action == "sweep":
        return maintenance(
            WORK,
            args.apply,
            [args.scope] if args.scope else [*PROJECTS, SHARED],
            not args.no_inventory,
            plan=args.plan,
            quick=args.quick,
            preflight=args.preflight,
        )
    own = Store(WORK, args.session)
    if args.action == "restore-path":
        rel = str(relative(args.path))
        with own.conn() as db:
            row = db.execute(
                "SELECT key FROM objects WHERE state='removed' AND rel=?", (rel,)
            ).fetchone()
        if not row:
            raise ValueError("no such removed file in this session")
        return own.restore(row["key"])
    if args.action == "review":
        return own.release(args.manifest.resolve(), apply=args.apply)
    store = own if args.private else Store(WORK, SHARED)
    if args.action == "stats":
        return {**store.stats(), "disk": store.pressure()}
    if args.action == "restore":
        return store.restore(args.key)
    if args.action == "fetch":
        return store.fetch(
            own.holder, args.url, args.version, checksum=args.sha256, pin=args.pin
        )
    return store.use(
        own.holder, args.key, pin={"pin": True, "unpin": False}.get(args.action)
    )


if __name__ == "__main__":
    try:
        print(json.dumps(cli(), ensure_ascii=False, sort_keys=True))
    except requests.RequestException:
        raise SystemExit(
            "network request failed, no credentials or private URLs logged"
        )
