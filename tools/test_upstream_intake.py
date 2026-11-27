#!/usr/bin/env python3
"""Tests for upstream_intake.py: python3 -m unittest discover -s tools"""

import json
import os
import pathlib
import shutil
import subprocess
import tempfile
import unittest

import upstream_intake

REPO = pathlib.Path(__file__).resolve().parent.parent
SEED = REPO / "snapshots" / "11268945"
# The fork checkout whose `origin` is upstream (roflmuffin/CounterStrikeSharp).
FORK = pathlib.Path(os.environ.get("CSSHARP_FORK_REPO", pathlib.Path.home() / "dev/other/CounterStrikeSharp"))
GAMEDATA = "configs/addons/counterstrikesharp/gamedata/gamedata.json"
# Upstream's Nov 12/13 edits: 2eb9a57d (Game Update 1.41.9.7) and c1b3d1f3 (#1493, nav mesh on Windows).
CLIENT_PRINT_LINUX_BEFORE = "55 48 8D 05 ? ? ? ? 48 89 E5 41 57 4D 89 CF"
NAV_MESH_WINDOWS_BEFORE = "48 83 3D ? ? ? ? ? 0F 95 C0 C3 CC CC CC CC C2"
NAV_MESH_COMMIT = "c1b3d1f386933d9cd9d9cb736e126cc93731374e"


def git(repo, *args):
    return subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True, text=True).stdout


def init_repo(path):
    path.mkdir(parents=True)
    git(path, "init", "-q", "-b", "main")
    git(path, "config", "user.name", "test")
    git(path, "config", "user.email", "test@example.com")
    git(path, "config", "commit.gpgsign", "false")
    return path


def commit_all(repo, message):
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", message)
    return git(repo, "rev-parse", "HEAD").strip()


def dump(document):
    return json.dumps(document, indent=2, ensure_ascii=False) + "\n"


