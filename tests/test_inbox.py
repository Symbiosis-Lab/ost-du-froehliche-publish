from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from inbox import deliver


class Delivery(TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.page = self.root / "Eingang/test.md"
        self.page.parent.mkdir()
        self.page.write_bytes(b"---\nentry: 42\n---\n\nSynthetic submission")
        self.files = {}

    def dav(self, method, key, data=None, headers=None):
        if method == "GET":
            return 200, self.files[key]
        self.assertEqual(headers, {"If-None-Match": "*"})
        if key in self.files:
            return 412, b""
        self.files[key] = data
        return 201, b""

    def test_moving_entry_does_not_resubmit(self):
        self.assertEqual(deliver(self.root, "Review", self.dav), 1)
        self.files.clear()
        self.assertEqual(deliver(self.root, "Review", self.dav), 0)
        self.assertFalse(self.files)

    def test_conflict_blocks_receipt_and_retry_verifies(self):
        key = "Review/Eingang/test.md"
        self.files[key] = b"Edited"
        with self.assertRaises(RuntimeError):
            deliver(self.root, "Review", self.dav)
        self.assertEqual(self.files[key], b"Edited")
        self.files[key] = self.page.read_bytes()
        self.assertEqual(deliver(self.root, "Review", self.dav), 1)
