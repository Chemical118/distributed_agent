"""Synthetic CLI receipts and private, disposable indexes only."""

from contextlib import closing
import io
import json
from pathlib import Path
import shutil
import sqlite3
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from scripts.ag2_workspace import reader_metrics as metrics
from scripts.ag2_workspace.tools import paper_reader, read_ranges, reading_log


MAIN, DIST = "ag_toy", "ag_toy_dist_run"
ARTICLE = """<article><body>
<sec><title>Abstract</title>
<p>SecretAbstract mentions a synthetic observation in enough detail for extraction.</p></sec>
<sec><title>Results and Discussion</title>
<p>SecretDiscussion describes this synthetic observation in greater detail.</p></sec>
<fig><caption><p>SecretCaption</p></caption></fig>
<table-wrap><label>SecretTable</label><table><tr><td>value</td></tr></table></table-wrap>
</body></article>"""


class ReaderMetricsTests(unittest.TestCase):
    def setUp(self):
        tmp = self.enterContext(tempfile.TemporaryDirectory(dir=ROOT))
        self.work = Path(tmp)
        self.enterContext(patch.object(reading_log, "WORKSPACE", self.work))
        self.root = self.work / "research/ag2_output_discovery"
        self.root.mkdir(parents=True)
        self.folder = self.work / ".codex/ag2-ledger/ag_toy"
        self.state = self.directory(self.folder / "readers/SecretLabel")
        self.dist = self.work / "research/ag2_output_discover_dist"
        self.checkpoint = self.dist / "checkpoints/ag2-ledger"
        self.cache = self.work / "cache"
        self.source = self.directory(self.work / "packets") / "SecretPacket.txt"
        self.source.write_text("SecretBody\nsecond\nthird\nfourth\nfifth\nsixth\n")
        self.db = self.enterContext(closing(sqlite3.connect(":memory:")))
        self.db.row_factory = sqlite3.Row

    @staticmethod
    def directory(path):
        path.mkdir(mode=0o700, parents=True)
        return path

    def call(self, *command, state=None, reader="SecretReader", context="SecretContext", stream=None):
        output = stream or io.StringIO()
        args = ["--reader", reader, "--context", context, "--session-dir", str(state or self.state),
                "--cache", str(self.cache), *map(str, command)]
        read_ranges.main(args, output)
        return json.loads(output.getvalue().splitlines()[-1])

    def sync(self):
        return metrics.sync(self.db, session=MAIN, study_root=self.root, folder=self.folder)

    def report(self):
        return "\n".join(metrics.report(self.db))

    def test_retries_overlap_versions_contexts_and_privacy(self):
        first = self.call("show", self.source, "--end", 8, "--limit", 3)
        self.assertNotIn("part_lines", first)
        self.assertEqual(first["missing"], ["body:7-8"])
        self.assertEqual(self.sync()["acknowledged_lines"], 0)
        for _ in range(2):
            self.call("ack", first["receipt"], "--received", "body:1-2")
        retry = self.call("show", self.source, "--start", 2, "--end", 5)
        self.assertEqual(retry["returned"], ["body:3-5"])
        self.call("ack", retry["receipt"], "--all-returned")
        again = self.call("show", self.source, "--start", 2, "--end", 4, "--reread")
        self.call("ack", again["receipt"], "--all-returned")
        stats = self.sync()
        self.assertTrue(all(type(n) is int for n in stats.values()))
        expected = dict(requests=3, acknowledgements=3, scopes=1, versions=1, known_lines=6,
                        returned_lines=9, unique_returned_lines=5, acknowledged_lines=8,
                        unique_acknowledged_lines=5, repeated_lines=4, repeated_ranges=1,
                        repeated_acknowledged_lines=3, missing=1, missing_ranges=1,
                        truncated=1, omitted_lines=3, skipped_verified=1)
        self.assertEqual({k: stats[k] for k in expected}, expected)
        self.call("show", self.source, "--start", 5, context="another")
        other = self.directory(self.folder / "readers/other")
        receipt = self.call("show", self.source, "--start", 6, state=other)
        self.call("ack", receipt["receipt"], "--all-returned", state=other)
        self.source.write_text("new\nversion\n")
        last = self.call("show", self.source)
        self.call("ack", last["receipt"], "--none")
        self.source.unlink()
        path = self.state / reading_log.DATABASE
        before = (path.read_bytes(), path.stat().st_mtime_ns)
        stats = self.sync()
        self.assertEqual((stats["scopes"], stats["versions"], stats["requests"]), (3, 2, 6))
        self.assertEqual((stats["unique_returned_lines"], stats["unique_acknowledged_lines"]), (8, 6))
        self.assertEqual((stats["returned_lines"], stats["repeated_lines"]), (14, 6))
        self.assertEqual(stats["known_lines"], 8)
        by_scope = self.db.execute("""SELECT versions, unique_returned_lines, repeated_lines
            FROM reader_metrics WHERE scope<>'' AND version='' ORDER BY unique_returned_lines""")
        self.assertEqual(list(map(tuple, by_scope)), [(1, 1, 0), (1, 2, 0), (2, 7, 4)])
        by_doc = self.db.execute("""SELECT scopes, unique_returned_lines, unique_acknowledged_lines
            FROM reader_metrics WHERE scope='' AND version<>'' ORDER BY scopes""")
        self.assertEqual(list(map(tuple, by_doc)), [(1, 2, 0), (3, 6, 6)])
        self.assertEqual(self.db.execute("""SELECT count(*) FROM reader_metrics
            WHERE scope<>'' AND version<>''""").fetchone()[0], 4)
        report = self.report()
        dump = "\n".join(self.db.iterdump())
        self.assertEqual(self.sync(), stats)
        self.assertEqual(self.report(), report)
        self.assertEqual("\n".join(self.db.iterdump()), dump)
        self.assertEqual(before, (path.read_bytes(), path.stat().st_mtime_ns))
        self.assertIn("누적 잠정치", report)
        self.assertIn("완독", report)
        self.assertIn("미확인 2행", report)
        self.assertIn("추가 출력은 4행", report)
        self.assertIn("간 중복은 2행", report)
        with closing(sqlite3.connect(path)) as source:
            for scope, version, token in source.execute("SELECT scope,version,token FROM requests"):
                self.assertNotIn(scope, dump + report)
                self.assertNotIn(version, report)
                self.assertNotIn(token, dump + report)
        for secret in ("Secret", str(self.work), self.source.name, "another", "reading-v1.sqlite3"):
            self.assertNotIn(secret, dump + report)
        for scope, in self.db.execute("SELECT DISTINCT scope FROM reader_metrics WHERE scope<>''"):
            self.assertNotIn(scope, report)

    def test_sections_are_direct_extract_positions_only(self):
        article = self.work / "article.xml"
        article.write_text(ARTICLE)
        key = paper_reader.index(article, self.cache, verify=True)[0]["key"]
        for part in ("abstract", "discussion", "captions"):
            request = self.call("show", key, "--part", part, "--end", 1)
            self.call("ack", request["receipt"], "--all-returned")
        body = self.call("find", key, "SecretDiscussion", "--part", "body")
        self.call("ack", body["receipt"], "--all-returned")
        table = self.call("rows", key, "table-1", 1, 2)
        self.call("ack", table["receipt"], "--received", "table-1:2")
        csv = self.work / "SecretSheet.csv"
        csv.write_text("one\ntwo\nthree\n")
        sheet = paper_reader.index(csv, self.cache, verify=True)[0]["key"]
        rows = self.call("rows", sheet, "sheet-1", 2, 3)
        self.call("ack", rows["receipt"], "--received", "sheet-1:2")
        shutil.rmtree(self.cache)
        stats = self.sync()
        self.assertEqual((stats["parts"], stats["unknown_parts"], stats["missing_ranges"]), (6, 0, 1))
        parts = {r["part"]: r for r in self.db.execute("SELECT * FROM reader_parts WHERE scope=''")}
        self.assertEqual(parts["discussion"]["unique_acknowledged_lines"], 1)
        self.assertEqual(parts["discussion"]["total_lines"], 3)
        self.assertEqual(parts["body"]["unique_acknowledged_lines"], 1)
        self.assertEqual(parts["table-1"]["total_lines"], 2)
        self.assertEqual(parts["sheet-1"]["total_lines"], 3)
        text = self.report()
        for label in ("초록", "논의", "본문", "그림 설명", "표", "시트"):
            self.assertIn("| " + label, text)
        self.assertIn("| 시트 | 2 | 1 | 1 / 3 | 0 |", text)
        self.assertNotIn("Secret", text + "\n".join(self.db.iterdump()))

    def test_old_bounded_receipts_sparse_search_and_missing_part(self):
        self.source.write_text("SecretMatch\nother\n" * 25)
        request = self.call("find", self.source, "SecretMatch", "--limit", 1, "--end", 50)
        self.assertEqual(request["omitted_unlisted"], 4)
        self.call("ack", request["receipt"], "--received", "body:1")
        self.call("show", self.source, "--part", "discussion")
        path = self.state / reading_log.DATABASE

        def make_legacy():
            with closing(sqlite3.connect(path)) as db, db:
                for seq, raw in db.execute("SELECT seq,request FROM requests").fetchall():
                    req = json.loads(raw)
                    req.pop("part_lines", None)
                    db.execute("UPDATE requests SET request=? WHERE seq=?", (json.dumps(req), seq))

        make_legacy()
        stats = self.sync()
        self.assertEqual((stats["known_lines"], stats["unknown_parts"], stats["parts"]), (0, 1, 1))
        self.assertEqual((stats["omitted_lines"], stats["missing"], stats["truncated"]), (24, 1, 1))
        self.assertIn("| 본문·텍스트 | 1 | 1 | 미상 | 1 |", self.report())
        self.call("find", self.source, "no-match", "--start", 3)
        make_legacy()
        stats = self.sync()
        self.assertEqual((stats["known_lines"], stats["unknown_parts"]), (50, 0))
        self.assertEqual(stats["known_acknowledged_lines"], 1)
        self.assertIn("| 본문·텍스트 | 1 | 1 | 1 / 50 | 0 |", self.report())

    def test_only_owned_private_readers_for_the_selected_study(self):
        self.call("show", self.source, "--end", 1)
        main = self.directory(self.checkpoint / "readers/worker")
        self.call("show", self.source, "--end", 2, state=main)
        attempt = self.directory(self.dist / "experiments/Task-01/2/readers")
        self.call("show", self.source, "--end", 3, state=attempt)
        name = reading_log.DATABASE
        for wrong in (self.folder / "readers/.hidden", self.folder / "readers/bad label",
                      self.root / "experiments/ignored/1/readers",
                      self.dist / "experiments/Task-01/02/readers",
                      self.dist / "experiments/Task-01/0/readers",
                      self.dist / "experiments/Task-01/3/readers/nested",
                      self.dist / "experiments/.hidden/4/readers"):
            shutil.copy2(attempt / name, self.directory(wrong) / name)
        (self.folder / "readers/linked").symlink_to(attempt, target_is_directory=True)
        (self.dist / "experiments/linked").symlink_to(attempt.parent.parent, target_is_directory=True)
        (self.dist / "experiments/Task-01/5").symlink_to(attempt.parent, target_is_directory=True)
        bad = self.directory(self.folder / "readers/bad")
        (bad / name).symlink_to(attempt / name)
        hard = self.directory(self.folder / "readers/hard")
        copy = self.work / "extra-copy"
        shutil.copy2(attempt / name, copy)
        (hard / name).hardlink_to(copy)
        unsafe = self.directory(self.folder / "readers/unsafe")
        shutil.copy2(attempt / name, unsafe / name)
        unsafe.chmod(0o755)
        journal = self.directory(self.folder / "readers/journal")
        shutil.copy2(attempt / name, journal / name)
        (journal / (name + "-journal")).symlink_to(attempt / name)
        stats = self.sync()
        self.assertEqual((stats["databases"], stats["scopes"], stats["returned_lines"]), (1, 1, 1))
        self.assertEqual(stats["skipped_databases"], 4)
        with closing(sqlite3.connect(":memory:")) as db:
            stats = metrics.sync(db, session=DIST, study_root=self.dist, folder=self.checkpoint)
            self.assertEqual((stats["databases"], stats["scopes"], stats["returned_lines"]), (2, 2, 5))
            self.assertEqual((stats["unique_returned_lines"], stats["repeated_lines"]), (3, 2))
            self.assertEqual(stats["versions"], 1)
            self.assertIn("총 5행", "\n".join(metrics.report(db)))
            self.assertNotIn("Task-01", "\n".join(db.iterdump()))
        # The same report connection cannot be rebound to the other study.
        for session, root, folder in ((DIST, self.dist, self.checkpoint), (DIST, self.root, self.folder),
                                      (MAIN, self.dist, self.checkpoint), ("other", self.root, self.folder)):
            with self.assertRaises(ValueError):
                metrics.sync(self.db, session=session, study_root=root, folder=folder)
        self.assertIn("총 1행", self.report())

    def test_empty_part_and_conflicting_lengths_do_not_imply_completion(self):
        self.source.write_bytes(b"")
        self.call("show", self.source)
        stats = self.sync()
        self.assertEqual((stats["parts"], stats["unknown_parts"], stats["known_lines"]), (1, 0, 0))
        self.assertIn("빈 파트", self.report())
        self.source.write_text("first\nsecond\nthird\n")
        for n in (1, 2):
            row = self.call("show", self.source, "--start", n, "--end", n)
            self.call("ack", row["receipt"], "--all-returned")
        with closing(sqlite3.connect(self.state / reading_log.DATABASE)) as db, db:
            raw, = db.execute("SELECT request FROM requests WHERE token=?", (row["receipt"],)).fetchone()
            request = json.loads(raw)
            request["part_lines"]["body"] = 2
            db.execute("UPDATE requests SET request=? WHERE token=?", (json.dumps(request), row["receipt"]))
        stats = self.sync()
        self.assertEqual((stats["unique_acknowledged_lines"], stats["known_acknowledged_lines"]), (2, 0))
        self.assertEqual((stats["parts"], stats["unknown_parts"]), (2, 1))
        self.assertNotIn("2 / 2", self.report())
        # A legacy receipt for line 2 rules out a claimed length of 1.
        with closing(sqlite3.connect(self.state / reading_log.DATABASE)) as db, db:
            for seq, raw in db.execute("SELECT seq,request FROM requests WHERE seq>=2").fetchall():
                req = json.loads(raw)
                if seq == 2:
                    req["part_lines"]["body"] = 1
                else:
                    del req["part_lines"]
                db.execute("UPDATE requests SET request=? WHERE seq=?", (json.dumps(req), seq))
        self.assertEqual(self.sync()["unknown_parts"], 1)
        self.assertNotIn("2 / 1", self.report())

    def test_read_only_scan_never_creates_wal_sidecars(self):
        self.call("show", self.source)
        path = self.state / reading_log.DATABASE
        with closing(sqlite3.connect(path)) as db:
            self.assertEqual(db.execute("PRAGMA journal_mode=WAL").fetchone()[0], "wal")
        self.assertEqual(list(self.state.iterdir()), [path])
        before = path.read_bytes()
        stats = self.sync()
        self.assertEqual((stats["skipped_databases"], stats["requests"]), (1, 0))
        self.assertEqual(list(self.state.iterdir()), [path])
        self.assertEqual(path.read_bytes(), before)

    def test_linked_intermediate_directories_and_absent_sources(self):
        self.assertIn("아직", self.report())
        self.assertEqual(self.sync()["databases"], 0)
        self.assertFalse((self.state / reading_log.DATABASE).exists())
        self.call("show", self.source)
        self.assertEqual(self.sync()["requests"], 1)
        original = self.folder / "readers"
        moved = self.folder / "moved"
        original.rename(moved)
        original.symlink_to(moved, target_is_directory=True)
        self.assertEqual(self.sync()["requests"], 0)
        self.assertEqual(self.db.execute("SELECT count(*) FROM reader_parts").fetchone()[0], 0)
        alias = self.work / "alias"
        alias.symlink_to(self.folder, target_is_directory=True)
        with self.assertRaises(ValueError):
            metrics.sync(self.db, session=MAIN, study_root=self.root, folder=alias)
        with closing(sqlite3.connect(":memory:")) as db:
            stats = metrics.sync(db, session=DIST, study_root=self.dist, folder=self.checkpoint)
            self.assertEqual(stats["requests"], 0)
            self.assertFalse(self.dist.exists())

    def test_interruption_unfinished_request_invalid_ack_and_busy_database(self):
        class BrokenOutput(io.StringIO):
            def write(self, data):
                if self.tell():
                    raise BrokenPipeError
                return super().write(data)

        with self.assertRaises(BrokenPipeError):
            self.call("show", self.source, stream=BrokenOutput())
        with patch.object(reading_log.Ledger, "finish", side_effect=OSError):
            with self.assertRaises(OSError):
                self.call("show", self.source)
        bad = self.directory(self.folder / "readers/corrupt") / reading_log.DATABASE
        bad.write_bytes(b"not a database")
        bad.chmod(0o600)
        forged = self.call("show", self.source, "--limit", 1)
        path = self.state / reading_log.DATABASE
        with closing(sqlite3.connect(path)) as writer:
            with writer:
                writer.execute("UPDATE requests SET verified=? WHERE token=?",
                               ('{"body":[[1,2]]}', forged["receipt"]))
                writer.execute("""INSERT INTO requests(scope,version,request)
                    SELECT scope,version,'SecretInvalidJson' FROM requests LIMIT 1""")
            writer.execute("BEGIN EXCLUSIVE")
            stats = self.sync()
            self.assertEqual((stats["skipped_databases"], stats["requests"]), (2, 0))
            writer.rollback()
        stats = self.sync()
        self.assertEqual((stats["skipped_databases"], stats["invalid_requests"]), (1, 2))
        self.assertEqual((stats["requests"], stats["interrupted"], stats["pending"]), (2, 1, 1))
        self.assertEqual((stats["returned_lines"], stats["acknowledged_lines"]), (1, 0))
        self.assertIn("제외", self.report())
        self.assertNotIn("Secret", self.report() + "\n".join(self.db.iterdump()))

    def test_caller_transaction_and_snapshot_rollback(self):
        self.assertEqual(self.sync()["versions"], 0)
        self.call("show", self.source)
        self.db.execute("BEGIN")
        self.assertEqual(self.sync()["versions"], 1)
        self.assertTrue(self.db.in_transaction)
        self.db.rollback()
        self.assertIn("버전 0개", self.report())
        self.assertEqual(self.sync()["versions"], 1)
        self.assertFalse(self.db.in_transaction)
        self.db.execute("""CREATE TRIGGER fail BEFORE INSERT ON reader_parts
                        BEGIN SELECT RAISE(ABORT,'failure'); END""")
        self.call("show", self.source, "--limit", 1)
        with self.assertRaises(sqlite3.IntegrityError):
            self.sync()
        self.assertIn("요청 1건", self.report())

    def test_repetition_counts_inclusive_sparse_ranges_without_expanding_lines(self):
        spans = [(1, 10**10), (2, 3), (4, 6), (6, 6), (8, 8)]
        self.assertEqual(metrics._intervals(spans), (10**10 + 7, 10**10, 2))


if __name__ == "__main__":
    unittest.main()
