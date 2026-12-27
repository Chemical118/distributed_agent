import concurrent.futures
import gzip
import json
import shutil
import subprocess
import tarfile
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest.mock import patch

import handoff
import paper_reader as pr
import prepare_reading as packets
from openpyxl import Workbook


class CacheTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.tmp = Path(self.temp.name)
        self.cache = self.tmp / "cache"
        self.doc = self.tmp / "paper.xml"
        self.doc.write_text("""<article xmlns:xlink="http://www.w3.org/1999/xlink">
        <front><article-meta><article-id pub-id-type="pmid">123</article-id>
        <abstract><p>This is the abstract with enough detail to distinguish it from the main article.</p></abstract>
        </article-meta></front>
        <body><sec><title>Introduction</title><p>Some context.</p></sec>
        <sec><title>2. Results and Discussion</title>
        <p>We found 42 cases in the full cohort of 238 even after correcting for missing records.</p>
        <sec><title>Limitations</title><p>This is from a single study.</p></sec>
        <table-wrap><label>Table 2</label><table><tr><td>n</td><td>238</td></tr></table></table-wrap>
        <fig><label>Fig 1</label><caption><p>Population plot</p></caption></fig>
        </sec><sec><title>Methods</title><p>Not part of the discussion.</p></sec>
        <supplementary-material xlink:href="s1.csv"><caption><p>Table S1</p></caption></supplementary-material></body></article>""")

    def open(self, p, **kw):
        return pr.index(p, self.cache, **kw)

    def content(self, x, part):
        return pr.part_path(x["key"], part, self.cache).read_text()

    def test_table_span_ignores_source_row_numbers_and_keeps_zero(self):
        p = self.tmp / "records.tsv"
        p.write_text("\t\nitem\tvalue\n\t\n\t0\n\t \n\n")
        key = self.open(p)[0]["key"]
        expected = dict(
            rows=6, nonempty=2, blank=4, first_nonempty=2,
            last_nonempty=4, trailing_empty=2,
        )
        self.assertEqual(pr.table_span(key, "sheet-1", self.cache), expected)
        with patch.object(pr, "parse", side_effect=AssertionError):
            self.assertEqual(pr.table_span(key, "sheet-1", self.cache), expected)
        with self.assertRaises(ValueError):
            pr.table_span(key, "body", self.cache)
        with self.assertRaises(ValueError):
            pr.table_span(key, "sheet-10", self.cache)
        path = pr.part_path(key, "sheet-1", self.cache)
        path.write_bytes(path.read_bytes().replace(b"item", b"term"))
        with self.assertRaises(ValueError):
            pr.table_span(key, "sheet-1", self.cache, verify=True)

    def test_empty_sheet_and_article_table_caption(self):
        f = self.tmp / "test.xlsx"
        book = Workbook()
        book.active.append([None, None])
        book.active.append([None, None])
        book.save(f)
        key = self.open(f)[0]["key"]
        result = pr.table_span(key, "sheet-1", self.cache, verify=True)
        self.assertEqual(result["nonempty"], 0)
        self.assertIsNone(result["last_nonempty"])
        lines = handoff.entry(f, "Supplement", self.cache, spans=True)
        self.assertIn("no text rows", "\n".join(lines))
        meta, _ = self.open(self.doc)
        for _ in range(2):
            x = pr.table_span(meta["key"], "table-1", self.cache)
            self.assertEqual([x["rows"], x["nonempty"], x["last_nonempty"]], [1, 1, 1])
        self.assertFalse(any("populated" in x for x in handoff.entry(f, "default", self.cache)))

    def test_parallel_profiles(self):
        k = self.open(self.doc)[0]["key"]
        with concurrent.futures.ThreadPoolExecutor(5) as pool:
            stats = list(pool.map(lambda _: pr.table_span(k, "table-1", self.cache), range(10)))
        self.assertTrue(all(v == stats[0] for v in stats))
        self.assertNotIn("238", str(stats))

    def test_structure(self):
        x, c = self.open(self.doc, verify=True)
        self.assertFalse(c)
        self.assertIn("abstract", x["parts"])
        self.assertIn("42 cases", self.content(x, "discussion"))
        self.assertIn("single study", self.content(x, "discussion"))
        self.assertNotIn("Not part", self.content(x, "discussion"))
        self.assertIn("n\t238", self.content(x, "table-1"))
        self.assertIn("Population plot", self.content(x, "captions"))
        self.assertEqual(x["attachments"][0]["file"], "s1.csv")

    def test_data_and_code_availability_outside_body(self):
        self.doc.write_text(
            self.doc.read_text().replace(
                "</article>",
                '<back><notes><title>Data availability</title><p>GSE9999</p></notes><sec sec-type="code-availability"><p>Example code</p></sec></back></article>',
            )
        )
        obj, _ = self.open(self.doc)
        self.assertNotIn("GSE9999", self.content(obj, "body"))
        self.assertIn("GSE9999", self.content(obj, "resources"))
        self.assertIn("Example code", self.content(obj, "resources"))

    def test_tgz_directory_and_selected_member(self):
        archive = self.tmp / "suppl.tar.gz"
        with tarfile.open(archive, "w:gz") as tar:
            tar.add(self.doc, arcname="series/article.xml")
            link = tarfile.TarInfo("other.xml")
            link.type = tarfile.SYMTYPE
            link.linkname = "series/article.xml"
            tar.addfile(link)
        data, _ = self.open(archive)
        self.assertEqual([x["name"] for x in data["members"]], ["series/article.xml"])
        article, _ = self.open(archive, member="series/article.xml")
        self.assertIn("42 cases", self.content(article, "discussion"))
        with self.assertRaises(ValueError):
            self.open(archive, member="other.xml")

    def test_content_addressed(self):
        x, _ = self.open(self.doc)
        copy = self.tmp / "identical.nxml"
        shutil.copy(self.doc, copy)
        with patch.object(pr, "parse", side_effect=AssertionError("parsed twice")):
            y, c = self.open(copy, verify=True)
        self.assertTrue(c)
        self.assertEqual(x, y)
        copy.write_text(copy.read_text().replace("42 cases", "43 cases"))
        z, reused = self.open(copy)
        self.assertFalse(reused)
        self.assertNotEqual(y["key"], z["key"])

    def test_new_section_revision_reuses_full_text_and_tables(self):
        original, _ = self.open(self.doc)
        oldkey = original["source_sha256"] + "-jats"
        folder = pr.roots(self.cache)
        (folder / original["key"]).rename(folder / oldkey)
        (folder / oldkey / "index.json").write_text(
            json.dumps({**original, "key": oldkey})
        )
        updated, _ = self.open(self.doc, verify=True)
        self.assertTrue(
            pr.part_path(updated["key"], "body", self.cache).samefile(
                folder / oldkey / "body.txt"
            )
        )
        self.assertIn("238", self.content(updated, "table-1"))
        self.assertIn("42 cases", self.content(updated, "discussion"))
        self.assertEqual(updated["attachments"], original["attachments"])

    def test_render_same_pdf_page_once(self):
        path = self.tmp / "demo.pdf"
        path.write_bytes(b"demo")

        def draw(cmd, **kwargs):
            if cmd[0] == "pdftoppm":
                Path(cmd[-1] + ".png").write_bytes(b"preview")
            return subprocess.CompletedProcess(cmd, 0, b"page one\fpage two\f", b"")

        with patch.object(pr.subprocess, "run", side_effect=draw) as call:
            first = pr.render(path, 1, self.cache)
            self.assertEqual(pr.render(path, 1, self.cache), first)
            self.assertEqual(call.call_count, 2)
            self.assertNotEqual(first, pr.render(path, 2, self.cache))
            self.assertEqual(call.call_count, 3)

    def test_reused_xml_must_have_matching_pmid(self):
        body = self.tmp / "body.txt"
        body.write_text("Original text")
        (self.tmp / "PMC99.1.xml").write_text(
            self.doc.read_text().replace("123", "999")
        )
        self.assertEqual(packets.choose_source({"pmc": "PMC99"}, body, "123"), body)
        for version in (9, 10):
            shutil.copy(self.doc, self.tmp / ("PMC99." + str(version) + ".xml"))
        self.assertEqual(
            packets.choose_source({"pmc": "PMC99"}, body, "123").name, "PMC99.10.xml"
        )

    def test_nested_discussion_tag_does_not_override_actual_conclusion(self):
        self.doc.write_text(
            '<article><body><sec><title>Results</title><sec sec-type="discussion"><title>Contextual analysis</title><p>A detailed explanation of some results inside an unrelated section.</p></sec></sec><sec><title>- Conclusions and perspectives:</title><p>This is the actual outlook section and must be identified as such.</p></sec></body></article>'
        )
        obj, _ = self.open(self.doc)
        self.assertNotIn("discussion", obj["parts"])
        self.assertIn("actual outlook", self.content(obj, "conclusion"))
        self.assertEqual(pr.heading("5. Moving ahead: future directions"), "conclusion")

    def test_read_only_misses_and_corruption(self):
        x, _ = self.open(self.doc)
        with self.assertRaises(KeyError):
            self.content(x, "nonexistent")
        with self.assertRaises(ValueError):
            pr.info("../any", self.cache)
        p = pr.part_path(x["key"], "discussion", self.cache)
        p.write_text(p.read_text().replace("42 cases", "98 cases"))
        with self.assertRaises(ValueError):
            self.open(self.doc, verify=True)

    def test_concurrent(self):
        with concurrent.futures.ThreadPoolExecutor(8) as pool:
            jobs = list(pool.map(self.open, [self.doc] * 18))
        self.assertEqual(sum(not hit for _, hit in jobs), 1)
        self.assertEqual(len({item["key"] for item, _ in jobs}), 1)
        self.assertFalse(any(pr.roots(self.cache).glob(".build-*")))

    def test_excel_rows(self):
        x = Workbook()
        x.active.title = "Study tables"
        x.active["B2"] = "chr1"
        x.active["D5"] = 4.5
        x.create_sheet("Other").append(["Test", "β", "x\ny"])
        p = self.tmp / "tab.xlsx"
        x.save(p)
        a, _ = self.open(p)
        self.assertEqual(a["parts"]["sheet-1"]["rows"], 5)
        self.assertEqual(a["parts"]["sheet-2"]["name"], "Other")
        self.assertIn("5\t\t\t\t4.5", self.content(a, "sheet-1"))
        self.assertIn("x\\ny", self.content(a, "sheet-2"))
        self.assertEqual(
            list(pr.lines(a["key"], "all", self.cache, term="CHR1")),
            [("sheet-1", 2, "2\t\tchr1")],
        )
        self.assertEqual(a["parts"]["sheet-1"]["max_columns"], 4)
        self.assertEqual(
            len(list(pr.lines(a["key"], "sheet-1", self.cache, start=2, end=3))), 2
        )

    def test_zip_pick_and_gzip(self):
        q = self.tmp / "paper.zip"
        v = self.tmp / "a.csv.gz"
        with gzip.open(v, "wt", encoding="utf-8") as f:
            f.write('value,name\n42,"a,b"\n')
        with zipfile.ZipFile(q, "w") as z:
            z.write(v, "sub/a.csv.gz")
            z.writestr("../bad.csv", "bad")
        x, _ = self.open(q)
        self.assertEqual(len(x["members"]), 2)
        y, _ = self.open(q, member="sub/a.csv.gz")
        self.assertIn("2\t42\ta,b", self.content(y, "sheet-1"))
        self.assertTrue(self.open(v)[1])
        with self.assertRaises(ValueError):
            self.open(q, member="../bad.csv")

    def test_pdf_once_page_numbers_and_appendix(self):
        f = self.tmp / "generic.pdf"
        f.write_bytes(b"%PDF-1.4 test")
        content = (
            "Abstract The abstract uses mixed languages and a single inline heading text for parsing.\n\n"
            "Introduction\nA short study.\fDiscussion\nOverall result with 78 additional observations from two experiments.\n"
            "\fAppendix\nSomething entirely different.\nAcknowledgements\ndiscussions; thanks\nReferences\n"
        )
        with patch.object(
            pr.subprocess,
            "run",
            return_value=subprocess.CompletedProcess([], 0, content.encode(), b""),
        ) as call:
            item, _ = self.open(f)
            self.assertTrue(self.open(f)[1])
            self.assertEqual(call.call_count, 1)
        self.assertEqual(item["page_count"], 3)
        self.assertIn("[[page 3]]", self.content(item, "body"))
        self.assertIn("inline heading", self.content(item, "abstract"))
        self.assertIn("78 additional", self.content(item, "discussion"))
        self.assertNotIn("Appendix", self.content(item, "discussion"))
        p2 = "".join(pr.pages(item["key"], 2, root=self.cache))
        self.assertIn("[[page 2]]", p2)
        self.assertIn("Discussion", p2)
        self.assertNotIn("Appendix", p2)
        self.assertNotIn("Abstract", p2)
        with self.assertRaises(ValueError):
            list(pr.pages(item["key"], 1, 4, self.cache))

    def test_pdf_scanned(self):
        f = self.tmp / "scan.pdf"
        f.write_bytes(b"scan")
        with patch.object(
            pr.subprocess,
            "run",
            return_value=subprocess.CompletedProcess([], 0, b"\f\f", b""),
        ):
            x, _ = self.open(f)
        self.assertEqual(x["low_text_pages"], [1, 2])
        self.assertNotIn("discussion", x["parts"])
        with self.assertRaises(ValueError):
            pr.render(f, 3, self.cache)

    def test_text_missing_heading_and_conclusion(self):
        for i, body in enumerate(
            [
                "Narrative review without a discussion",
                "Conclusions\nThe summary is more than forty ordinary characters long and is available.",
            ]
        ):
            f = self.tmp / ("review" + str(i) + ".txt")
            f.write_text(body)
            x, _ = self.open(f)
            self.assertNotIn("discussion", x["parts"])
            self.assertEqual("conclusion" in x["parts"], i == 1)

    def test_html_and_docx(self):
        h = self.tmp / "paper.html"
        h.write_text(
            "<article><script>testbad</script><section><h2>Discussion</h2><p>The original result does not justify extrapolation to other settings.</p></section></article>"
        )
        a, _ = self.open(h)
        self.assertNotIn("testbad", self.content(a, "body"))
        self.assertIn("extrapolation", self.content(a, "discussion"))
        doc = self.tmp / "methods.docx"
        with zipfile.ZipFile(doc, "w") as z:
            z.writestr(
                "word/document.xml",
                '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main"><w:body><w:p><w:r><w:t>Methods section</w:t></w:r></w:p></w:body></w:document>',
            )
        a, _ = self.open(doc)
        self.assertIn("Methods section", self.content(a, "body"))

    def test_failed_extraction_never_becomes_a_hit(self):
        f = self.tmp / "bad.pdf"
        f.write_text("broken")
        with (
            patch.object(
                pr.subprocess,
                "run",
                return_value=subprocess.CompletedProcess([], 1, b"", b"bad"),
            ),
            self.assertRaises(ValueError),
        ):
            self.open(f)
        self.assertFalse(any(pr.roots(self.cache).glob("*/index.json")))

    def test_empty_abstract_is_not_evidence_of_reading(self):
        title = dict(year="2025", journal="Test", title="Brief")
        for abstract in ("", "  \r\n\t"):
            text, label, count, *_ = packets.make_packet(
                self.cache, "111", title, {"scope": "abstract"}, self.tmp, abstract
            )
            self.assertEqual((label, count), ("citation_only", 0))
            self.assertIn("No abstract supplied.", text)
            self.assertNotIn("Abstract only", text)

    def test_empty_abstract_retains_verified_discussion(self):
        title = dict(year="2025", journal="Test", title="Brief", pmc="PMC99")
        text, label, count, *_ = packets.make_packet(
            self.cache, "123", title, {"scope": "PMC body"}, self.doc, ""
        )
        self.assertEqual(label, "discussion")
        self.assertGreater(count, 0)
        self.assertIn("No abstract supplied.", text)
        self.assertNotIn("Citation only", text)

    def test_only_named_abstract_folder_inside_papers(self):
        papers = self.tmp / "papers"
        (papers / "focus").mkdir(parents=True)
        name = "101.abstract.txt"
        path = papers / "focus" / name
        path.write_text("Screened")
        self.assertEqual(list(packets.abstract_paths(papers, "101", {})), [])
        self.assertEqual(
            list(packets.abstract_paths(papers, "101", {"folder": "focus"})), [path]
        )
        (self.tmp / name).write_text("Other")
        (papers / "outside").symlink_to(self.tmp, target_is_directory=True)
        self.assertEqual(
            list(packets.abstract_paths(papers, "101", {"folder": "outside"})), []
        )
        for folder in ("..", "/tmp", "../topic", "hidden/nested"):
            with self.assertRaises(ValueError):
                list(packets.abstract_paths(papers, "101", {"folder": folder}))

    def test_packets_for_original_mixed_and_missing_sections(self):
        chapter = self.tmp / "topic"
        dest = chapter / "sources"
        dest.mkdir(parents=True)
        src = self.tmp / "data/cache/topic/papers"
        src.mkdir(parents=True)
        shutil.copy(self.doc, src / "PMC99.1.xml")
        (src / "body.txt").write_text("Verified document.")
        for pin in ("123", "124", "125"):
            (src / (pin + ".abstract.txt")).write_text("Abstract " + pin)
        (src / "review.txt").write_text(
            "Conclusions\nAn exceptionally long heading that exceeds forty characters in text."
        )
        (dest / "all_titles.tsv").write_text(
            "pmid\tpmc\tyear\tjournal\ttitle\tfolder\n123\tPMC99\t2026\tA\tExample\t\n124\t\t2026\tB\tExample 2\tfocus\n125\t\t2026\tC\tExample 3\t\n"
        )
        (dest / "abstract_assignment.tsv").write_text(
            "pmid\ttopic\tdigest\n"
            + "".join(
                pin + "\tbiology\t" + pr.sha(src / (pin + ".abstract.txt")) + "\n"
                for pin in ["123", "124", "125"]
            )
        )
        (dest / "lit_bodies.tsv").write_text(
            "pmid\tscope\tpath\tsha\n"
            + "".join(
                f"{pin}\t{kind}\tdata/cache/topic/papers/{name}\t{pr.sha(src / name)}\n"
                for pin, kind, name in [
                    ("123", "PMC body", "body.txt"),
                    ("124", "publisher sections", "review.txt"),
                    ("125", "abstract", "125.abstract.txt"),
                ]
            )
        )
        (src / "focus").mkdir()
        (src / "124.abstract.txt").rename(src / "focus/124.abstract.txt")
        (src / "124.abstract.txt").write_text("Stale copy")
        rows = packets.build(chapter, root=self.cache, max_chars=100)
        self.assertEqual(
            [q["section"] for q in rows],
            ["discussion", "conclusion", "no_discussion_retrieved"],
        )
        self.assertEqual(len({q["packet"] for q in rows}), 3)
        self.assertEqual(packets.build(chapter, root=self.cache, max_chars=100), rows)
        self.assertEqual(len(packets.manifest(rows).splitlines()), 4)
        (dest / "materials.tsv").write_text(
            "pmid\tstatus\tname\tsha\tpath\n123\tverified\ttable.tsv\t"
            + pr.sha(src / "body.txt")
            + "\tdata/cache/topic/papers/body.txt\n"
        )
        result = handoff.build(chapter, ["123", "124"], root=self.cache)
        self.assertIn("focus/124.abstract.txt", Path(result[1][-1]).read_text())
        self.assertEqual([x[1] for x in result], [1, 0])
        manifest = Path(result[0][-1]).read_text()
        self.assertIn("Attachment table.tsv", manifest)
        self.assertIn("table-1.txt", manifest)
        self.assertNotIn("42 cases", manifest)
        self.assertEqual(
            result, handoff.build(chapter, ["123", "124"], root=self.cache)
        )
        with self.assertRaises(ValueError):
            handoff.build(chapter, ["123", "123"], root=self.cache)
        with self.assertRaises(ValueError):
            handoff.verified(self.tmp, self.doc, pr.sha(self.doc))


if __name__ == "__main__":
    unittest.main()
