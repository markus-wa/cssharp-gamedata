#!/usr/bin/env python3
"""Tests for snapshots.py: python3 -m unittest discover -s publisher"""

import pathlib
import tempfile
import unittest

import snapshots


class SnapshotsTest(unittest.TestCase):
    def setUp(self):
        self.root = pathlib.Path(self.enterContext(tempfile.TemporaryDirectory()))
        # 900 sorts after 1000 as text; Windows lags Linux by one build; "latest" is no SourceRevision.
        for path in ("900/linux.json", "900/windows.json", "1000/build.json", "1000/linux.json", "latest/linux.json"):
            (self.root / "snapshots" / path).parent.mkdir(parents=True, exist_ok=True)
            (self.root / "snapshots" / path).write_text("{}")

    def test_builds_are_the_source_revision_directories_in_numeric_order(self):
        self.assertEqual([build.name for build in snapshots.builds(self.root)], ["900", "1000"])

    def test_newest_is_the_highest_source_revision_with_a_snapshot_for_the_os(self):
        self.assertEqual(snapshots.newest(self.root, "linux"), self.root / "snapshots/1000/linux.json")
        self.assertEqual(snapshots.newest(self.root, "windows"), self.root / "snapshots/900/windows.json")

    def test_newest_before_a_source_revision_is_strictly_older(self):
        self.assertEqual(snapshots.newest(self.root, "linux", before="1000"), self.root / "snapshots/900/linux.json")
        self.assertIsNone(snapshots.newest(self.root, "linux", before="900"))
        self.assertIsNone(snapshots.newest(self.root, "macos"))


if __name__ == "__main__":
    unittest.main()
