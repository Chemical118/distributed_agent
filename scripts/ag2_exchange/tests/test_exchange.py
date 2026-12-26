"""Synthetic fixtures only. No model access and no live mailbox changes."""
import datetime as dt
import os
import tempfile
import unittest
from pathlib import Path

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


if __name__=="__main__":
    unittest.main()