class UpstreamIntakeTest(unittest.TestCase):
    def setUp(self):
        self.dir = pathlib.Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.dir)
        self.root = init_repo(self.dir / "data")

    def add_snapshot(self, revision, os_name, document):
        path = self.root / "snapshots" / revision / f"{os_name}.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(dump(document))

    def snapshot_on(self, branch, revision, os_name):
        return json.loads(git(self.root, "show", f"{branch}:snapshots/{revision}/{os_name}.json"))

    def intake(self, upstream, ref):
        upstream_intake.main(["--upstream-repo", str(upstream), "--ref", ref, str(self.root)])

    def branches(self):
        return git(self.root, "branch", "--format=%(refname:short)").split()

    @unittest.skipUnless((FORK / ".git").exists(), f"no fork checkout at {FORK}")
    def test_replay_of_upstreams_nov_13_edits_proposes_exactly_those_keys(self):
        try:
            git(FORK, "cat-file", "-e", NAV_MESH_COMMIT)
        except subprocess.CalledProcessError:
            self.skipTest(f"{FORK} lacks upstream commit {NAV_MESH_COMMIT}")
        # The seed is upstream as of c1b3d1f3 plus our additive fields. Put back the values from before the edits.
        seed = json.loads((SEED / "linux.json").read_text())
        before = json.loads(dump(seed))
        before["ClientPrint"]["signatures"]["linux"] = CLIENT_PRINT_LINUX_BEFORE
        before["CCSNavArea_IsValidNavMesh"]["signatures"]["windows"] = NAV_MESH_WINDOWS_BEFORE
        for os_name in ("linux", "windows"):
            self.add_snapshot("11268945", os_name, before)
        commit_all(self.root, "before")

        self.intake(FORK, NAV_MESH_COMMIT)

        branch = "upstream-intake/c1b3d1f38693"
        self.assertIn(branch, self.branches())
        for os_name in ("linux", "windows"):
            self.assertEqual(self.snapshot_on(branch, "11268945", os_name), seed)
        message = git(self.root, "log", "-1", "--format=%B", branch)
        rows = [line for line in message.splitlines() if line.startswith("| `")]
        self.assertEqual(sorted({row.split("|")[1].strip() for row in rows}),
                         ["`CCSNavArea_IsValidNavMesh`", "`ClientPrint`"])
        self.assertEqual(len(rows), 4)  # each key in linux.json and windows.json
        nav_mesh = next(row for row in rows if "IsValidNavMesh" in row)
        self.assertIn('"48 83 3D 90 39 56 01 00 0F 95 C0 C3"', nav_mesh)
        self.assertIn(f'"{NAV_MESH_WINDOWS_BEFORE}"', nav_mesh)
        self.assertIn("c1b3d1f3", nav_mesh)
        self.assertIn("2eb9a57d", next(row for row in rows if "ClientPrint" in row))

    def upstream_repo(self, *versions):
        """A git repo with one commit per gamedata.json version; returns the commit ids."""
        upstream = init_repo(self.dir / "upstream")
        (upstream / GAMEDATA).parent.mkdir(parents=True)
        commits = []
        for version in versions:
            (upstream / GAMEDATA).write_text(dump(version))
            commits.append(commit_all(upstream, f"version {len(commits)}"))
        return upstream, commits

    def test_no_differences_opens_no_pull_request(self):
        upstream, _ = self.upstream_repo({"Foo": {"offsets": {"windows": 1, "linux": 2}}})
        self.add_snapshot("100", "linux", {"Foo": {"offsets": {"windows": 1, "linux": 2}, "vtable": {"class": "C"}},
                                           "ISource2Server::GameFrame": {"offsets": {"linux": 3}}})
        commit_all(self.root, "seed")

        self.intake(upstream, "main")

        self.assertEqual(self.branches(), ["main"])
        self.assertEqual(git(self.root, "status", "--porcelain"), "")

    def test_our_additive_fields_and_kills_survive_while_upstream_values_are_taken(self):
        upstream, commits = self.upstream_repo(
            {"Foo": {"offsets": {"windows": 1, "linux": 2}}, "Sig": {"signatures": {"linux": "AA"}}},
            {"Foo": {"offsets": {"windows": 1, "linux": 5}}, "Sig": {"signatures": {"linux": "BB"}},
             "New": {"offsets": {"linux": 7}}})
        ours = {"Foo": {"offsets": {"windows": 1, "linux": 2},
                        "vtable": {"class": "C", "linux": {"window": ["ab"], "size": 9}}},
                "Sig": {"signatures": {"linux": ""}},
                "ISource2Server::GameFrame": {"offsets": {"linux": 3}},
                "disabledEngineFeatures": [{"id": "cssharp.server/x", "reason": "crashes"}]}
        self.add_snapshot("100", "windows", ours)
        self.add_snapshot("200", "linux", ours)
        self.add_snapshot("50", "linux", {"Foo": {"offsets": {"windows": 1, "linux": 2}}})
        commit_all(self.root, "seed")

        self.intake(upstream, "main")

        expected = json.loads(dump(ours))
        expected["Foo"]["offsets"]["linux"] = 5
        expected["New"] = {"offsets": {"linux": 7}}
        branch = f"upstream-intake/{commits[1][:12]}"
        self.assertEqual(self.snapshot_on(branch, "200", "linux"), expected)
        self.assertEqual(self.snapshot_on(branch, "100", "windows"), expected)
        self.assertEqual(self.snapshot_on(branch, "50", "linux"), {"Foo": {"offsets": {"windows": 1, "linux": 2}}})
        title, body = git(self.root, "log", "-1", "--format=%B", branch).split("\n\n", 1)
        self.assertEqual(title, f"Upstream Gamedata intake from {commits[1][:12]}: Foo, New")
        self.assertIn("| `Foo` | `offsets.linux` | `5` | `2` | `snapshots/200/linux.json` | "
                      f"`{commits[1][:7]}` version 1 |", body)
        self.assertIn("| `New` | (entry) | `{\"offsets\": {\"linux\": 7}}` | (missing) |", body)
        kills = body.split("Kill Switches kept", 1)[1]
        self.assertIn("| `Sig` | `signatures.linux` | `\"BB\"` | `\"\"` |", kills)
        self.assertEqual(git(self.root, "branch", "--show-current").strip(), "main")


if __name__ == "__main__":
    unittest.main()
