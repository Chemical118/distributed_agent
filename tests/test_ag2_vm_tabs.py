"""Exercise Chrome tab ownership and the handoff contract without a real desktop."""
from pathlib import Path
import importlib.util
import json
import tempfile
import unittest
from unittest.mock import patch

PATH = Path(__file__).resolve().parents[1] / "scripts/ag2_workspace/vm_tabs.py"
spec = importlib.util.spec_from_file_location("vm_tabs", PATH)
tabs = importlib.util.module_from_spec(spec)
spec.loader.exec_module(tabs)


class TabTests(unittest.TestCase):
    def setUp(self):
        root = tempfile.TemporaryDirectory()
        self.addCleanup(root.cleanup)
        self.folder = Path(root.name).resolve()
        remote = patch.object(tabs, "desktop")
        self.desktop = remote.start()
        self.addCleanup(remote.stop)
        self.desktop.return_value = dict(stamp="session", ids=["old"])
        self.op("before")
        self.receipt = self.folder / "article.json"

    def op(self, action, host="example.org", confirmed=False):
        return tabs.run(self.folder, "article", action, host, confirmed)

    def test_fresh_snapshot_is_required(self):
        with self.assertRaises(ValueError):
            self.op("before")
        with patch.object(tabs.time, "time", return_value=tabs.time.time()+1900):
            with self.assertRaises(ValueError):
                self.op("done")
        self.assertEqual(self.desktop.call_count, 1)

    def test_failed_check_keeps_record(self):
        self.desktop.side_effect = RuntimeError("multiple tabs")
        before = self.receipt.read_bytes()
        with self.assertRaises(RuntimeError):
            self.op("done")
        self.assertEqual(before, self.receipt.read_bytes())

    def test_close_only_after_positive_confirmation(self):
        self.desktop.return_value = {"closed": False}
        with self.assertRaises(RuntimeError):
            self.op("done")
        self.assertTrue(self.receipt.exists())
        self.desktop.return_value = {"closed": True}
        self.op("done")
        self.assertFalse(self.receipt.exists())

    def test_waiting_tab_is_protected(self):
        self.desktop.return_value = dict(grouped=True, stamp="session", target="new")
        self.op("wait")
        self.assertEqual(set(json.loads(self.receipt.read_text())), {"ts","target","stamp"})
        with self.assertRaises(ValueError):
            self.op("done")
        with self.assertRaises(ValueError):
            self.op("resolve")
        self.desktop.return_value = {"closed": True}
        self.op("resolve", confirmed=True)
        self.assertEqual(self.desktop.call_args.args[0]["target"], "new")
        self.assertFalse(self.receipt.exists())

    def test_no_urls_paths_or_cross_session_reuse(self):
        with self.assertRaises(ValueError):
            self.op("done", "example.org/private?access=hidden")
        with self.assertRaises(ValueError):
            tabs.run(self.folder, "../x", "before")
        with self.assertRaises(FileNotFoundError):
            tabs.run(self.folder/"other", "article", "done", "example.org")
        self.assertEqual(self.desktop.call_count,1)

    def test_manual_cleanup_does_not_touch_the_vm(self):
        with self.assertRaises(ValueError):
            self.op("forget")
        self.op("forget", confirmed=True)
        self.assertEqual(self.desktop.call_count,1)
        self.assertFalse(self.receipt.exists())
