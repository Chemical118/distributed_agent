"""Entirely local, synthetic study and queue fixtures for the offline registry."""
import hashlib
import importlib.util
import json
import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location(
    "research_ledger", ROOT / "scripts/ag2_workspace/research_ledger.py"
)
ledger = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(ledger)

PERSISTENT = "ag_toy"
DIST = "ag_toy_dist_run"


class ResearchLedgerTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(dir=ROOT)
        self.addCleanup(tmp.cleanup)
        self.work = Path(tmp.name)
        self.p = self.work / "ag2_output_discovery"
        self.d = self.work / "ag2_output_discover_dist"
        self.p.mkdir()
        self.d.mkdir()
        self.db = sqlite3.connect(":memory:")
        self.addCleanup(self.db.close)
        self.db.row_factory = sqlite3.Row

    @staticmethod
    def write(path, value):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(value if isinstance(value, str) else json.dumps(value), encoding="utf-8")
        return path

    def jobs(self, rows, *, path=None, hold=None):
        path = path or self.d / "database/jobs.sqlite3"
        path.parent.mkdir(parents=True, exist_ok=True)
        with closing(sqlite3.connect(path)) as db, db:
            db.execute("CREATE TABLE tasks(id PRIMARY KEY,state,spec,result,report)")
            for task, state, spec, result in rows:
                db.execute("INSERT INTO tasks VALUES(?,?,?,?,?)",
                           (task, state, json.dumps(spec), json.dumps(result) if result else None,
                            "DONT_COPY_BODY GSE000099"))
            if hold:
                db.execute("CREATE TABLE task_holds(task PRIMARY KEY, reason, held_at)")
                db.execute("INSERT INTO task_holds VALUES(?,?,0)", hold)
        return path

    def sync(self, session=PERSISTENT, **kwargs):
        root = self.p if session == PERSISTENT else self.d
        return ledger.sync(self.db, session=session, study_root=root, **kwargs)

    def row(self, table, **fields):
        where = " AND ".join(f"{name}=?" for name in fields)
        rows = self.db.execute(f"SELECT * FROM research_{table} WHERE {where}",
                               tuple(fields.values())).fetchall()
        self.assertEqual(len(rows), 1, (table, fields))
        return dict(rows[0])

    def dump(self):
        return "\n".join(self.db.iterdump())

    def test_persistent_backfill_repeated_refresh_and_document_references(self):
        self.write(self.p / "README.md", "# Overview\nNot a topic")
        for n in range(205):
            self.write(self.p / f"topic{n}/README.md", "# 실험이 반복되는가\n## 판단\nDONT_COPY_BODY")
        self.write(self.p / "topic1/notes/decision.md", "# 보류 이유\n## 재개 조건\nDONT_COPY_BODY")
        self.write(self.p / "topic1/READING.md", "# 가설\nPrior only GSE000001 GSE000001\n")
        self.write(self.p / "topic2/README.md",
                   "# Question\n- **Track:** model\nData type: prediction\n"
                   "AG2 outputs: CAGE, RNA_SEQ\nStatus: held\n## Results\n"
                   "DONT_COPY_BODY, PMID 12345, GSE000001, PMC000001\n")
        self.write(self.p / "reports/summary.md", "GSE000099 DONT_COPY_BODY")
        counts = self.sync()
        self.assertEqual(counts["topics"], 205)
        self.assertEqual(counts["documents"], 209)
        self.assertEqual(counts["datasets"], 1)
        self.assertEqual(counts["dataset_links"], 2)
        self.assertEqual(self.sync(), counts)
        first = self.row("topics", topic_id="topic1")
        self.assertEqual(first["source_locator"], "topic1/README.md#L1")
        self.assertEqual(first["track"], "unknown")
        fields = dict(self.db.execute(
            "SELECT field,locator FROM research_topic_sources WHERE topic_id='topic1'"))
        self.assertEqual(fields["question"], first["source_locator"])
        self.assertEqual(fields["previous_decisions"], "topic1/README.md#L2")
        self.assertEqual(fields["reopen_condition"], "topic1/notes/decision.md#L2")
        self.assertEqual(fields["hypotheses"], "topic1/READING.md#L1")
        second = self.row("topics", topic_id="topic2")
        self.assertEqual(second["track"], "model")
        self.assertEqual(second["data_type"], "prediction")
        self.assertEqual(second["status"], "held")
        self.assertEqual(json.loads(second["ag2_outputs"]), ["CAGE", "RNA_SEQ"])
        dataset = self.row("datasets", dataset_id="GSE000001")
        self.assertEqual(dataset["data_type"], "unknown")
        self.assertEqual(dataset["uses"], "unknown")
        self.assertIsNone(dataset["sample_size"])
        self.assertNotIn("DONT_COPY_BODY", self.dump())
        self.assertNotIn("실험이", self.dump())
        (self.p / "topic0/README.md").unlink()
        self.assertEqual(self.sync()["topics"], 204)

    def test_inventory_aliases_conflicts_and_no_unwarranted_access(self):
        self.write(self.p / "one/README.md", "# Topic\nSee GSE000003 and GSE000004")
        self.write(self.p / "one/sources/check_accessions.tsv",
                   "query\tdb\tid\thuman\trestricted\tevidence\tsha\n"
                   "x\tgds\tGSE000003\tTrue\tFalse\tDONT_COPY_BODY\t123\n"
                   "y\tbioproject\tprjna000004\tFalse\tTrue\tDONT_COPY_BODY\t456\n")
        self.write(self.p / "one/geo_catalog.tsv",
                   "accession\tkind\tstatus\tseries_samples\tbioproject\n"
                   "GSE000003\tseries\tPublic on Jan 01 2001\t15\tPRJNA000004\n")
        self.write(self.p / "datasets.csv",
                   "dataset_id,species,data_type,assay,sample_size,overlap,training_eligible,uses\n"
                   "GSE000003,Homo sapiens,observational,CAGE,21,unknown,no,evaluation\n")
        self.write(self.p / "SUMMARY.md",
                   "| Accession | Assay | Samples |\n| --- | --- | --- |\n"
                   "| GSE000004 | ATAC | 8 |\n")
        counts = self.sync()
        self.assertEqual(counts["datasets"], 3)
        a = self.row("datasets", dataset_id="GSE000003")
        self.assertEqual(a["species"], "Homo sapiens")
        self.assertEqual(a["availability"], "public")
        self.assertEqual(a["access"], "unknown")
        self.assertEqual(a["assay"], "CAGE")
        self.assertEqual(a["training_eligibility"], "no")
        self.assertIsNone(a["sample_size"])
        self.assertEqual({v for v, in self.db.execute(
            "SELECT sample_size FROM research_dataset_links WHERE dataset_id='GSE000003'")},
            {None, 15, 21})
        b = self.row("datasets", dataset_id="PRJNA000004")
        self.assertEqual(b["source"], "BioProject")
        self.assertEqual(b["species"], "unknown")
        self.assertEqual(b["access"], "restricted")
        self.assertIsNone(b["sample_size"])
        self.assertEqual(self.row("datasets", dataset_id="GSE000004")["sample_size"], 8)
        self.assertEqual(self.row("dataset_links", locator="SUMMARY.md#L3")["relation"], "inventory")
        self.assertNotIn("DONT_COPY_BODY", self.dump())

    def test_queue_state_holds_dependencies_extensions_and_provenance(self):
        spec = dict(question="Legacy wording", research_question="Does the order transfer?",
                    track="method", role="analysis", heads=["CAGE", "ATAC"], after=["old", "old"],
                    data_type="prediction", data_sources=["GSE000007", "ExampleAtlas v1"],
                    hypotheses=["The order transfers"], ag2_connection="Compare the head",
                    expected_contribution="Check robustness", decision_impact="Revise cutoff")
        result = dict(disposition="negative", summary="No gain", sources=["SRP000006"],
                      previous_decisions="Retained baseline", reopen_condition="Second cohort")
        path = self.jobs([
            ("old", "negative", {"question": "Legacy wording", "heads": ["CAGE"]}, result),
            ("new", "held", spec, None),
        ], hold=("new", "Wait for consensus"))
        self.write(self.d / "experiments/old/1/report.md", "GSE000099 DONT_COPY_BODY")
        self.write(self.d / "literature/x/series.tsv",
                   "acc\ttaxon\tsamples\trelease\ttitle\tfiles\n"
                   "GSE000008\tMus musculus\t7\t1\tDONT_COPY_BODY\t5\n")
        before = path.read_bytes(), path.stat().st_mtime_ns
        counts = self.sync(DIST)
        self.assertEqual(counts["topics"], 2)
        self.assertEqual(counts["datasets"], 4)
        self.assertEqual(counts["dependencies"], 1)
        self.assertEqual(self.row("dependencies", topic_id="new")["depends_on"], "old")
        old = self.row("topics", topic_id="old")
        self.assertEqual(old["question"], "Legacy wording")
        self.assertEqual(old["result"], "No gain")
        self.assertEqual(old["status"], "negative")
        self.assertEqual(old["disposition"], "negative")
        self.assertEqual(old["previous_decisions"], "Retained baseline")
        self.assertEqual(old["reopen_condition"], "Second cohort")
        self.assertEqual(old["track"], "unknown")
        job = self.row("topics", topic_id="new")
        self.assertEqual(job["status"], "held")
        self.assertEqual(job["hold_reason"], "Wait for consensus")
        self.assertEqual(job["question"], spec["research_question"])
        self.assertEqual(job["hypotheses"], "The order transfers")
        for key in ("ag2_connection", "expected_contribution", "decision_impact", "role", "data_type"):
            self.assertEqual(job[key], spec[key])
        self.assertEqual(self.row("datasets", dataset_id="GSE000007")["data_type"], "unknown")
        self.assertEqual(self.row("dataset_links", dataset_id="GSE000007")["relation"], "declared")
        self.assertEqual(self.row("dataset_links", dataset_id="SRP000006")["relation"], "mention")
        self.assertEqual(self.row("datasets", dataset_id="GSE000008")["sample_size"], 7)
        self.assertEqual((path.read_bytes(), path.stat().st_mtime_ns), before)
        self.assertNotIn("DONT_COPY_BODY", self.dump())

    def test_long_public_queue_ids_keep_dependencies_and_historical_report_links(self):
        source = "z" * 96
        digest = hashlib.sha256(source.encode("ascii")).hexdigest()
        opus, fable = "parallel-opus-" + digest, "parallel-fable-" + digest
        paths = [f"experiments/{task}/1/report.md" for task in (source, opus, fable)]
        for path in paths:
            self.write(self.d / path, "DONT_COPY_BODY GSE000099")
        self.jobs([
            (source, "done", {"data_sources": ["GSE000025"]}, None),
            (opus, "negative", {"inputs": {paths[0]: "old"}}, {"sources": [paths[1]]}),
            (fable, "done", {}, {"sources": [paths[2], "GSE000026"]}),
            ("later", "queued", {"after": [source, opus, fable]}, None),
        ])
        self.write(self.d / "research_ledger.json", {"topics": [
            {"topic_id": opus, "previous_decisions": "Keep earlier result"},
            {"topic_id": "later", "depends_on": [fable]},
        ]})
        counts = self.sync(DIST)
        self.assertEqual(self.sync(DIST), counts)
        self.assertEqual(counts["topics"], 4)
        self.assertEqual(counts["documents"], 3)
        self.assertEqual(counts["datasets"], 2)
        self.assertEqual(self.row("topics", topic_id=opus)["previous_decisions"], "Keep earlier result")
        self.assertEqual(self.row("dataset_links", dataset_id="GSE000026")["topic_id"], fable)
        self.assertEqual(self.row("dataset_links", dataset_id="GSE000025")["topic_id"], source)
        self.assertEqual({v for v, in self.db.execute(
            "SELECT depends_on FROM research_dependencies WHERE topic_id='later'")},
            {source, opus, fable})
        self.assertEqual({tuple(r) for r in self.db.execute(
            "SELECT topic_id,field,locator FROM research_topic_sources WHERE field IN ('input','source')")},
            {(opus, "input", paths[0]), (opus, "source", paths[1]), (fable, "source", paths[2])})
        self.assertNotIn("DONT_COPY_BODY", self.dump())

    def test_public_id_exception_does_not_relax_secret_or_label_filters(self):
        uuid = "00000000-1111-2222-3333-444444444444"
        digest = "abcdef01" * 8
        excluded = [uuid, "prefix-" + uuid, uuid.replace("-", ""), digest,
                    "x" * 97, "sk-" + "z" * 91, "ghp_" + "z" * 70, "github_pat_" + "z" * 70,
                    "parallel-opus-" + uuid, "parallel-other-" + digest, "parallel-fable-" + digest[:-1],
                    "parallel-opus-" + digest + "-extra", "session-" + "z" * 68]
        long_label = "y" * 56
        peer_label = "parallel-fable-" + digest
        for label in (peer_label, long_label):
            self.write(self.d / f"findings/{label}.md", "GSE000099")
            self.write(self.d / f"experiments/{label}/1/report.md", "GSE000099")
        self.jobs([(key, "done", {}, None) for key in excluded] + [
            ("normal", "queued", {"after": excluded, "role": long_label, "model": peer_label,
                                  "data_sources": [long_label, peer_label]}, None),
        ])
        counts = self.sync(DIST)
        self.assertEqual(counts["topics"], 1)
        for key in ("documents", "dependencies", "datasets"):
            self.assertEqual(counts[key], 0)
        job = self.row("topics", topic_id="normal")
        self.assertEqual((job["role"], job["model"]), ("unknown", "unknown"))
        self.assertNotIn(digest, self.dump())
        self.assertNotIn(long_label, self.dump())

    def test_declared_document_references_require_an_indexed_local_summary(self):
        self.write(self.d / "findings/summary.md", "GSE000016")
        self.write(self.d / "hypotheses/rationale.md", "# Rationale")
        self.write(self.d / "data/other.md", "GSE000099")
        self.write(self.d / "data/restricted.md", "GSE000099")
        inputs = {"findings/summary.md": "hash", "data/other.md": "hash",
                  "../elsewhere/notes.md": "hash", "/tmp/outside.md": "hash"}
        sources = ["hypotheses/rationale.md", "data/restricted.md", "findings/missing.md"]
        self.jobs([("task-read-summary", "done", dict(inputs=inputs), dict(sources=sources))])
        self.sync(DIST)
        refs = dict(self.db.execute("SELECT field,locator FROM research_topic_sources "
                                    "WHERE field IN ('input','source')"))
        self.assertEqual(refs, {"input": "findings/summary.md", "source": "hypotheses/rationale.md"})
        self.assertEqual(self.row("dataset_links", dataset_id="GSE000016")["topic_id"], "")
        self.assertNotIn("GSE000099", self.dump())

    def test_ambiguous_rows_and_contradictory_evidence_stay_unclassified(self):
        self.write(self.d / "datasets.tsv",
                   "accession\tsamples\tassay\nGSE000017 / GSE000018\t10\tATAC\n")
        evidence = [dict(kind=kind, source="GSE000019") for kind in ("observation", "model_prediction")]
        self.jobs([("job", "done", {"data_type": "not_defined"},
                    {"candidate": {"evidence": evidence}})])
        self.sync(DIST)
        for key in ("GSE000017", "GSE000018", "GSE000019"):
            dataset = self.row("datasets", dataset_id=key)
            self.assertEqual(dataset["assay"], "unknown")
            self.assertEqual(dataset["data_type"], "unknown")
            self.assertIsNone(dataset["sample_size"])
        self.assertEqual(self.row("topics", topic_id="job")["data_type"], "unknown")
        self.assertEqual({v for v, in self.db.execute(
            "SELECT data_type FROM research_dataset_links WHERE dataset_id='GSE000019'")},
            {"observational", "prediction"})

    def test_measurement_prediction_and_training_are_independent_facts(self):
        evidence = [
            dict(kind="observation", source="GSE000010", training=True),
            dict(kind="model_prediction", source="GSE000011", origin="ag2_api"),
            dict(kind="prior", source="GSE000012"),
        ]
        path = self.jobs([("task", "done", {},
                           dict(disposition="candidate", candidate=dict(evidence=evidence)))],
                         path=self.work / "separate queue #1.sqlite3")
        self.sync(DIST, jobs_path=path)
        obs = self.row("datasets", dataset_id="GSE000010")
        self.assertEqual(obs["data_type"], "observational")
        self.assertEqual(obs["uses"], "training")
        self.assertEqual(obs["training_eligibility"], "unknown")
        pred = self.row("datasets", dataset_id="GSE000011")
        self.assertEqual(pred["data_type"], "prediction")
        self.assertEqual(pred["uses"], "unknown")
        self.assertEqual(self.row("datasets", dataset_id="GSE000012")["data_type"], "unknown")
        self.assertNotIn(str(self.work), self.dump())

    def test_private_metadata_is_selected_per_session_and_updates_are_reversible(self):
        self.write(self.p / "topic/README.md", "# Summary\nTrack: discovery\nGSE000013")
        self.write(self.p / "datasets.tsv", "accession\tsamples\nGSE000013\t90\n")
        local = self.write(self.p / "research_ledger.json", {"topics": [
            {"topic_id": "local", "question": "Local question?"}]})
        management = self.work / "management/private-folder"
        meta = self.write(management / "research_ledger.json", {
            "topics": [
                {"topic_id": "old"},
                {"topic_id": "topic", "track": "resource", "question": "Transfer?",
                 "ag2_outputs": ["CAGE"], "depends_on": ["old"], "data_type": "mixed",
                 "software": "ExampleTool 1", "model": "ExampleModel", "status": "held",
                 "hold_reason": "Low coverage", "reopen_condition": "Add second study"},
            ],
            "datasets": [
                {"dataset_id": "gse000013", "sample_size": 9, "availability": "partial"},
                {"dataset_id": "ExampleAtlas", "topic_id": "topic", "availability": "metadata_only",
                 "source": "Example archive", "access": "controlled", "training_eligibility": False,
                 "uses": ["comparison", "validation"]},
            ],
        })
        before = (meta.read_bytes(), local.read_bytes())
        counts = self.sync(metadata_path=meta)
        self.assertEqual(counts["topics"], 2)
        topic = self.row("topics", topic_id="topic")
        self.assertEqual(topic["source_path"], "topic/README.md")
        self.assertEqual(topic["track"], "resource")
        self.assertEqual(topic["model"], "ExampleModel")
        self.assertEqual(topic["software"], "ExampleTool 1")
        self.assertEqual(self.row("topics", topic_id="old")["source_path"], "metadata")
        self.assertEqual(self.row("dependencies", topic_id="topic")["depends_on"], "old")
        self.assertEqual(self.row("datasets", dataset_id="GSE000013")["sample_size"], 9)
        named = self.row("datasets", dataset_id="ExampleAtlas")
        self.assertEqual(named["availability"], "metadata_only")
        self.assertEqual(named["training_eligibility"], "no")
        self.assertEqual(named["access"], "controlled")
        self.assertEqual(named["uses"], "comparison | validation")
        self.assertEqual((meta.read_bytes(), local.read_bytes()), before)
        self.assertNotIn("private-folder", self.dump())
        self.assertNotIn("Local question", self.dump())
        self.jobs([("topic", "done", {"data_sources": ["GSE000013"]}, None)])
        self.sync(DIST)
        self.assertEqual(self.row("datasets", session=DIST, dataset_id="GSE000013")["availability"],
                         "unknown")
        self.assertEqual(self.row("datasets", session=PERSISTENT, dataset_id="GSE000013")[
            "availability"], "partial")
        self.assertEqual(self.sync(metadata_path=management / "absent.json")["topics"], 1)
        self.assertEqual(self.row("topics", session=DIST, topic_id="topic")["status"], "done")
        self.assertEqual(self.sync()["topics"], 2)
        self.assertEqual(self.row("topics", topic_id="local")["question"], "Local question?")
        self.assertEqual(self.row("datasets", session=PERSISTENT, dataset_id="GSE000013")[
            "sample_size"], 90)

    def test_no_raw_files_paths_session_identifiers_or_link_traversal(self):
        text = "GSE000099 DONT_COPY_BODY"
        for label in ["data", "private", "sessions", "credentials", "raw", "restricted", ".hidden"]:
            self.write(self.p / label / "README.md", text)
        self.write(self.p / "allowed/README.md", "# Topic\n```\n" + text + "\n```")
        self.write(self.p / "allowed/notes/private.md", text)
        self.write(self.p / "allowed/sources/raw_accessions.tsv", "id\nGSE000099")
        self.write(self.p / "allowed/reads.fastq", text)
        target = self.write(self.work / "unrelated/README.md", text)
        (self.p / "alias").symlink_to(target.parent, target_is_directory=True)
        (self.p / "allowed/READING.md").symlink_to(target)
        (self.p / "allowed/REPORT.md").hardlink_to(target)
        bad_id = "00000000-0000-0000-0000-000000000000"
        self.write(self.p / f"reports/{bad_id}.md", text)
        self.assertEqual(self.sync()["documents"], 1)
        self.jobs([
            ("safe", "blocked", dict(question="session_id=" + bad_id, ag2_connection="user@example.test",
                                     software="/tmp/unsafe", data_sources=["../outside", "api_key=fake"]),
             dict(summary="Bearer fake", sources=["https://example.test/?token=fake"],
                  disposition="blocked")),
            (bad_id, "active", {}, None),
        ], hold=("safe", "session_id=" + bad_id))
        self.assertEqual(self.sync(DIST)["topics"], 1)
        job = self.row("topics", topic_id="safe")
        for field in ("question", "ag2_connection", "software", "result", "hold_reason"):
            self.assertEqual(job[field], "unknown")
        dump = self.dump()
        for term in ("DONT_COPY_BODY", "GSE000099", bad_id, "fake", "example.test", "/tmp/unsafe"):
            self.assertNotIn(term, dump)

    def test_refresh_is_atomic_within_callers_transaction(self):
        first = self.write(self.p / "topic/README.md", "Track: resource\nGSE000014")
        self.sync()
        self.assertFalse(self.db.in_transaction)
        self.db.execute("CREATE TABLE unrelated(x)")
        self.db.execute("INSERT INTO unrelated VALUES(7)")
        first.write_text("Track: method\nGSE000015", encoding="utf-8")
        self.db.execute("""CREATE TRIGGER fail_insert BEFORE INSERT ON research_dataset_links
                         BEGIN SELECT RAISE(ABORT,'fixture failure'); END""")
        with self.assertRaisesRegex(sqlite3.IntegrityError, "fixture failure"):
            self.sync()
        self.assertTrue(self.db.in_transaction)
        self.assertEqual(self.db.execute("SELECT x FROM unrelated").fetchone()[0], 7)
        self.assertEqual(self.row("topics", topic_id="topic")["track"], "resource")
        self.db.execute("DROP TRIGGER fail_insert")
        self.sync()
        self.assertEqual(self.row("topics", topic_id="topic")["track"], "method")
        self.db.rollback()
        self.assertEqual(self.row("topics", topic_id="topic")["track"], "resource")
        self.assertEqual(self.db.execute("SELECT count(*) FROM unrelated").fetchone()[0], 0)

    def test_reject_unsafe_or_invalid_sources_before_replacing_previous_rows(self):
        self.write(self.p / "topic/README.md", "# Summary")
        self.sync()
        before = self.dump()
        with self.assertRaises(ValueError):
            self.sync("wrong")
        with self.assertRaises(ValueError):
            ledger.sync(self.db, session=DIST, study_root=self.p)
        alias = self.work / "alias"
        alias.symlink_to(self.p, target_is_directory=True)
        with self.assertRaises(ValueError):
            ledger.sync(self.db, session=PERSISTENT, study_root=alias)
        linked = self.work / "linked.json"
        meta = self.write(self.work / "input.json", {})
        linked.symlink_to(meta)
        with self.assertRaises(ValueError):
            self.sync(metadata_path=linked)
        for data in ("{", {"topics": [{"topic_id": "../outside"}]},
                     {"topics": [{"topic_id": "bad", "ag2_outputs": ["CAGE", "typo"]}]},
                     {"datasets": [{"dataset_id": "GSE000012", "sample_size": -1}]}):
            self.write(meta, data)
            with self.assertRaises(ValueError):
                self.sync(metadata_path=meta)
        with self.assertRaises(FileNotFoundError):
            self.sync(DIST)
        self.assertFalse((self.d / "database/jobs.sqlite3").exists())
        path = self.jobs([("task", "queued", {}, None)])
        db_link = self.work / "linked.sqlite"
        db_link.symlink_to(path)
        with self.assertRaises(ValueError):
            self.sync(DIST, jobs_path=db_link)
        with closing(sqlite3.connect(path)) as source, source:
            source.execute("UPDATE tasks SET spec='{'")
        with self.assertRaisesRegex(ValueError, "metadata JSON"):
            self.sync(DIST)
        self.assertEqual(self.dump(), before)


if __name__ == "__main__":
    unittest.main()
