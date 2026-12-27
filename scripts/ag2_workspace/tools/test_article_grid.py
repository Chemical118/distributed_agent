import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import article_grid as ag
import paper_reader as pr


class GridTests(unittest.TestCase):
    def setUp(self):
        self.d = tempfile.TemporaryDirectory()
        self.addCleanup(self.d.cleanup)
        self.cache = Path(self.d.name) / "cache"
        self.source = Path(self.d.name) / "a.xml"

    def sample(self, text):
        self.source.write_text("<article><body><table-wrap><label>Table 3</label>"
             "<table>" + text + "</table></table-wrap></body></article>")
        return self.source

    def test_grid_values_cached_independently(self):
        p = self.sample('<thead><tr><th rowspan="2">Type</th><th colspan="2">Time</th></tr>'
                        '<tr><th>T0</th><th>T1</th></tr></thead>'
                        '<tbody><tr><td rowspan="2">A</td><td>0</td><td>3</td></tr>'
                        '<tr><td>2</td><td/></tr></tbody>')
        base, _ = pr.index(p, self.cache)
        obj, hit = ag.index(p, 1, self.cache)
        self.assertFalse(hit)
        self.assertNotEqual(base["key"], obj["key"])
        with patch.object(ag, "selected", side_effect=AssertionError):
            self.assertTrue(ag.index(p, 1, self.cache)[1])
        t = pr.part_path(obj["key"], "table-1", self.cache)
        self.assertEqual(t.read_text().splitlines()[1:],
            ["1\tType\tTime\tTime", "2\tType\tT0\tT1", "3\tA\t0\t3", "4\tA\t2\t"])
        self.assertEqual(pr.table_span(obj["key"], "table-1", self.cache)["rows"], 4)
        t.write_text(t.read_text().replace("T1", "T9"))
        with self.assertRaises(ValueError):
            ag.index(p, 1, self.cache)

    def test_html_explicit_table_and_rowgroup(self):
        f = self.source.with_suffix(".html")
        f.write_text("<html><body><article><table><tr><td>unrelated</td></tr></table>"
                     "<table><tbody><tr><th rowspan='0'>X</th><td>A</td></tr>"
                     "<tr><td>B</td></tr></tbody><tbody><tr><td>Y</td><td>C</td></tr>"
                     "</tbody></table></article></body></html>")
        v, _ = ag.index(f, 2, self.cache)
        self.assertEqual(list(v["parts"]), ["table-2"])
        data = pr.part_path(v["key"], "table-2", self.cache).read_text()
        self.assertNotIn("unrelated", data)
        self.assertIn("2\tX\tB\n3\tY\tC", data)
        with self.assertRaises(ValueError):
            ag.index(f, 3, self.cache)

    def test_invalid_span(self):
        for field in ['rowspan="2"', 'colspan="-1"', 'colspan="0"', 'colspan="999999"']:
            p = self.sample("<tr><td " + field + ">f</td></tr>")
            with self.assertRaises(ValueError):
                ag.index(p, 1, self.cache)

    def test_overlap_nested_rows(self):
        for text in ('<tr><td>X</td><td rowspan="2">Y</td></tr><tr><td colspan="2">X</td></tr>',
                     '<tr><td><table><tr><td>X</td></tr></table></td></tr>'):
            with self.assertRaises(ValueError):
                ag.index(self.sample(text), 1, self.cache)

    def test_ragged_ordinary_cells_and_unicode(self):
        item = self.sample('<tr><td>A<sup>1</sup></td><td>−2</td></tr><tr><td>0</td></tr>')
        v, _ = ag.index(item, 1, self.cache)
        text = pr.part_path(v["key"], "table-1", self.cache).read_text()
        self.assertIn("1\tA1\t−2\n2\t0\t\n", text)


if __name__ == "__main__":
    unittest.main()
