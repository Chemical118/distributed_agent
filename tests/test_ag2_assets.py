"""Offline scheduler inputs. Every path and credential is synthetic."""

import hashlib
import io
import json
import os
import stat
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import patch

from ag2_research.assets import asset_status, import_cached, scoped_env
from ag2_research.policy import PROJECT


def mode(path):
    return stat.S_IMODE(path.stat().st_mode)


class AssetTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name)
        self.workspace = self.base / "workspace"
        self.root = self.workspace / "research" / PROJECT
        self.root.mkdir(mode=0o700, parents=True)
        self.cache = self.root / "literature/cache"
        self.env = self.workspace / ".env"
        self.old = self.root.parent / "ag2_output_discovery"
        self.disk = self.base / "disk"
        self.digest = hashlib.sha256(b"synthetic input").hexdigest()
        self.key = self.digest + "-pdf3"
        self.source = self.disk / "cache/literature/v1" / self.key
        self.dest = self.cache / "v1" / self.key

    def fixture(self, suffix="pdf3", fmt="pdf", part="body", content=b"[[page 1]]\nText\n"):
        if not self.old.exists():
            self.old.mkdir()
            (self.old / "data").symlink_to(self.disk)
        key = self.digest + "-" + suffix
        folder = self.source.parent / key
        folder.mkdir(mode=0o700, parents=True)
        name = part + ".txt"
        (folder / name).write_bytes(content)
        meta = {
            "key": key,
            "version": "v1",
            "format": fmt,
            "source_sha256": self.digest,
            "source_size": len(b"synthetic input"),
            "parts": {
                part: {
                    "name": "Synthetic text",
                    "file": name,
                    "bytes": len(content),
                    "sha256": hashlib.sha256(content).hexdigest(),
                }
            },
        }
        (folder / "index.json").write_text(json.dumps(meta))
        return meta

    def test_status_exposes_only_modes_and_allowlisted_name_presence(self):
        missing = asset_status(self.root)
        self.assertFalse(missing["env"]["exists"])
        self.assertFalse(any(missing["env"]["keys"].values()))
        self.env.write_text("HF_TOKEN=\nexport SYNAPSE_TOKEN=fake\nOTHER_PASSWORD=private\n")
        self.env.chmod(0o600)
        with patch("ag2_research.assets._source", side_effect=AssertionError):
            self.assertEqual(
                asset_status(self.root),
                {
                    "root": {"exists": True, "mode": "0700"},
                    "cache": {"exists": False, "mode": None},
                    "env": {
                        "exists": True,
                        "mode": "0600",
                        "keys": {"ALPHAGENOME_API": False, "HF_TOKEN": True, "SYNAPSE_TOKEN": True},
                    },
                },
            )
        self.assertFalse(self.old.exists())
        self.assertFalse(self.cache.exists())

    def test_service_scope_no_interpolation_or_inherited_environment(self):
        self.env.write_text(
            'export ALPHAGENOME_API="fake #1"\nHF_TOKEN=${OTHER_PASSWORD}\n'
            "SYNAPSE_TOKEN='mock' # comment\nOTHER_PASSWORD=private\nHF_PASSWORD=ignore\n"
            "SYNAPSE_PASSWORD=ignore\nPAPER_READER_CACHE=/wrong\n"
        )
        ambient = {"HF_TOKEN": "ambient", "OTHER_PASSWORD": "hidden"}
        with patch.object(os, "environ", ambient):
            for service, name, value in [
                ("alphagenome", "ALPHAGENOME_API", "fake #1"),
                ("hf", "HF_TOKEN", "${OTHER_PASSWORD}"),
                ("synapse", "SYNAPSE_TOKEN", "mock"),
            ]:
                self.assertEqual(
                    scoped_env(self.root, service),
                    {name: value, "PAPER_READER_CACHE": str(self.cache)},
                )
            self.assertEqual(ambient, {"HF_TOKEN": "ambient", "OTHER_PASSWORD": "hidden"})
        self.assertFalse(self.cache.exists())

    def test_missing_ambiguous_or_invalid_credentials_do_not_leak(self):
        log = io.StringIO()
        with redirect_stderr(log), redirect_stdout(log), self.assertNoLogs():
            for raw in [
                b"SYNAPSE_TOKEN=private", b"HF_TOKEN=", b"HF_TOKEN=private\nHF_TOKEN=other",
                b'HF_TOKEN="private\\nmore"', b"HF_TOKEN=private\x00", b"HF_TOKEN=private\xff",
                b"HF_TOKEN='private",
            ]:
                self.env.write_bytes(raw)
                with self.assertRaises(ValueError) as error:
                    scoped_env(self.root, "hf")
                self.assertNotIn("private", str(error.exception))
            with self.assertRaises(ValueError):
                scoped_env(self.root, "arbitrary")
        self.assertEqual(log.getvalue(), "")

    def test_env_links_and_special_files(self):
        other = self.base / "other"
        other.write_text("HF_TOKEN=fake")
        for make in (self.env.symlink_to, self.env.hardlink_to, lambda _: os.mkfifo(self.env)):
            make(other)
            with self.assertRaises(ValueError):
                asset_status(self.root)
            with self.assertRaises(ValueError):
                scoped_env(self.root, "hf")
            self.env.unlink()

    def assert_root_rejected(self, root):
        for func, args in [(asset_status, ()), (scoped_env, ("hf",)), (import_cached, (self.key,))]:
            with self.subTest(function=func.__name__), self.assertRaises(ValueError):
                func(root, *args)

    def test_all_entry_points_reject_wrong_root_and_linked_parents(self):
        self.fixture()
        self.env.write_text("HF_TOKEN=fake")
        self.assert_root_rejected(self.old)
        alias = self.base / "alias"
        alias.symlink_to(self.workspace)
        self.assert_root_rejected(alias / "research" / PROJECT)
        for path in (self.root / "literature", self.cache, self.cache / "v1"):
            path.parent.mkdir(parents=True, exist_ok=True)
            path.symlink_to(self.old)
            self.assert_root_rejected(self.root)
            path.unlink()
        self.root.rename(self.base / "saved")
        self.root.symlink_to(self.old)
        self.assert_root_rejected(self.root)
        self.assertEqual(list(self.old.iterdir()), [self.old / "data"])

    def test_import_shared_text_ignore_derivatives_and_preserve_local_spans(self):
        self.fixture()
        source = self.source / "body.txt"
        (self.base / "prior-version.txt").hardlink_to(source)
        (self.source / "page-10-700.png").write_bytes(b"old rendering")
        before = {p: (p.read_bytes(), p.stat().st_ctime_ns) for p in self.source.iterdir()}
        self.assertEqual(import_cached(self.root, self.key), self.dest)
        self.assertEqual(mode(self.dest), 0o700)
        self.assertEqual(mode(self.dest.parent), 0o700)
        self.assertEqual({p.name for p in self.dest.iterdir()}, {"body.txt", "index.json"})
        for file in self.dest.iterdir():
            original = self.source / file.name
            self.assertEqual(file.read_bytes(), original.read_bytes())
            self.assertFalse(file.samefile(original))
            self.assertEqual(file.stat().st_nlink, 1)
            self.assertEqual(mode(file), 0o400)
        self.assertEqual(
            before, {p: (p.read_bytes(), p.stat().st_ctime_ns) for p in self.source.iterdir()}
        )
        self.assertEqual(list(self.source.parent.iterdir()), [self.source])
        sheet = self.fixture("xlsx", "xlsx", "sheet-1", b"1\tcell\n")["key"]
        (self.source.parent / sheet / "span1-sheet-1.json").write_text("old")
        folder = import_cached(self.root, sheet)
        span = folder / "span1-sheet-1.json"
        self.assertFalse(span.exists())
        span.write_text("local")
        inode = (folder / "sheet-1.txt").stat().st_ino
        self.assertEqual(import_cached(self.root, sheet), folder)
        self.assertEqual((folder / "sheet-1.txt").stat().st_ino, inode)
        self.assertEqual(span.read_text(), "local")
        self.assertEqual(import_cached(self.root, self.key), self.dest)

    def assert_rejected(self):
        with self.assertRaises((ValueError, OSError)):
            import_cached(self.root, self.key)
        self.assertFalse(self.dest.exists())
        if self.dest.parent.exists():
            self.assertEqual(list(self.dest.parent.iterdir()), [])

    def test_invalid_key_and_manifest(self):
        meta = self.fixture()
        for key in (
            "../" + self.key, self.key + "/.", "f" * 63 + "-pdf3",
            self.digest + "-exe", self.key + "\n", self.key.upper(),
        ):
            with self.assertRaises(ValueError):
                import_cached(self.root, key)
        index = self.source / "index.json"
        for raw in ('{"version":"v1",' + index.read_text()[1:], "[]", "{bad"):
            index.write_text(raw)
            self.assert_rejected()
        for change in [
            {"key": self.digest + "-pdf"}, {"source_sha256": "b" * 64},
            {"format": "pdf3"}, {"version": "v2"}, {"source_size": -1},
            {"parts": {}}, {"parts": []},
        ]:
            index.write_text(json.dumps(meta | change))
            self.assert_rejected()
        part = meta["parts"]["body"]
        for change in [
            {"file": "../body.txt"}, {"file": "/outside"}, {"file": "index.json"},
            {"bytes": True}, {"bytes": 1}, {"sha256": "0" * 64}, {"sha256": None},
        ]:
            index.write_text(json.dumps(meta | {"parts": {"body": part | change}}))
            self.assert_rejected()

    def test_missing_extra_or_corrupt_files_never_published(self):
        self.fixture()
        extra = self.source / "unverified.txt"
        extra.write_text("extra")
        self.assert_rejected()
        extra.unlink()
        body = self.source / "body.txt"
        body.write_bytes(b"x" * body.stat().st_size)
        self.assert_rejected()
        body.unlink()
        self.assert_rejected()
        os.mkfifo(body)
        self.assert_rejected()

    def test_bad_second_part_cleans_staging_and_redacts_decode_errors(self):
        meta = self.fixture()
        data = b"unreadable\xff"
        (self.source / "abstract.txt").write_bytes(data)
        meta["parts"]["abstract"] = {
            "file": "abstract.txt",
            "bytes": len(data),
            "sha256": hashlib.sha256(data).hexdigest(),
        }
        (self.source / "index.json").write_text(json.dumps(meta))
        with self.assertRaisesRegex(ValueError, "^invalid cache text encoding$"):
            import_cached(self.root, self.key)
        self.assertEqual(list(self.dest.parent.iterdir()), [])

    def test_source_only_allows_the_data_link(self):
        self.fixture()
        for original in [
            self.old, self.disk, self.disk / "cache", self.source.parent, self.source,
            self.source / "index.json", self.source / "body.txt",
        ]:
            moved = self.base / "moved"
            original.rename(moved)
            original.symlink_to(moved)
            self.assert_rejected()
            original.unlink()
            moved.rename(original)
        (self.source / "page-10-700.png").symlink_to(self.source / "body.txt")
        self.assert_rejected()

    def test_refuse_linked_or_corrupt_existing_private_copy(self):
        self.fixture()
        self.dest.parent.mkdir(mode=0o700, parents=True)
        self.dest.symlink_to(self.source)
        with self.assertRaises(ValueError):
            import_cached(self.root, self.key)
        self.dest.unlink()
        import_cached(self.root, self.key)
        for name in ("body.txt", "index.json"):
            file = self.dest / name
            saved = file.rename(self.base / "saved")
            for link in (file.hardlink_to, file.symlink_to):
                link(self.source / name)
                with self.assertRaises(ValueError):
                    import_cached(self.root, self.key)
                file.unlink()
            saved.rename(file)
        body = self.dest / "body.txt"
        body.chmod(0o600)
        body.write_text("corrupt")
        with self.assertRaises(ValueError):
            import_cached(self.root, self.key)
        self.assertEqual(body.read_text(), "corrupt")

    def test_concurrent_imports_and_failed_publish_cleanup(self):
        self.fixture()
        with patch("ag2_research.assets.os.rename", side_effect=OSError):
            self.assert_rejected()
        with ThreadPoolExecutor(max_workers=4) as pool:
            paths = list(pool.map(lambda _: import_cached(self.root, self.key), range(8)))
        self.assertEqual(paths, [self.dest] * 8)
        self.assertEqual(list(self.dest.parent.iterdir()), [self.dest])
