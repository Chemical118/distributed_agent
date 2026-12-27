import csv
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import aggregate_handoff as send
import paper_reader as reader
from openpyxl import Workbook


class ScopedTableTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.cache = self.root / "test-cache"
        self.chapter = self.root / "topic"
        (self.chapter / "sources").mkdir(parents=True)
        (self.root / "data/cache").mkdir(parents=True)
        path = self.root / "example.xlsx"
        book = Workbook()
        book.active.title = "individual"
        book.active.append(["not for circulation"])
        book.create_sheet("public").append(["total", 91])
        book.save(path)
        self.key = reader.index(path, self.cache)[0]["key"]
        (self.chapter / "sources/materials.tsv").write_text(
            "pmid\tsha\tstatus\n123\t" + reader.sha(path) + "\tverified\n"
        )
        self.selector = self.root / "selector.tsv"
        self.allow = ["123", self.key, "sheet-2", "aggregate"]
        self.write(self.allow)

    def write(self, *parts):
        with self.selector.open("w") as fp:
            w = csv.writer(fp, delimiter="\t")
            w.writerow(["pmid", "key", "part", "scope"])
            w.writerows(parts)

    def export(self):
        return send.build(self.chapter, self.selector, root=self.cache)

    def test_only_allowed_content(self):
        with patch.object(reader, "parse", side_effect=AssertionError):
            first = self.export()
            self.assertEqual(first, self.export())
        pmid, size, sha, packet = first[0]
        self.assertEqual((pmid, size), ("123", 1))
        p = Path(packet)
        self.assertEqual(reader.sha(p), sha)
        group = list(p.parent.iterdir())
        self.assertEqual(len(group), 2)
        data = "".join(f.read_text() for f in group)
        for token in ["not for circulation", "individual", ".xlsx", self.key, "sheet-1"]:
            self.assertNotIn(token, data)
        self.assertIn("total\t91", data)
        self.assertTrue(all(not (f.stat().st_mode & 0o222) for f in group))

    def test_scope_lock_and_unexpected_files(self):
        p = Path(self.export()[0][-1]).parent
        self.write(["123", self.key, "sheet-1", "aggregate"])
        with self.assertRaises(ValueError):
            self.export()
        self.write(self.allow)
        (p / "extra.txt").write_text("unexpected")
        with self.assertRaises(ValueError):
            self.export()

    def test_unregistered_or_bad_scope(self):
        for ix, val in [(0, "456"), (2, "sheet-9"), (2, "../1"), (3, "unreviewed")]:
            row = self.allow.copy()
            row[ix] = val
            self.write(row)
            with self.assertRaises(ValueError):
                self.export()
        self.write(self.allow, self.allow)
        with self.assertRaises(ValueError):
            self.export()
        self.write()
        with self.assertRaises(ValueError):
            self.export()

    def test_detect_change_before_publication(self):
        src = reader.part_path(self.key, "sheet-2", self.cache)
        src.write_bytes(src.read_bytes().replace(b"total", b"Total"))
        with self.assertRaises(ValueError):
            self.export()
        self.assertFalse((self.root / "data/cache/topic/tables_aggregate").exists())


if __name__ == "__main__":
    unittest.main()
