#!/usr/bin/env python3
"""Tests for check-action-pins.sh: python3 -m unittest discover -s .github"""

import pathlib
import subprocess
import tempfile
import unittest

SCRIPT = pathlib.Path(__file__).resolve().parent / "check-action-pins.sh"
SHA = "3d3c42e5aac5ba805825da76410c181273ba90b1"


def check(workflow):
    with tempfile.TemporaryDirectory() as directory:
        (pathlib.Path(directory) / "workflow.yml").write_text(workflow)
        return subprocess.run(["bash", SCRIPT, directory], capture_output=True, text=True)


class CheckActionPinsTest(unittest.TestCase):
    def test_sha_pinned_and_local_actions_pass(self):
        result = check(f"steps:\n  - uses: actions/checkout@{SHA} # v7.0.1\n"
                       f"  - name: x\n    uses: 'actions/upload-artifact@{SHA}'\n"
                       f"  - uses: ./local-action\n")
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_tags_branches_and_short_shas_fail_and_are_named(self):
        for ref in ("actions/checkout@v7", "actions/checkout@main", f"actions/checkout@{SHA[:12]}",
                    f'"actions/checkout@{SHA[:39]}"', "docker://alpine:3", f"owner/repo/path@{SHA}x"):
            with self.subTest(ref):
                result = check(f"steps:\n  - uses: actions/checkout@{SHA}\n  -   uses: {ref}\n")
                self.assertEqual(result.returncode, 1)
                self.assertIn("workflow.yml:3", result.stderr)


if __name__ == "__main__":
    unittest.main()
