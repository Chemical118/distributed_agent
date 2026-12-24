"""Offline examples with made-up balances. Every test uses its own temporary root.

Run from distributed_agent/ with
PYTHONPATH=src python3.11 -B -m unittest discover -s tests -p test_ag2_resources.py
"""

import contextlib
import io
import json
import os
import shlex
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

from ag2_research import resources
from ag2_research.resources import Reading, ResourceError, Split

SOURCE = Path(resources.__file__).resolve().parents[1]
START = datetime(2027, 1, 4, 9, 0, tzinfo=timezone.utc)


def idle(balance):
    return Reading(balance, 0, 0)


class ResourceTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.base = Path(temporary.name).resolve()
        self.root = self.base / "research" / "ag2_output_discover_dist"
        self.root.mkdir(parents=True)
        self.now = START

    def later(self, **delta):
        self.now += timedelta(**delta)

    def baseline(self, account1=12.20, account2=371.20, old=34.46, external=0):
        """By default the earlier project has spent 34.46 of its 100 units."""
        resources.baseline(
            self.root, "account1", idle(account1), evidence="Colab usage screen", now=self.now
        )
        return resources.baseline(
            self.root,
            "account2",
            idle(account2),
            split=Split(old=old, external=external),
            evidence="Colab usage screen and earlier job log",
            now=self.now,
        )

    def admit(self, job="job-1", account="account1", balance=12.20, reading=None, **changes):
        """By default reserve 6 units per hour for 60 + 10 minutes, which is 7 units."""
        options = dict(ready=True, max_rate=6, hard_minutes=60, now=self.now)
        options.update(changes)
        return resources.admit(
            self.root, job, account, "ag2-runtime", reading or idle(balance), **options
        )

    def close(self, balance, job="job-1", reading=None, **changes):
        options = dict(
            removal_confirmed=True,
            outcome="completed",
            evidence="Colab usage screen shows no active runtime",
            now=self.now,
        )
        options.update(changes)
        return resources.close(self.root, job, reading or idle(balance), **options)

    def status(self):
        return resources.status(self.root, now=self.now)

    def refused(self, pattern, function, *args, **kwargs):
        """The request must fail and leave the report unchanged."""
        before = self.status()
        with self.assertRaisesRegex(ResourceError, pattern):
            function(*args, **kwargs)
        self.assertEqual(self.status(), before)

    def command(self, *args):
        return subprocess.Popen(
            [sys.executable, "-B", "-m", "ag2_research.resources", "--root", str(self.root), *args],
            env={**os.environ, "PYTHONPATH": str(SOURCE)},
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )

    # Status and baselines

    def test_status_works_before_any_job_and_creates_nothing(self):
        report = resources.status(self.root)
        self.assertFalse(report["initialized"])
        self.assertEqual(
            report["allowance"], {"limit": 200.0, "spent": 0.0, "held": 0.0, "remaining": 200.0}
        )
        self.assertIsNone(report["outstanding"])
        self.assertEqual(report["jobs"], [])
        self.assertEqual(list(self.root.iterdir()), [])

    def test_old_spending_is_counted_once_and_the_rest_stays_reserved(self):
        account2 = self.baseline()["accounts"]["account2"]
        # 105.66 + (100 - 34.46) = 171.20, which leaves exactly 200 for new work.
        self.assertEqual(account2["floor"], 171.20)
        self.assertEqual(account2["usable"], 200.0)
        self.assertEqual(account2["new_spent"], 0.0)

        report = resources.reconcile(
            self.root,
            "account2",
            idle(361.20),
            split=Split(old=10),
            evidence="earlier job log",
            now=self.now,
        )
        self.assertEqual(report["accounts"]["account2"]["old_spent"], 44.46)
        self.assertEqual(report["accounts"]["account2"]["floor"], 161.20)
        self.assertEqual(report["accounts"]["account2"]["usable"], 200.0)
        self.assertEqual(report["allowance"]["spent"], 0.0)

    def test_floor_reaches_105_66_when_the_old_allowance_is_used_up(self):
        account2 = self.baseline(account2=305.66, old=100)["accounts"]["account2"]
        self.assertEqual((account2["floor"], account2["usable"]), (105.66, 200.0))
        self.refused(
            "between 0 and 100",
            resources.reconcile,
            self.root,
            "account2",
            idle(304.66),
            split=Split(old=1),
            evidence="earlier job log",
            now=self.now,
        )

    def test_external_spending_reduces_what_new_work_can_use(self):
        account2 = self.baseline(account2=351.20, old=34.46, external=20)["accounts"]["account2"]
        self.assertEqual((account2["floor"], account2["usable"]), (171.20, 180.0))

    def test_baseline_needs_an_exact_attribution_and_is_recorded_once(self):
        def record(split):
            return resources.baseline(
                self.root, "account2", idle(371.20), split=split, evidence="screen", now=self.now
            )

        self.refused("drop of 34.46", record, None)
        self.refused("add up to 30.00", record, Split(old=30))
        self.refused("new must be 0", record, Split(new=34.46))
        record(Split(old=34.46))
        self.refused("already has a baseline", record, Split(old=34.46))

    # Admission

    def test_admission_checks(self):
        self.refused("baseline for account1", self.admit)
        self.baseline()
        cases = {
            "Prepare the job on CPU": dict(ready=False),
            "hard time limit": dict(hard_minutes=0),
            "cleanup margin": dict(cleanup_minutes=0),
            "Reuse it if": dict(reading=Reading(12.20, 5, 1)),
            "no active runtime to reuse": dict(reuse=True),
            "2 active runtimes": dict(reading=Reading(12.20, 9, 2), reuse=True),
            "without an active runtime": dict(reading=Reading(12.20, 5, 0)),
            "more per hour": dict(reading=Reading(12.20, 7, 1), reuse=True),
            "drop of 1.20": dict(balance=11),
            "drop of -1.80": dict(balance=14),
            "below its floor of 0.00": dict(hard_minutes=120),
            "must be a number": dict(balance="nan"),
            "in the future": dict(reading=Reading(12.20, 0, 0, self.now + timedelta(hours=1))),
            "older than the last": dict(
                reading=Reading(12.20, 0, 0, self.now - timedelta(hours=1))
            ),
        }
        for pattern, changes in cases.items():
            with self.subTest(pattern):
                self.refused(pattern, self.admit, **changes)

    def test_account1_is_used_first(self):
        self.baseline()
        self.refused("account1 comes first", self.admit, account="account2", balance=371.20)
        # 6 units per hour for 130 minutes is 13 units, more than account1 has.
        report = self.admit(account="account2", balance=371.20, hard_minutes=120)
        self.assertEqual(report["outstanding"]["reserved_units"], 13.0)
        self.assertEqual(report["accounts"]["account2"]["usable"], 187.0)

    def test_both_accounts_share_the_200_units(self):
        self.baseline()
        self.admit()
        self.later(minutes=50)
        self.close(7.20)
        # 10 units per hour for 20 hours would need the full 200, but only 195 are left.
        large = dict(account="account2", balance=371.20, max_rate=10, cleanup_minutes=30)
        self.refused("has 195.00 left", self.admit, "job-2", hard_minutes=1170, **large)
        report = self.admit("job-2", hard_minutes=1140, **large)
        self.assertEqual(report["allowance"]["held"], 195.0)
        self.assertEqual(report["allowance"]["remaining"], 0.0)
        self.later(hours=19)
        report = self.close(176.20, "job-2")
        self.assertEqual(report["allowance"]["spent"], 200.0)
        # The earlier project still has its 65.54 units above the combined floor.
        self.assertEqual(report["accounts"]["account2"]["last_balance"], 176.20)
        self.assertEqual(report["accounts"]["account2"]["floor"], 171.20)

    def test_external_spending_can_make_the_floor_the_limit(self):
        self.baseline(account1=0, account2=181.20, old=34.46, external=190)
        self.refused(
            "below its floor of 171.20",
            self.admit,
            account="account2",
            balance=181.20,
            hard_minutes=120,
        )
        self.admit(account="account2", balance=181.20)

    def test_reuse_separates_earlier_cost_of_the_running_runtime(self):
        self.baseline(account1=0)
        self.later(minutes=12)
        report = self.admit(
            account="account2",
            reading=Reading(370.20, 5, 1),
            reuse=True,
            split=Split(old=1),
            evidence="earlier project handed over its runtime",
        )
        self.assertTrue(report["outstanding"]["reused"])
        self.assertEqual(report["outstanding"]["balance_before"], 370.20)
        self.assertEqual(report["accounts"]["account2"]["old_spent"], 35.46)
        self.assertEqual(report["allowance"]["spent"], 0.0)

    # Finishing a job

    def test_job_completes_only_after_removal_is_confirmed(self):
        self.baseline()
        report = self.admit()
        self.assertEqual(report["outstanding"]["reserved_units"], 7.0)
        self.assertEqual(report["outstanding"]["hard_deadline"], "2027-01-04T10:00:00+00:00")
        self.assertEqual(report["outstanding"]["cleanup_deadline"], "2027-01-04T10:10:00+00:00")
        self.refused("still holds the only lease", self.admit, "job-2")
        self.refused(
            "Close job job-1",
            resources.reconcile,
            self.root,
            "account1",
            idle(12.20),
            evidence="screen",
            now=self.now,
        )

        self.later(minutes=45)
        self.refused("stays open", self.close, 7.95, removal_confirmed=False)
        self.refused("stays open", self.close, 7.95, reading=Reading(7.95, 0, 1))
        self.refused("stays open", self.close, 7.95, reading=Reading(7.95, 5, 0))
        self.refused("not open", self.close, 7.95, "job-2")
        self.refused(
            "before the job was admitted",
            self.close,
            7.95,
            reading=Reading(7.95, 0, 0, START - timedelta(minutes=1)),
        )

        report = self.close(7.95)
        job = report["jobs"][0]
        self.assertIsNone(report["outstanding"])
        self.assertEqual((job["state"], job["outcome"]), ("closed", "completed"))
        self.assertEqual(
            (job["balance_before"], job["balance_after"], job["charged_units"]), (12.20, 7.95, 4.25)
        )
        self.assertEqual(report["allowance"]["remaining"], 195.75)
        self.refused("already recorded", self.admit, balance=7.95)

    def test_unexpected_cost_or_credit_needs_an_explicit_split(self):
        self.baseline()
        self.admit()
        self.later(minutes=45)
        self.refused("drop of 9.20", self.close, 3.00)  # More than the 7 reserved.
        self.refused("drop of -87.80", self.close, 100)
        report = self.close(3.00, split=Split(new=4.20, external=5))
        self.assertEqual(report["allowance"]["spent"], 4.20)
        self.assertEqual(report["accounts"]["account1"]["external_spent"], 5.0)

    def test_late_billing_can_be_charged_and_a_mistake_corrected(self):
        self.baseline()
        self.admit()
        self.later(minutes=45)
        self.close(8.00)
        self.later(minutes=5)
        self.refused("drop of 0.30", self.admit, "job-2", balance=7.70)

        def reconcile(split):
            return resources.reconcile(
                self.root,
                "account1",
                idle(7.70),
                split=split,
                evidence="late billing",
                now=self.now,
            )

        self.assertEqual(reconcile(Split(new=0.30))["allowance"]["spent"], 4.50)
        self.assertEqual(reconcile(Split(new=-0.10, external=0.10))["allowance"]["spent"], 4.40)
        self.refused("cannot be negative", reconcile, Split(new=-5, external=5))

    # Interrupted jobs

    def test_interrupted_job_keeps_its_lease_until_removal_is_confirmed(self):
        self.baseline()
        self.admit()
        self.later(minutes=20)
        report = resources.interrupt(self.root, "job-1", "client disconnected", now=self.now)
        self.assertEqual(report["unconfirmed_jobs"], ["job-1"])
        self.assertEqual(report["allowance"]["held"], 7.0)
        self.refused("still holds the only lease", self.admit, "job-2")
        self.refused("already marked", resources.interrupt, self.root, "job-1", "again")

        # After 2 hours an unremoved runtime may have cost 12 units, above the 7 reserved.
        self.later(minutes=100)
        self.assertAlmostEqual(self.status()["outstanding"]["worst_case_units"], 12, delta=0.01)

        report = self.close(9.20, outcome="interrupted")
        self.assertEqual(report["unconfirmed_jobs"], [])
        self.assertEqual(report["jobs"][0]["interrupted_reason"], "client disconnected")
        self.assertEqual(report["allowance"]["spent"], 3.0)

    def test_forgotten_job_becomes_overdue_without_a_new_record(self):
        self.baseline()
        self.admit()
        for minutes, state in ((59, "open"), (1, "cleanup"), (10, "overdue")):
            self.later(minutes=minutes)
            self.assertEqual(self.status()["outstanding"]["state"], state)
        self.assertEqual(self.status()["unconfirmed_jobs"], ["job-1"])

    # Storage

    def test_wrong_or_linked_roots_are_refused(self):
        other = self.base / "elsewhere"
        other.mkdir()
        linked = self.base / "linked"
        linked.symlink_to(self.base / "research", target_is_directory=True)
        for root in (other, linked / self.root.name):
            with self.subTest(root), self.assertRaisesRegex(ResourceError, "non-symlink"):
                resources.baseline(root, "account1", idle(1), evidence="screen")
        self.assertEqual(list(other.iterdir()), [])
        self.assertEqual(list(self.root.iterdir()), [])

        (self.root / "database").symlink_to(other, target_is_directory=True)
        with self.assertRaisesRegex(ResourceError, "link refused"):
            resources.baseline(self.root, "account1", idle(1), evidence="screen")
        self.assertEqual(list(other.iterdir()), [])

    def test_linked_database_files_are_refused(self):
        folder = self.root / "database"
        folder.mkdir()
        victim = self.base / "victim"
        victim.write_bytes(b"")
        name = resources.database_path(self.root).name
        for suffix in ("", "-journal", "-wal", "-shm"):
            for link in (os.symlink, os.link):
                with self.subTest(suffix=suffix, link=link.__name__):
                    path = folder / (name + suffix)
                    link(victim, path)
                    with self.assertRaisesRegex(ResourceError, "without links"):
                        resources.baseline(self.root, "account1", idle(1), evidence="screen")
                    with self.assertRaisesRegex(ResourceError, "without links"):
                        resources.status(self.root)
                    path.unlink()
        os.symlink(self.base / "missing", folder / name)
        with self.assertRaisesRegex(ResourceError, "without links"):
            resources.baseline(self.root, "account1", idle(1), evidence="screen")
        self.assertEqual(victim.read_bytes(), b"")
        self.assertFalse((self.base / "missing").exists())

    def test_ledger_entries_cannot_be_changed(self):
        self.baseline()
        connection = sqlite3.connect(resources.database_path(self.root))
        self.addCleanup(connection.close)
        for statement in ("UPDATE ledger SET new_units = 0", "DELETE FROM ledger"):
            with self.subTest(statement), self.assertRaises(sqlite3.IntegrityError):
                connection.execute(statement)
            connection.rollback()

    def test_crash_during_a_write_is_rolled_back_from_the_journal(self):
        self.baseline()
        before = self.status()
        # The tiny cache makes SQLite write unfinished pages to the database file.
        script = (
            "import os, sys\n"
            "from pathlib import Path\n"
            "from ag2_research import resources\n"
            "with resources._transaction(Path(sys.argv[1])) as connection:\n"
            "    connection.execute('PRAGMA cache_size = 1')\n"
            "    for _ in range(12):\n"
            '        connection.execute("INSERT INTO ledger SELECT NULL, recorded_at, observed_at,"\n'
            "            \" 'reconcile', account, NULL, 0, 0, 0, 5, 0, 0, evidence FROM ledger\")\n"
            "    os._exit(9)\n"
        )
        path = resources.database_path(self.root)
        size = path.stat().st_size
        crashed = subprocess.run(
            [sys.executable, "-B", "-c", script, str(self.root)],
            env={**os.environ, "PYTHONPATH": str(SOURCE)},
            timeout=60,
        )
        self.assertEqual(crashed.returncode, 9)
        self.assertGreater(path.stat().st_size, size)
        self.assertTrue(path.with_name(path.name + "-journal").exists())
        self.assertEqual(self.status(), before)
        self.assertEqual(path.stat().st_size, size)
        self.admit()

    def test_only_one_of_many_processes_gets_the_lease(self):
        reading = ("--balance", "12.20", "--rate", "0", "--assignments", "0")

        def race(commands):
            processes = [self.command(*command) for command in commands]
            results = [
                (*process.communicate(timeout=60), process.returncode) for process in processes
            ]
            self.assertEqual(sorted(code for _, _, code in results), [0] + [1] * 7)
            return [error for _, error, code in results if code]

        # All eight also race to create the database.
        errors = race([("baseline", "--account", "account1", "--evidence", "screen", *reading)] * 8)
        self.assertTrue(all("already has a baseline" in error for error in errors), errors)
        errors = race(
            [
                (
                    "admit",
                    "--job",
                    f"job-{number}",
                    "--account",
                    "account1",
                    "--session",
                    "ag2",
                    "--ready",
                    "--max-rate",
                    "6",
                    "--hard-minutes",
                    "60",
                    *reading,
                )
                for number in range(8)
            ]
        )
        self.assertTrue(all("only lease" in error for error in errors), errors)
        self.assertEqual(len(resources.status(self.root)["jobs"]), 1)

    # Command line

    def test_documented_example_runs(self):
        text = resources.__doc__.replace("\\\n", " ").replace(
            '"$ROOT"', shlex.quote(str(self.root))
        )
        commands = [
            shlex.split(line)[4:]
            for line in text.splitlines()
            if line.startswith("  python -B -m ag2_research.resources")
        ]
        self.assertEqual(
            [command[2] for command in commands],
            ["status", "baseline", "baseline", "admit", "close"],
        )
        for command in commands:
            output = io.StringIO()
            with contextlib.redirect_stdout(output):
                self.assertEqual(resources.main(command), 0)
        report = json.loads(output.getvalue())
        self.assertEqual(report["allowance"]["spent"], 4.25)
        self.assertEqual(report["accounts"]["account2"]["floor"], 171.20)

    def test_refused_command_reports_json_and_exit_code_1(self):
        process = self.command("interrupt", "--job", "missing", "--reason", "disconnected")
        output, error = process.communicate(timeout=60)
        self.assertEqual((process.returncode, output), (1, ""))
        self.assertEqual(json.loads(error), {"error": "Job missing is not open."})


if __name__ == "__main__":
    unittest.main()
