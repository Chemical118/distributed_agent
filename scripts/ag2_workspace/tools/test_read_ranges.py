"""Synthetic sources only. No network, live cache or study workspace."""

import concurrent.futures
import io
import json
from pathlib import Path
import random
import shutil
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from openpyxl import Workbook

import paper_reader as pr
import prepare_reading
import read_ranges as cli
import reading_log as log


ARTICLE = """<article><body>
<sec><title>Abstract</title>
<p>Abstract token with a sufficiently long description for the section detector.</p></sec>
<sec><title>Results and Discussion</title>
<p>First assertion token with an exact citation [7] and a detailed example.</p>
<p>Last assertion with the full combined discussion.</p></sec>
<fig><caption><p>Unique caption token.</p></caption></fig>
<fig><caption><p>Repeat figure.</p></caption></fig>
<fig><caption><p>Repeat figure.</p></caption></fig>
<table-wrap><label>Table A</label><table><tr><td>token</td></tr></table></table-wrap>
<table-wrap><label>Table B</label><table><tr><td>token</td></tr></table></table-wrap>
</body></article>"""


class ReadRangesTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.state = self.root / "private"
        self.state.mkdir(mode=0o700)
        self.cache = self.root / "cache"
        self.project = self.root / "workspace"
        self.project.mkdir()
        self.enterContext(patch.object(log, "WORKSPACE", self.project))
        self.txt = self.project / "fixture-name.txt"
        self.txt.write_text("first\nsecond Ω\nthird\nfourth\nfifth\n", encoding="utf-8")
        self.xml = self.project / "article.xml"
        self.xml.write_text(ARTICLE, encoding="utf-8")

    def call(self, *argv, reader="independent-alpha", context="context-one", state=None,
             stream=None):
        output = io.StringIO() if stream is None else stream
        args = ["--session-dir", str(state or self.state), "--cache", str(self.cache),
                "--reader", reader, "--context", context, *map(str, argv)]
        cli.main(args, output)
        return [json.loads(line) for line in output.getvalue().splitlines()]

    def summary(self, *argv, **kwargs):
        return self.call(*argv, **kwargs)[-1]

    def index(self, source=None):
        return pr.index(source or self.xml, self.cache, verify=True)[0]["key"]

    def test_overlaps_acknowledgement_and_context_reset(self):
        first = self.summary("show", self.txt, "--end", 4)
        self.assertEqual(first["returned"], ["body:1-4"])
        self.assertEqual(self.summary("status", self.txt)["verified"], [])
        # A repeat before explicit receipt is still a new delivery.
        second = self.summary("show", self.txt, "--end", 4)
        self.assertEqual(second["returned"], first["returned"])
        self.assertNotEqual(second["receipt"], first["receipt"])
        ack = ("ack", first["receipt"], "--received", "body:3-4", "body:1")
        result = self.summary(*ack)
        self.assertEqual(result, {"verified": ["body:1", "body:3-4"], "unconfirmed": ["body:2"]})
        self.assertEqual(result, self.summary(*ack))
        with self.assertRaises(ValueError):
            self.call("ack", first["receipt"], "--all-returned")
        self.assertEqual(self.summary("show", self.txt)["returned"], ["body:2", "body:5"])
        again = self.summary("show", self.txt, "--start", 3, "--end", 3, "--reread")
        self.assertEqual(again["returned"], ["body:3"])
        self.summary("ack", second["receipt"], "--none")
        for other in ({"reader": "beta"}, {"context": "two"}):
            self.assertEqual(self.summary("show", self.txt, **other)["returned"], ["body:1-5"])
            with self.assertRaises(ValueError):
                self.call(*ack, **other)
        old = self.summary("status", self.txt)
        self.assertEqual(old["requested"], ["body:1-5"])
        self.assertEqual(old["returned"], ["body:1-5"])
        self.assertEqual(old["verified"], ["body:1", "body:3-4"])
        self.assertEqual(old["remaining"], ["body:2", "body:5"])

    def test_bounded_output_requires_explicit_subset_and_reports_missing(self):
        part = self.summary("show", self.txt, "--start", 2, "--end", 7, "--limit", 2)
        self.assertTrue(part["truncated"])
        self.assertEqual(part["next"], "body:4")
        self.assertEqual(part["omitted"], ["body:4-5"])
        self.assertEqual(part["omitted_unlisted"], 0)
        self.assertEqual(part["requested"], ["body:2-7"])
        self.assertEqual(part["returned"], ["body:2-3"])
        self.assertEqual(part["missing"], ["body:6-7"])
        for selection in (["--all-returned"], ["--received", "body:2-4"],
                          ["--received", "body:1"], ["--received", "body:3-2"]):
            with self.assertRaises(ValueError):
                self.call("ack", part["receipt"], *selection)
        self.call("ack", part["receipt"], "--received", "body:2-3")
        too_small = self.summary("show", self.txt, "--max-bytes", 1)
        self.assertEqual(too_small["returned"], [])
        self.assertGreater(too_small["next_bytes"], 1)
        clipped = self.call("show", self.txt, "--max-bytes", too_small["next_bytes"])
        self.assertEqual(clipped[0]["text"], "first")
        self.assertEqual(clipped[1]["next"], "body:4")
        self.assertEqual(self.summary("show", self.txt, "--start", 9)["missing"], ["body:9-"])
        self.assertEqual(self.summary("show", self.txt, "--part", "discussion")["missing"],
                         ["discussion"])
        stats = self.summary("stats")
        self.assertEqual(stats["verified_lines"], 2)
        self.assertEqual(stats["returned_lines"], 3)
        self.assertEqual(stats["unconfirmed_lines"], 1)
        self.assertEqual(stats["missing"], 3)

    def test_pipe_interruption_records_only_successful_writes(self):
        class CutOff(io.StringIO):
            def write(self, value):
                if self.tell():
                    raise BrokenPipeError
                return super().write(value)

        with self.assertRaises(BrokenPipeError):
            self.call("show", self.txt, stream=CutOff())
        status = self.summary("status", self.txt)
        self.assertEqual(status["requested"], ["body:1-5"])
        self.assertEqual(status["returned"], ["body:1"])
        self.assertEqual(status["verified"], [])
        self.assertEqual(self.summary("stats")["interrupted"], 1)
        self.assertEqual(self.summary("show", self.txt)["returned"], ["body:1-5"])

    def test_search_cites_aliases_keeps_distinct_tables_and_holes(self):
        key = self.index()
        *hits, receipt = self.call("find", key, "ToKeN")
        self.assertEqual([h["at"] for h in hits],
                         ["body:3", "body:7", "body:11", "table-1:2", "table-2:2"])
        self.assertEqual([h["also"] for h in hits[:3]],
                         [["abstract:3"], ["discussion:3"], ["captions:1"]])
        self.assertEqual(receipt["skipped_aliases"], 3)
        self.assertEqual(hits[-1]["row"], 1)
        with self.assertRaises(ValueError):
            self.call("ack", receipt["receipt"], "--received", "body:3-7")
        self.call("ack", receipt["receipt"], "--all-returned")
        self.assertEqual(self.summary("find", key, "token")["returned"], [])
        status = self.summary("status", key, "--part", "discussion")
        self.assertEqual(status["verified"], [])
        self.assertEqual(status["via_alias"], ["discussion:3"])
        self.assertEqual(status["citations"], [["discussion:3", "body:7"]])
        self.assertEqual(status["remaining"], ["discussion:1-2", "discussion:4-5"])
        self.assertEqual(self.summary("rows", key, "table-1", 1)["returned"], [])
        self.assertEqual(self.summary("status", key, "--part", "table-1")["verified_rows"],
                         ["table-1:1"])
        *same, _ = self.call("find", key, "Repeat figure", "--part", "captions")
        self.assertEqual(len(same), 2)
        self.assertNotIn("also", same[0])

    def test_deep_sections_both_directions_and_reread(self):
        key = self.index()
        receipt = self.summary("show", key, "--part", "discussion")
        self.call("ack", receipt["receipt"], "--all-returned")
        *body, result = self.call("show", key)
        self.assertFalse(any("assertion" in r["text"] for r in body))
        self.assertIn(["body:7", "discussion:3"], result["via_sample"])
        self.call("ack", result["receipt"], "--all-returned")
        self.assertEqual(self.summary("show", key, "--part", "abstract")["returned"], [])
        self.assertEqual(self.summary("show", key, "--part", "discussion")["returned"], [])
        hit, _ = self.call("find", key, "assertion token", "--reread")
        self.assertEqual(hit["also"], ["discussion:3"])
        *deep, _ = self.call("show", key, "--part", "prose", reader="fresh")
        texts = [r["text"] for r in deep]
        for text in ("Abstract token", "First assertion", "Last assertion", "Unique caption"):
            self.assertEqual(sum(text in s for s in texts), 1)
        self.assertFalse(any(r["at"].startswith("table") for r in deep))

    def test_no_approximate_matches_or_cross_version_skips(self):
        self.xml.write_text(ARTICLE.replace("Unique caption token.", "Unique Caption token.")
                            .replace("<fig>", "<p>Unique caption token.</p><fig>", 1))
        key = self.index()
        *hits, r = self.call("find", key, "unique caption")
        self.assertEqual(len(hits), 2)
        self.call("ack", r["receipt"], "--all-returned")
        self.xml.write_text(self.xml.read_text().replace("[7]", "[8]"))
        changed = self.index()
        self.assertNotEqual(key, changed)
        self.assertEqual(len(self.call("find", changed, "unique caption")), 3)
        # Extraction revisions are separate even for identical source bytes.
        alt = key.removesuffix("3") + "2"
        root = pr.roots(self.cache)
        shutil.copytree(root / key, root / alt)
        manifest = root / alt / "index.json"
        manifest.write_text(json.dumps({**json.loads(manifest.read_text()), "key": alt}))
        self.assertEqual(len(self.call("find", alt, "unique caption")), 3)

    def test_plain_file_version_and_combined_survey_intact(self):
        packet, section, *_ = prepare_reading.make_packet(
            self.cache, "101", dict(title="Test", journal="Test", year="2025"),
            {"scope": "body"}, self.xml, "First assertion\nFirst assertion"
        )
        self.assertEqual(section, "discussion")
        self.txt.write_text(packet)
        expected = pr.sha(self.txt)
        *data, receipt = self.call("show", self.txt, "--sha256", expected)
        self.assertEqual([r["text"] for r in data], packet.splitlines())
        self.assertIn("Results and Discussion", packet)
        self.assertIn("Last assertion", packet)
        self.call("ack", receipt["receipt"], "--all-returned")
        twin = self.project / "another.txt"
        shutil.copyfile(self.txt, twin)
        self.assertTrue(self.summary("show", twin)["returned"])
        self.txt.write_text(packet.replace("Last assertion", "New assertion"))
        with self.assertRaises(ValueError):
            self.call("show", self.txt, "--sha256", expected)
        self.assertEqual(self.summary("status", self.txt)["verified"], [])

    def test_partial_pages_low_text_and_body_citations(self):
        path = self.project / "paper.pdf"
        path.write_bytes(b"fixture pdf")
        content = (b"one\ntwo\fDiscussion\n"
                   b"A complete discussion paragraph long enough for heading extraction.\f\f")
        with patch.object(pr.subprocess, "run",
                          return_value=subprocess.CompletedProcess([], 0, content, b"")):
            key = self.index(path)
        *data, receipt = self.call("pages", key, 1, 2, "--limit", 2)
        self.assertEqual([row["page"] for row in data], [1, 1])
        self.assertEqual(receipt["low_text_pages"], [1])
        self.assertEqual(receipt["pages"], [1, 2])
        self.assertTrue(receipt["truncated"])
        self.call("ack", receipt["receipt"], "--received", "body:1-2")
        status = self.summary("status", key)
        self.assertEqual(status["verified_text_pages"], [])
        self.assertEqual(status["requested_text_pages"], [1, 2])
        self.assertEqual(status["partial_returned_text_pages"], [1])
        self.assertEqual(status["partial_verified_text_pages"], [1])
        self.assertEqual(status["empty_text_pages"], [3])
        hit, request = self.call("find", key, "complete discussion", "--part", "discussion")
        self.assertEqual(hit["page"], 2)
        self.assertEqual(hit["also"], ["body:6"])
        self.call("ack", request["receipt"], "--all-returned")
        *rest, receipt = self.call("pages", key, 1, 4)
        self.assertEqual(receipt["missing"], ["pages:4"])
        self.assertEqual(receipt["returned"], ["body:3-5", "body:7-8"])
        self.assertEqual(rest[0]["text"], "two")
        self.call("ack", receipt["receipt"], "--received", *receipt["returned"])
        status = self.summary("status", key)
        self.assertEqual(status["verified_text_pages"], [1, 2])
        self.assertEqual(status["partial_verified_text_pages"], [])
        self.assertEqual(status["empty_text_pages"], [3])
        self.assertEqual(self.summary("pages", key, 4, 8)["missing"], ["pages:4-8"])
        self.assertEqual(self.summary("show", key)["returned"], [])

    def test_original_rows_table_caption_and_sheets_are_distinct(self):
        key = self.index()
        data, receipt = self.call("rows", key, "table-1", 1, 3)
        self.assertEqual((data["at"], data["row"]), ("table-1:2", 1))
        self.assertEqual(receipt["missing"], ["rows:2-3"])
        self.call("ack", receipt["receipt"], "--received", "table-1:2")
        caption, _ = self.call("show", key, "--part", "table-1")
        self.assertTrue(caption["caption"])
        self.assertEqual(self.summary("rows", key, "table-2", 1)["returned"], ["table-2:2"])

        book = Workbook()
        for sheet in (book.active, book.create_sheet("Identical")):
            for value in ("head", "same", "same"):
                sheet.append([value])
        path = self.project / "table.xlsx"
        book.save(path)
        key = self.index(path)
        before = {p: pr.sha(p) for p in self.cache.rglob("*") if p.is_file()}
        *rows, receipt = self.call("rows", key, "sheet-1", 2, 3)
        self.assertEqual([line["row"] for line in rows], [2, 3])
        self.call("ack", receipt["receipt"], "--all-returned")
        self.assertEqual(self.summary("rows", key, "sheet-2", 2, 3)["returned"], ["sheet-2:2-3"])
        status = self.summary("status", key)
        self.assertEqual(status["verified_rows"], ["sheet-1:2-3"])
        self.assertEqual(status["requested_rows"], ["sheet-1:2-3", "sheet-2:2-3"])
        self.assertEqual(status["returned_rows"], status["requested_rows"])
        after = {p: pr.sha(p) for p in self.cache.rglob("*") if p.is_file()}
        self.assertEqual(before, after)
        # An unrelated sheet is never read for a named, approved selection.
        bad = pr.part_path(key, "sheet-2", self.cache)
        bad.write_bytes(bad.read_bytes().replace(b"head", b"xxxx"))
        self.assertEqual(self.summary("rows", key, "sheet-1", 1)["returned"], ["sheet-1:1"])
        with self.assertRaises(ValueError):
            self.call("rows", key, "sheet-2", 2)

    def test_sheet_nonunit_first_row(self):
        path = self.project / "table.csv"
        path.write_text("a\nb\n")
        key = self.index(path)
        folder = pr.roots(self.cache) / key
        entry = folder / "index.json"
        meta = json.loads(entry.read_text())
        sheet = folder / "sheet-1.txt"
        sheet.write_text("7\ta\n8\tb\n")
        meta["parts"]["sheet-1"].update(first_row=7, sha256=pr.sha(sheet))
        entry.write_text(json.dumps(meta))
        row, receipt = self.call("rows", key, "sheet-1", 5, 7)
        self.assertEqual((row["at"], row["row"]), ("sheet-1:1", 7))
        self.assertEqual(receipt["missing"], ["rows:5-6"])
        self.call("ack", receipt["receipt"], "--received", "sheet-1:1")
        self.assertEqual(self.summary("status", key)["verified_rows"], ["sheet-1:7"])

    def test_no_cache_creation_and_integrity_before_output(self):
        with self.assertRaises(ValueError):
            self.call("show", "a" * 64 + "-txt")
        self.assertFalse(self.cache.exists())
        key = self.index()
        part = pr.part_path(key, "discussion", self.cache)
        part.write_bytes(part.read_bytes().replace(b"First", b"Other"))
        stream = io.StringIO()
        with self.assertRaises(ValueError):
            self.call("show", key, "--limit", 1, stream=stream)
        self.assertEqual(stream.getvalue(), "")
        self.assertEqual(self.summary("stats")["requests"], 0)

    def test_log_privacy_and_directory_checks(self):
        for location in (self.project / "session", self.cache / "session"):
            location.mkdir(mode=0o700, parents=True)
            with self.assertRaises(ValueError):
                self.call("stats", state=location)
            self.assertFalse(list(location.iterdir()))
        link = self.root / "session-link"
        link.symlink_to(self.state, target_is_directory=True)
        with self.assertRaises(ValueError):
            self.call("stats", state=link)
        self.state.chmod(0o755)
        with self.assertRaises(ValueError):
            self.call("stats")
        self.state.chmod(0o700)
        db = self.state / log.DATABASE
        db.symlink_to(self.txt)
        with self.assertRaises(ValueError):
            self.call("stats")
        db.unlink()
        self.txt.write_text("private-term\nprivate-phrase\n")
        receipt = self.summary("find", self.txt, "private-term")
        self.call("ack", receipt["receipt"], "--all-returned")
        counts = self.summary("stats")
        self.assertTrue(all(type(n) is int for n in counts.values()))
        self.assertEqual(counts["verified_lines"], 1)
        self.assertEqual(self.summary("stats", context="other")["requests"], 0)
        self.assertEqual(db.stat().st_mode & 0o777, 0o600)
        raw = db.read_bytes()
        for word in ("private-term", "private-phrase", self.txt.name, "independent-alpha",
                     "context-one", pr.sha(self.txt), str(self.root)):
            self.assertNotIn(word.encode(), raw)

    def test_parallel_receipts_no_lost_coverage(self):
        def run(n):
            r = self.summary("show", self.txt, "--start", n, "--end", n)
            self.summary("ack", r["receipt"], "--all-returned")
            return r["receipt"]

        with concurrent.futures.ThreadPoolExecutor(5) as pool:
            tokens = list(pool.map(run, range(1, 6)))
        self.assertEqual(len(set(tokens)), 5)
        self.assertEqual(self.summary("status", self.txt)["verified"], ["body:1-5"])
        self.assertEqual(self.summary("stats")["verified_lines"], 5)

    def test_installed_cli_with_fixture_workspace(self):
        # Execute the exact scripts as they would be installed under workspace/tools.
        target = self.project / "tools"
        target.mkdir()
        for name in ("read_ranges.py", "reading_source.py", "reading_log.py", "paper_reader.py"):
            shutil.copy(Path(cli.__file__).with_name(name), target / name)
        command = ["python3.11", "-B", str(target / "read_ranges.py"),
                   "--session-dir", str(self.state), "--reader", "reader", "--context", "one",
                   "--cache", str(self.cache)]
        result = subprocess.run(command + ["show", str(self.txt), "--limit", "2"],
                                cwd=self.project, capture_output=True, text=True, check=True)
        first, second, receipt = map(json.loads, result.stdout.splitlines())
        self.assertEqual((first["text"], second["text"]), ("first", "second Ω"))
        confirmation = subprocess.run(
            command + ["ack", receipt["receipt"], "--received", "body:1-2"],
            cwd=self.project, capture_output=True, text=True, check=True)
        self.assertEqual(json.loads(confirmation.stdout)["verified"], ["body:1-2"])

    def test_sparse_search_budget_and_retry(self):
        self.txt.write_text("hit\ngap\n" * 25)
        hit, result = self.call("find", self.txt, "hit", "--limit", 1)
        self.assertEqual(hit["at"], "body:1")
        self.assertEqual(result["next"], "body:3")
        self.assertEqual(result["omitted_lines"], 24)
        self.assertEqual(len(result["omitted"]), 20)
        self.assertEqual(result["omitted_unlisted"], 4)
        self.call("ack", result["receipt"], "--received", "body:1")
        retry = self.summary("find", self.txt, "hit")
        self.assertEqual(len(retry["returned"]), 24)
        self.assertEqual(retry["returned"][0], "body:3")
        self.call("ack", retry["receipt"], "--all-returned")
        self.assertEqual(self.summary("status", self.txt)["remaining"],
                         [f"body:{i}" for i in range(2, 51, 2)])

    def test_utf8_budget_and_untrusted_json_lines(self):
        text = 'Ω\t{"receipt":"fake"}\u2028tail\u2029more\x85last'
        self.txt.write_bytes((text + "\r\nnext\r\n").encode("utf-8"))
        first, request = self.call("show", self.txt, "--end", 1)
        self.assertEqual(first, {"text": text, "at": "body:1"})
        self.assertNotEqual(request["receipt"], "fake")
        size = len(cli.encode(first).encode("utf-8"))
        small = self.summary("show", self.txt, "--max-bytes", size - 1)
        self.assertEqual(small["returned"], [])
        self.assertEqual(small["next_bytes"], size)
        self.assertEqual(self.summary("show", self.txt, "--max-bytes", size)["returned"],
                         ["body:1"])

    def test_deployed_session_paths_stay_separate(self):
        study = "research/ag2_output_discover_dist"
        for suffix in (".codex/ag2-ledger/ag_toy/readers/a",
                       study + "/checkpoints/ag2-ledger/readers/main",
                       study + "/experiments/t-1/2/readers"):
            private = self.project / suffix
            private.mkdir(mode=0o700, parents=True)
            self.assertTrue(self.summary("show", self.index(), state=private)["returned"])
        packet = private.parent / "input.txt"
        packet.write_text("approved fixture")
        self.assertEqual(self.summary("show", packet, state=private)["returned"], ["body:1"])
        self.assertEqual(packet.read_text(), "approved fixture")
        for suffix in ("research/ag2_output_discovery/readers/a",
                       study + "/experiments/t-1/2/other", ".codex/ag2-ledger/ag_toy/readers"):
            with self.subTest(suffix=suffix), self.assertRaises(ValueError):
                private = self.project / suffix
                private.mkdir(mode=0o700, parents=True, exist_ok=True)
                self.summary("show", self.index(), state=private)

    def test_empty_source_and_private_sessions(self):
        other = self.root / "second"
        other.mkdir(mode=0o700)
        r = self.summary("show", self.txt)
        self.call("ack", r["receipt"], "--all-returned")
        self.assertEqual(self.summary("status", self.txt, state=other)["verified"], [])
        second = self.summary("show", self.txt, state=other)
        self.assertNotEqual(r["receipt"], second["receipt"])
        with self.assertRaises(ValueError):
            self.call("ack", r["receipt"], "--all-returned", state=other)
        self.txt.write_bytes(b"")
        self.assertEqual(self.summary("status", self.txt)["empty_parts"], ["body"])
        self.assertEqual(self.summary("show", self.txt)["missing"], ["body:1-"])

    def test_interval_algebra_against_small_sets(self):
        rng = random.Random(42)
        for _ in range(200):
            a, b = ({i for i in range(1, 80) if rng.randrange(2)} for _ in range(2))

            def intervals(values):
                return log.union({"body": [[n, n] for n in values]})

            left, right = intervals(a), intervals(b)
            self.assertEqual(log.union(left, right), intervals(a | b))
            self.assertEqual(log.subtract(left, right), intervals(a - b))
            self.assertEqual(log.size(left), len(a))
            self.assertEqual({i for i in range(1, 80) if log.contains(left, "body", i)}, a)


if __name__ == "__main__":
    unittest.main()
