"""Offline storage checks in isolated, disposable directories."""

import hashlib
import importlib.util
import sqlite3
import tempfile
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from io import BytesIO
from pathlib import Path
from unittest.mock import patch

spec = importlib.util.spec_from_file_location(
    "public_downloads",
    Path(__file__).resolve().parents[1] / "scripts/ag2_workspace/downloads.py",
)
dl = importlib.util.module_from_spec(spec)
spec.loader.exec_module(dl)
URL = "https://example.org/test.tsv"
DATA = b"example file\n" * 500
SHA = hashlib.sha256(DATA).hexdigest()


class Reply:
    def __init__(self, data=DATA, start=0, end=None, tag='"abc"'):
        self.status_code = 206 if start or end else 200
        self.data = data[start:end]
        self.raw = BytesIO(self.data)
        self.headers = {"ETag": tag, "Content-Length": str(len(self.data))}
        if self.status_code == 206:
            self.headers["Content-Range"] = (
                f"bytes {start}-{start + len(self.data) - 1}/{len(data)}"
            )

    def iter_content(self, chunk):
        yield self.data[:10]
        yield self.data[10:]


class TestStorage(unittest.TestCase):
    def setUp(self):
        root = tempfile.TemporaryDirectory()
        self.addCleanup(root.cleanup)
        self.workspace = Path(root.name).resolve()
        (self.workspace / "shared_data").mkdir()
        for sub in dl.PROJECTS.values():
            (self.workspace / "research" / sub / "data").mkdir(parents=True)
        self.shared = dl.Store(self.workspace, dl.SHARED, create=True)
        self.first, self.second = [
            dl.Store(self.workspace, scope, create=True) for scope in dl.PROJECTS
        ]
        self.requests = []
        self.data = DATA
        self.etag = '"abc"'
        self.get = patch.object(dl, "get", self.response)
        self.get.start()
        self.addCleanup(self.get.stop)
        free = patch.object(dl, "FREE", 0)
        free.start()
        self.addCleanup(free.stop)

    @contextmanager
    def response(self, url, headers):
        self.requests.append(headers)
        if self.data is None:
            raise OSError("offline")
        ran = headers.get("Range")
        start = int(ran[6:].split("-")[0]) if ran else 0
        end = 4096 if ran == "bytes=0-4095" else None
        yield Reply(self.data, start, end, self.etag)

    def fetch(self, **kwargs):
        return self.shared.fetch(self.first.holder, URL, "one", **kwargs)

    def future(self, store=None, apply=True):
        with patch.object(dl.time, "time", return_value=time.time() + dl.TTL + 30):
            return (store or self.shared).sweep(apply=apply)

    def test_simultaneous_fetch(self):
        with ThreadPoolExecutor(2) as pool:
            a, b = list(
                pool.map(
                    lambda h: self.shared.fetch(h, URL, "one"),
                    (self.first.holder, self.second.holder),
                )
            )
        self.assertEqual(a["path"], b["path"])
        self.assertEqual(a["sha256"], SHA)
        self.assertNotEqual(a["reused"], b["reused"])
        self.assertEqual(len(self.requests), 1)
        self.assertEqual(Path(a["path"]).stat().st_mode & 0o222, 0)

    def test_pin_independent_and_expires_from_last_use(self):
        r = self.fetch(pin=True)
        self.shared.use(self.second.holder, r["key"], pin=True)
        self.shared.use(self.first.holder, r["key"], pin=False)
        self.assertEqual(self.future()["protected"], 1)
        self.shared.use(self.second.holder, r["key"], pin=False)
        with patch.object(dl.time, "time", return_value=time.time() + dl.TTL - 5):
            self.assertEqual(self.shared.sweep(apply=True)["recent"], 1)
        self.assertEqual(self.future(apply=False)["eligible"], 1)
        self.assertTrue(Path(r["path"]).exists())
        self.assertEqual(self.future()["removed"], 1)
        self.assertFalse(Path(r["path"]).exists())
        self.assertFalse(self.fetch()["reused"])

    def test_no_leak_between_private_and_public(self):
        paths = {
            store.fetch(store.holder, URL, "one")["path"]
            for store in [self.first, self.second, self.shared]
        }
        self.assertEqual(len(paths), 3)
        self.assertEqual(len(self.requests), 3)

    def test_offline_changed_open_locked(self):
        r = self.fetch()
        self.data = None
        self.assertEqual(self.future()["unverified"], 1)
        self.data = b"Z" + DATA[1:]
        self.assertEqual(self.future()["different_content"], 1)
        self.data = DATA
        self.etag = '"new"'
        self.assertEqual(self.future()["different_version"], 1)
        self.etag = '"abc"'
        with open(r["path"], "rb"):
            self.assertEqual(self.future()["busy"], 1)
        with self.shared.mutex(r["key"]):
            self.assertEqual(self.future()["busy"], 1)
        self.assertTrue(Path(r["path"]).exists())

    def test_no_publish_bad_digest_or_out_of_space(self):
        with self.assertRaises(ValueError):
            self.fetch(checksum="0" * 64)
        self.assertFalse(list(self.shared.files.glob("*/*")))
        with patch.object(dl, "FREE", 2**62), self.assertRaises(ValueError):
            self.fetch()
        self.assertFalse(list(self.shared.files.glob("*/*")))

    def test_resume_and_cleanup_of_abandoned_partial(self):
        original = Reply.iter_content

        def broken(r, chunk):
            yield r.data[:10]
            raise OSError("transfer interrupted")

        with patch.object(Reply, "iter_content", broken), self.assertRaises(OSError):
            self.fetch()
        self.assertTrue(Reply.iter_content is original)
        self.assertEqual(self.fetch(checksum=SHA)["sha256"], SHA)
        self.assertEqual(self.requests[-1], {"Range": "bytes=10-", "If-Range": '"abc"'})
        with patch.object(Reply, "iter_content", broken), self.assertRaises(OSError):
            self.shared.fetch(self.first.holder, URL, "two")
        self.assertEqual(self.future()["removed"], 2)
        self.assertFalse(list(self.shared.staging.iterdir()))

    def test_url_and_path_rejections(self):
        for url in [
            "http://example.org",
            "https://user:pw@example.org/test",
            URL + "?X-Amz-Signature=value",
            URL + "?access_token=secret",
        ]:
            with self.assertRaises(ValueError):
                dl.public_url(url)
        for path in ["", "/tmp/file", "..", "dir/../file", "foo/*", ".downloads"]:
            with self.assertRaises(ValueError):
                dl.relative(path)

    def reviewed(self, store, names):
        f = self.workspace / "review.tsv"
        f.write_text("path\turl\n" + "".join(n + "\t" + URL + "\n" for n in names))
        return store.release(f, apply=True)

    def test_legacy_is_opt_in_and_frozen(self):
        s = self.first
        for name in ("a", "b", "untouched", "sealed.f", "c"):
            (s.root / name).write_bytes(DATA)
        (s.root / "link").symlink_to("untouched")
        r = self.reviewed(s, ["a", "b", "c", "sealed.f", "link", "../x"])
        self.assertEqual(r["registered"], 3)
        (s.root / "b").write_bytes(DATA + b"x")
        (s.root / "c").unlink()
        (s.root / "c").symlink_to("untouched")
        report = self.future(s)
        self.assertEqual(report["removed"], 1)
        for name in ("b", "c", "untouched", "sealed.f", "link"):
            self.assertTrue((s.root / name).exists())

    def test_fixed_input_is_preserved(self):
        s = self.second
        (s.root / "x").write_bytes(DATA)
        (s.root / "y").write_bytes(DATA)
        self.reviewed(s, ["x", "y"])
        parent = s.root.parent
        (parent / "database").mkdir()
        (parent / "hypotheses").mkdir()
        (parent / "hypotheses/frozen.sha256").write_text("abc  data/y\n")
        db = sqlite3.connect(parent / "database/jobs.sqlite3")
        db.execute("CREATE TABLE tasks(spec TEXT)")
        db.execute("""INSERT INTO tasks VALUES('{"inputs":{"data/x":"hash"}}')""")
        db.commit()
        db.close()
        self.assertEqual(self.future(s)["protected"], 2)

    def legacy(self, name="sample.bin", data=DATA, tag='"abc"'):
        s = self.first
        src = s.project / "alpha/sources"
        src.mkdir(exist_ok=True, parents=True)
        protect = s.project / "downloads-protect.tsv"
        if not protect.exists():
            protect.write_text("path\treason\n")
        target = s.root / "cache/alpha/files" / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)
        table = src / "public.tsv"
        if not table.exists():
            table.write_text("file\turl\tbytes\tsha256\tetag\n")
        with table.open("a") as f:
            print(
                name,
                "https://ftp.ncbi.nlm.nih.gov/geo/" + name,
                len(data),
                SHA,
                tag,
                sep="\t",
                file=f,
            )
        return s, target, table, protect

    def expire(self, s, **kwargs):
        with patch.object(dl.time, "time", return_value=time.time() + dl.TTL + 15):
            return s.sweep(discover=True, **kwargs)

    def test_discovery_restore_and_receipt(self):
        s, path, table, guard = self.legacy()
        stat = path.stat()
        self.assertEqual(self.expire(s, plan=True)["proposed"], 1)
        self.assertEqual(len(self.requests), 0)
        self.assertEqual(self.expire(s, quick=True)["remote_match"], 1)
        self.assertEqual(self.expire(s)["eligible"], 1)
        self.assertEqual(path.stat().st_atime_ns, stat.st_atime_ns)
        self.assertEqual(self.expire(s, apply=True)["removed_bytes"], len(DATA))
        self.assertFalse(path.exists())
        with s.conn() as db:
            row = db.execute("select * from objects").fetchone()
            self.assertEqual(row["state"], "removed")
            self.assertEqual(row["sha256"], SHA)
        self.assertEqual(len(list((s.admin / "recovery").glob("*.json"))), 1)
        self.data = b"X" + DATA[1:]
        with self.assertRaises(ValueError):
            s.restore(row["key"])
        self.assertFalse(path.exists())
        self.data = DATA
        s.restore(row["key"])
        self.assertEqual(path.read_bytes(), DATA)
        self.assertTrue(table.exists() and guard.exists())
        s.use(s.holder, row["key"], pin=True)
        self.assertEqual(self.expire(s, apply=True)["protected"], 1)

    def test_direct_input_and_catalog_are_distinct(self):
        s, path, _table, _guard = self.legacy()
        protocols = s.project / "alpha/protocols"
        protocols.mkdir()
        record = protocols / "frozen.sha256"
        record.write_text(SHA + "  alpha/sources/public.tsv\n")
        self.assertEqual(self.expire(s)["eligible"], 1)
        record.write_text(SHA + "  data/cache/alpha/files/sample.bin\n")
        self.assertNotIn("removed", self.expire(s, apply=True))
        self.assertTrue(path.exists())

    def test_invalid_or_changed_protection_fails_closed(self):
        s, path, _table, guard = self.legacy()
        guard.unlink()
        with self.assertRaises(FileNotFoundError):
            self.expire(s, apply=True)
        for data in (
            "wrong\n",
            "path\treason\n../alpha\tx\n",
            "path\treason\n/\treason\n",
        ):
            guard.write_text(data)
            with self.assertRaises(ValueError):
                self.expire(s, apply=True)
        guard.write_text("path\treason\ncache/alpha/\tongoing\n")
        self.assertNotIn("removed", self.expire(s, apply=True))
        self.assertTrue(path.exists())
        guard.write_text("path\treason\n")

        @contextmanager
        def during(url, headers):
            guard.write_text("path\treason\ncache/alpha\tnew pin\n")
            yield Reply()

        with patch.object(dl, "get", during):
            self.assertEqual(self.expire(s, apply=True)["policy_changed"], 1)
        self.assertTrue(path.exists())

    def test_alias_and_missing_origin_preserved(self):
        s, path, _table, _guard = self.legacy()
        alias = s.root / "alias"
        alias.symlink_to(path)
        self.assertNotIn("removed", self.expire(s, apply=True))
        alias.unlink()
        self.data = None
        self.assertEqual(self.expire(s, apply=True)["unverified"], 1)
        self.assertTrue(path.exists())
        self.data = DATA
        with path.open("rb"):
            self.assertEqual(self.expire(s, apply=True)["busy"], 1)
        self.assertTrue(path.exists())

    def test_checks_local_sha_and_remote_identity(self):
        s, path, _, _ = self.legacy(data=DATA[:-1] + b"Z")
        self.assertEqual(self.expire(s, apply=True)["different_content"], 1)
        path.write_bytes(DATA)
        self.etag = '"other"'
        self.assertEqual(self.expire(s, apply=True)["unconfirmed_version"], 1)
        self.assertTrue(path.exists())

    def test_untrusted_receipt_and_model_output(self):
        s, path, table, _ = self.legacy()
        table.write_text(
            table.read_text().replace("ftp.ncbi.nlm.nih.gov", "example.org")
        )
        self.legacy("weights.pt")
        self.legacy("protected.bin")
        self.legacy("AG2_calls.csv.gz")
        self.legacy("sealed.tgz")
        self.assertNotIn("removed", self.expire(s, apply=True))
        self.assertFalse(self.requests)
        self.assertTrue(path.exists())

    def test_conflicting_receipts(self):
        s, path, table, _ = self.legacy()
        self.legacy()
        lines = table.read_text().splitlines()
        lines[-1] = lines[-1].replace(SHA, "a" * 64)
        table.write_text("\n".join(lines) + "\n")
        self.assertNotIn("removed", self.expire(s, apply=True))
        self.assertTrue(path.exists())

    def test_partial_matches_finished_local_receipt(self):
        s, path, _, _ = self.legacy()
        part = Path(str(path) + ".part")
        part.write_bytes(DATA[:200])
        self.data = None
        self.assertEqual(self.expire(s, apply=True)["removed"], 1)
        self.assertFalse(part.exists())
        self.assertTrue(path.exists())

    def test_no_large_reclaim_on_length_only(self):
        s, path, _, _ = self.legacy(tag="")
        with patch.object(dl.retention, "MAX_SMALL", 1):
            self.assertEqual(self.expire(s, apply=True)["unconfirmed_version"], 1)
        self.assertTrue(path.exists())

    def test_sidecars_supported_without_legacy_review(self):
        s, path, table, _ = self.legacy()
        table.unlink()
        Path(str(path) + ".url").write_text("https://ftp.ebi.ac.uk/pub/sample.bin\n")
        Path(str(path) + ".sha256").write_text(SHA + "  sample.bin\n")
        self.assertEqual(self.expire(s, apply=True)["removed"], 1)
        self.assertTrue(Path(str(path) + ".sha256").exists())

    def test_pressure_no_trigger_for_small_transfers_and_cooldown(self):
        s = self.first
        with (
            patch.object(dl, "WORK", s.work),
            patch.object(s, "pressure", return_value={"level": "high"}),
            patch.object(dl.subprocess, "run") as launch,
        ):
            launch.return_value.returncode = 0
            s.preflight(100)
            launch.assert_not_called()
            s.preflight(2**30)
            s.preflight(3 * 2**30)
            launch.assert_called_once()
            self.assertIn(
                "ag2-downloads-preflight@ag_toy.service", launch.call_args.args[0]
            )

    def test_identical_public_mirrors_reuse_blob_with_second_pin(self):
        first = self.fetch(pin=True)
        second = self.shared.fetch(
            self.second.holder, URL + "2", "alt", checksum=SHA, pin=True
        )
        self.assertEqual(first["key"], second["key"])
        self.assertEqual(len(self.requests), 1)
        self.shared.use(self.first.holder, first["key"], pin=False)
        self.assertEqual(self.future()["protected"], 1)

    def test_regenerate_verified_expansion_without_network(self):
        import gzip

        zipped = gzip.compress(DATA)
        s, archive, table, _ = self.legacy(name="measure.bin.gz", data=zipped)
        unzipped = archive.with_suffix("")
        unzipped.write_bytes(DATA)
        table.write_text(
            "url\tbytes\tsha\tinflated\tdecoded\n"
            + f"https://ftp.ebi.ac.uk/archive/{archive.name}\t{len(zipped)}\t{hashlib.sha256(zipped).hexdigest()}\t{len(DATA)}\t{SHA}\n"
        )
        self.assertEqual(self.expire(s, apply=True)["removed"], 1)
        self.assertFalse(unzipped.exists())
        self.assertTrue(archive.exists())
        self.assertNotIn("removed", self.expire(s, apply=True))
        with s.conn() as db:
            key = db.execute("select key from objects").fetchone()[0]
        s.restore(key)
        self.assertEqual(unzipped.read_bytes(), DATA)
        self.assertEqual(self.requests, [])

    def test_no_auto_removal_when_hash_or_access_uncertain(self):
        for name in ["unsupported.bin", "unknown.bin"]:
            s, _path, table, _ = self.legacy(name=name)
        table.write_text(
            "url\tbytes\tsha256\taccess\n"
            f"https://ftp.ebi.ac.uk/unknown.bin\t{len(DATA)}\t{SHA}\tcontrolled\n"
            f"https://ftp.ebi.ac.uk/unsupported.bin\t{len(DATA)}\t\tnone\n"
        )
        self.assertNotIn("removed", self.expire(s, apply=True))
        self.assertFalse(self.requests)

    def test_planning_never_applies(self):
        s, path, _, _ = self.legacy()
        with self.assertRaises(ValueError):
            self.expire(s, apply=True, plan=True)
        with self.assertRaises(ValueError):
            self.expire(s, apply=True, quick=True)
        self.assertTrue(path.exists())
