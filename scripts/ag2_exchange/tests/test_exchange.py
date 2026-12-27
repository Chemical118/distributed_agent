"""Synthetic fixtures only. No model access and no live mailbox changes."""
import datetime as dt
import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import exchange
from exchange import A, B, Exchange, KST, atomic, cycle, dump, validate


def example(topic):
    return dict(question=topic, evidence="공개된 집계", limits="예비 검토", overlap="GSE12345",
                request="추가 대조 자료 확인", source="notes/public.md#L3")


class Handoffs(unittest.TestCase):
    def setUp(self):
        temp=tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root=Path(temp.name).resolve()/".codex/ag2-exchange"
        (root/"history").mkdir(parents=True)
        self.x=Exchange(root)
        for role in (A,B):
            self.x.dirs[role].mkdir(parents=True)
            self.save(role,example(role))
        self.t=dt.datetime(2026,12,26,19,19,tzinfo=KST)

    def save(self,role,data):
        atomic(self.x.dirs[role]/"outbox.json",dump(data))

    def test_slots(self):
        midnight=dt.datetime(2026,12,27,0,tzinfo=KST)
        for offset in range(-360,1441):
            instant=midnight+dt.timedelta(minutes=offset)
            expected=(midnight+dt.timedelta(hours=6*(offset//360))).strftime("%Y%m%dT%H00")
            self.assertEqual(cycle(instant.astimezone(dt.timezone.utc)),expected)
        for hour in [0,6,12,18]:
            t=midnight.replace(hour=hour)
            self.assertNotEqual(cycle(t),cycle(t-dt.timedelta(seconds=1)))

    def test_first_midnight_after_manual_test(self):
        manual=self.x.publish(self.t,test=True)
        self.assertEqual(manual["slot"],"20261226T1900")
        for role in (A,B):
            self.x.ack(role,manual["slot"])
        midnight=dt.datetime(2026,12,27,0,tzinfo=KST)
        self.assertEqual(self.x.publish(midnight-dt.timedelta(seconds=1)),manual)
        overnight=self.x.publish(midnight)
        self.assertEqual(overnight["slot"],"20261227T0000")
        self.assertFalse(overnight["test"])
        for role in (A,B):
            self.assertEqual(self.x.wait(role),"20261227T0000")
            self.assertEqual(overnight[role]["status"],"same")
        self.assertEqual(self.x.publish(midnight+dt.timedelta(seconds=1)),overnight)
        self.assertEqual(len(list(self.x.history.glob("*.json"))),2)
        self.assertEqual(self.x.load(manual["slot"]),manual)

    def test_delivery_and_receipt(self):
        rec=self.x.publish(self.t)
        for role,peer in ((A,B),(B,A)):
            self.assertEqual(self.x.wait(role),rec["slot"])
            self.assertEqual(self.x.inbox(role)["card"],example(peer))
            self.assertEqual(self.x.acked(role),None)
            self.x.ack(role,rec["slot"])
            self.assertEqual(self.x.acked(role),rec["slot"])
        self.assertEqual(os.stat(self.x.base/"latest.md").st_mode & 0o777,0o600)

    def test_cutoff_and_same_content(self):
        r=self.x.publish(self.t)
        self.save(A,example("updated"))
        self.assertEqual(self.x.publish(self.t+dt.timedelta(minutes=5)),r)
        n=self.x.publish(self.t+dt.timedelta(hours=6))
        self.assertEqual(n[A]["status"],"new")
        self.assertEqual(n[B]["status"],"same")
        self.assertEqual(self.x.inbox(B)["card"]["question"],"updated")
        self.assertEqual(self.x.inbox(B,r["slot"])["card"]["question"],A)
        self.x.ack(A,n["slot"])
        with self.assertRaises(ValueError):
            self.x.ack(A,r["slot"])

    def test_missing_and_invalid_dont_leak(self):
        self.save(A,example("masked@example.invalid"))
        (self.x.dirs[B]/"outbox.json").unlink()
        r=self.x.publish(self.t)
        self.assertEqual(r[A],{"status":"withheld"})
        self.assertEqual(r[B],{"status":"missing"})
        for f in [self.x.base/"latest.md",self.x.history/(r["slot"]+".json")]:
            self.assertNotIn("masked@",f.read_text())

    def test_refuse_links_and_identifiers(self):
        for card in (dict(example(A),source="../file.md"),example("GSM1234567"),example("https://example.test"),
                     example("a\nb"),example("a"*351),dict(example(A),extra="hidden")):
            with self.assertRaises(ValueError):
                validate(card)
        path=self.x.dirs[A]/"outbox.json"
        path.unlink()
        path.symlink_to(self.x.dirs[B]/"outbox.json")
        r=self.x.publish(self.t)
        self.assertEqual(r[A],{"status":"withheld"})
        self.assertEqual(self.x.inbox(A)["card"],example(B))


class ReviewReceipts(unittest.TestCase):
    day = "20261227"

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        base = self.root / ".codex/ag2-exchange"
        (base / "history").mkdir(parents=True)
        (self.root / "daily_report").mkdir()
        self.box = Exchange(base)
        for folder in self.box.dirs.values():
            folder.mkdir(parents=True)
        self.relay = shutil.copyfile(exchange.__file__, base / "exchange.py")

    def publish(self, text, day=day, **metadata):
        rec = dict(day=day, sha256=hashlib.sha256(text.encode()).hexdigest(), **metadata)
        atomic(self.root / "daily_report" / (day[4:] + ".md"), text)
        atomic(self.box.history / (day + ".ready"), dump(rec))
        return rec

    def ack_path(self, owner):
        return self.box.dirs[owner] / "review-ack.json"

    def wait(self, owner):
        # Exercise the real inotify setup and dispatch without a seven-hour wait.
        with patch("exchange.select.select", return_value=([], [], [])):
            return self.box.wait(owner)

    def cli(self, *args, success=True):
        result = subprocess.run([sys.executable, "-I", "-B", self.relay, *args],
                                cwd=self.root, capture_output=True, text=True, timeout=5)
        self.assertEqual(result.returncode == 0, success, result.stderr or result.stdout)
        return result.stdout if success else result.stderr

    def test_corrected_review_once_per_owner_with_existing_receipts(self):
        old = self.publish("이전판\n")
        for owner in (A, B):
            atomic(self.ack_path(owner), dump(dict(old, at="2026-12-27 01:00:00 KST")))
            self.assertIsNone(self.wait(owner))
        new = self.publish("정정판\n", previous_sha256=old["sha256"])
        self.assertIn(f"review pending {[A, B]}", self.cli("status"))
        for owner in (A, B):
            self.assertEqual(self.wait(owner), "review 20261227")
            output = self.cli("read-review", owner, self.day)
            self.assertIn(new["sha256"], output.splitlines()[0])
            self.assertIn("정정판", output)
            self.assertEqual(json.loads(self.ack_path(owner).read_text())["sha256"], old["sha256"])
            # Both the explicit and the original command must bind to this read.
            args = [new["sha256"]] if owner == A else []
            self.cli("ack-review", owner, self.day, *args)
            self.assertEqual(json.loads(self.ack_path(owner).read_text())["sha256"], new["sha256"])
            self.assertIsNone(self.wait(owner))
        self.publish("정정판\n", previous_sha256=old["sha256"], restored=True)
        for owner in (A, B):
            self.assertIsNone(self.wait(owner))
        self.assertIn("review pending []", self.cli("status"))

    def test_single_wait_wakes_on_atomic_replacement(self):
        old = self.publish("초판")
        atomic(self.ack_path(A), dump(old))
        select = exchange.select.select

        def replace_before_select(readers, writers, errors, timeout):
            self.assertEqual(block.call_count, 1)
            self.publish("정정판", previous_sha256=old["sha256"])
            return select(readers, writers, errors, 1)

        with patch("exchange.select.select", side_effect=replace_before_select) as block:
            self.assertEqual(self.box.wait(A), "review 20261227")
        block.assert_called_once()

    def test_day_only_legacy_receipt_and_latest_day_only(self):
        old = self.publish("첫 보고서")
        atomic(self.ack_path(A), dump({"day": self.day}))
        self.assertIsNone(self.wait(A))
        self.publish("정정", previous_sha256=old["sha256"])
        self.assertEqual(self.wait(A), "review 20261227")
        newer = self.publish("정정", day="20261228")
        self.assertEqual(self.wait(A), "review 20261228")
        atomic(self.ack_path(A), dump(newer))
        self.publish("다시 정정", previous_sha256=old["sha256"])
        self.assertIsNone(self.wait(A))
        (self.box.history / "20261228.ready").unlink()
        self.assertIsNone(self.wait(A))
        with self.assertRaisesRegex(ValueError, "rewind"):
            self.box.ack_review(A, self.day, old["sha256"])
        self.assertEqual(json.loads(self.ack_path(A).read_text()), newer)

    def test_explicit_hash_still_requires_a_read_by_this_owner(self):
        old = self.publish("기존")
        self.cli("read-review", A, self.day)
        self.cli("ack-review", B, self.day, old["sha256"], success=False)
        self.assertFalse(self.ack_path(B).exists())
        new = self.publish("수정")
        self.cli("ack-review", A, self.day, new["sha256"], success=False)
        self.assertFalse(self.ack_path(A).exists())
        self.cli("read-review", A, self.day)
        self.cli("ack-review", A, self.day, new["sha256"])
        self.cli("ack-review", A, self.day, new["sha256"])

    def test_stale_read_never_acknowledges_unseen_replacement(self):
        old = self.publish("처음")
        self.cli("read-review", A, self.day)
        new = self.publish("다음")  # No previous_sha256 hint is required for version checks.
        for args in ([], [old["sha256"]]):
            self.assertIn("read-review", self.cli("ack-review", A, self.day, *args, success=False))
        self.cli("ack-review", B, self.day, success=False)
        for owner in (A, B):
            self.assertFalse(self.ack_path(owner).exists())
            self.assertEqual(self.wait(owner), "review 20261227")
        self.cli("read-review", A, self.day)
        self.cli("ack-review", A, self.day)
        self.assertEqual(json.loads(self.ack_path(A).read_text())["sha256"], new["sha256"])
        self.assertIsNone(self.wait(A))
        self.assertEqual(self.wait(B), "review 20261227")

    def test_overlapping_reads_require_explicit_hash_and_stale_retry_cannot_rewind(self):
        old = self.publish("첫 판")
        self.cli("read-review", A, self.day)
        new = self.publish("둘째 판", previous_sha256=old["sha256"])
        self.cli("read-review", A, self.day)
        self.cli("ack-review", A, self.day, success=False)
        self.assertFalse(self.ack_path(A).exists())
        self.cli("ack-review", A, self.day, new["sha256"])
        saved = self.ack_path(A).read_bytes()
        self.cli("ack-review", A, self.day, old["sha256"], success=False)
        self.assertEqual(self.ack_path(A).read_bytes(), saved)
        self.assertIsNone(self.wait(A))

    def test_ready_replaced_while_report_is_being_read(self):
        old = self.publish("초판")
        self.cli("read-review", A, self.day)
        read_bytes = Path.read_bytes

        def replace_after_read(path):
            data = read_bytes(path)
            self.publish("정정판", previous_sha256=old["sha256"])
            return data

        with patch.object(Path, "read_bytes", replace_after_read):
            with self.assertRaisesRegex(ValueError, "changed"):
                self.box.ack_review(A, self.day, old["sha256"])
        self.assertFalse(self.ack_path(A).exists())
        self.assertEqual(self.wait(A), "review 20261227")

    def test_replacement_at_ack_rename_leaves_the_new_version_pending(self):
        old = self.publish("초판")
        self.cli("read-review", A, self.day)

        def replace_before_commit(path, data):
            self.assertEqual(path, self.ack_path(A))
            self.publish("정정판", previous_sha256=old["sha256"])
            atomic(path, data)

        with patch("exchange.atomic", side_effect=replace_before_commit):
            with self.assertRaisesRegex(ValueError, "changed"):
                self.box.ack_review(A, self.day)
        self.assertEqual(json.loads(self.ack_path(A).read_text())["sha256"], old["sha256"])
        self.assertEqual(self.wait(A), "review 20261227")
        self.cli("read-review", A, self.day)
        self.cli("ack-review", A, self.day)
        self.assertIsNone(self.wait(A))

    def test_summary_has_priority_and_report_bytes_must_still_match(self):
        old = self.publish("처음")
        atomic(self.ack_path(A), dump(old))
        new = self.publish("수정", previous_sha256=old["sha256"])
        slot = self.box.publish(dt.datetime(2026, 12, 27, 6, tzinfo=KST))["slot"]
        self.assertEqual(self.wait(A), slot)
        self.box.ack(A, slot)
        self.assertEqual(self.wait(A), "review 20261227")
        self.cli("read-review", A, self.day)
        atomic(self.root / "daily_report/1227.md", "발행 전 교체")
        self.cli("ack-review", A, self.day, new["sha256"], success=False)
        self.cli("read-review", A, self.day, success=False)
        self.assertEqual(json.loads(self.ack_path(A).read_text()), old)
        self.assertEqual(self.box.acked(A), slot)


if __name__=="__main__":
    unittest.main()
