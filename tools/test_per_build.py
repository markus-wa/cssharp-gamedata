#!/usr/bin/env python3
"""Tests for per_build.py: python3 -m unittest discover -s tools

The boot is faked by a fork checkout whose eng/e2e/run.sh writes a canned e2e output dir, so every case runs the job
as the timer does, through its real data repo, archive marker and pull request step. The dry run on the archived pair
1.41.9.7 -> 1.42.0.1 boots a real server: laptop only, opt in with CSS_CI_DRY_RUN_FORK=<fork checkout>.
"""

import json
import os
import pathlib
import shutil
import stat
import subprocess
import tempfile
import unittest

import per_build

HERE = pathlib.Path(__file__).resolve().parent
OLD_REPORT = """\
[14:26:19.511] CSSharp: Bindings for build 1.0.0 (SourceRevision 100): all 114 resolved, 4 unverified
14:26:19 [INFO] (cssharp:Core) Engine Features for build 1.0.0 (SourceRevision 100): all 72 available
  Gamedata: bundled gamedata.json
14:26:19 [INFO] (cssharp:Core) Loading Admins from admins.json
"""
HEALED_REPORT = """\
[14:26:19.511] CSSharp: Bindings for build 2.0.0 (SourceRevision 200): all 114 resolved, 1 healed, 4 unverified
14:26:19 [INFO] (cssharp:Core) Engine Features for build 2.0.0 (SourceRevision 200): all 72 available
  Gamedata: bundled gamedata.json
  Healed ISource2Server::GameFrame: CSource2Server (server) slot 19 -> 20, window [a, b, c] matched once within 8 slots
14:26:19 [INFO] (cssharp:Core) Loading Admins from admins.json
"""
SMOKE_OK = {"total": 3, "passed": 2, "failed": 0, "skipped": 1, "errors": [],
            "tests": [{"name": "NativeTestsPlugin.A", "outcome": "passed"},
                      {"name": "NativeTestsPlugin.B", "outcome": "passed"},
                      {"name": "NativeTestsPlugin.C", "outcome": "skipped"}]}
# What the job writes for OLD_REPORT and SMOKE_OK: the previous build's boot record on main.
OLD_RECORD = """\
Bindings for build <build>: all 114 resolved, 4 unverified
Engine Features for build <build>: all 72 available
  Gamedata: bundled gamedata.json

Failed native tests:
"""
SNAPSHOT = b'{ "Foo": { "offsets": { "linux": 1, "windows": 2 } } }\n'


def git(repo, *args):
    return subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True, text=True).stdout


def init_repo(path):
    path.mkdir(parents=True)
    git(path, "init", "-q", "-b", "main")
    git(path, "config", "user.name", "test")
    git(path, "config", "user.email", "test@example.com")
    git(path, "config", "commit.gpgsign", "false")
    return path


def commit_all(repo, message="test"):
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", message)


def executable(path, text):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)
    path.chmod(path.stat().st_mode | stat.S_IXUSR)


def steam_inf(server, rev):
    path = server / "game/csgo/steam.inf"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(f"PatchVersion=x\nSourceRevision={rev}\n")


class PerBuildTest(unittest.TestCase):
    def setUp(self):
        self.dir = pathlib.Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.dir)
        self.data = init_repo(self.dir / "data")
        self.add_build("100", "1.0.0", linux=SNAPSHOT, windows=SNAPSHOT)
        (self.data / "reports/100").mkdir(parents=True)
        (self.data / "reports/100/release.linux.txt").write_text(OLD_RECORD)
        commit_all(self.data)
        self.fork = init_repo(self.dir / "fork")
        self.canned = self.dir / "canned"
        self.canned.mkdir()
        executable(self.fork / "eng/e2e/run.sh", f"""#!/usr/bin/env bash
while [ $# -gt 0 ]; do case $1 in --gamedata) gd=$2; shift ;; --out) out=$2; shift ;; esac; shift; done
mkdir -p "$out" && cp -r {self.canned}/. "$out"/ && cp "$gd" "$out/gamedata.installed.json"
touch {self.dir}/booted
exit $(cat {self.canned}/rc)
""")
        commit_all(self.fork)
        git(self.fork, "tag", "v9.9.9")
        self.config = per_build.Config(home=self.dir / "ci", archive=self.dir / "archive", fork=self.fork,
                                       server=self.dir / "server", harness=self.dir / "no-harness",
                                       data_repo=self.data)
        steam_inf(self.config.server, "200")
        self.boot_result(HEALED_REPORT, SMOKE_OK)

    def add_build(self, rev, patch, **snapshots):
        build = self.data / "snapshots" / rev
        build.mkdir(parents=True)
        (build / "build.json").write_text(json.dumps({"patchVersion": patch}))
        for os_name, snapshot in snapshots.items():
            (build / f"{os_name}.json").write_bytes(snapshot)

    def boot_result(self, console, smoke, status="ok", rc=0):
        (self.canned / "server-console.log").write_text(console)
        (self.canned / "summary.txt").write_text(f"status: {status}\nexit: {rc}\n")
        (self.canned / "rc").write_text(str(rc))
        if smoke is None:
            (self.canned / "smoke-results.json").unlink(missing_ok=True)
        else:
            (self.canned / "smoke-results.json").write_text(json.dumps(smoke))

    def mark(self, build_id, rev, patch):
        build = self.config.archive / build_id
        (build / "linux").mkdir(parents=True)
        (build / "archived.json").write_text(json.dumps(
            {"build_id": build_id, "patch_version": patch, "source_revision": rev,
             "archived_at": "2026-11-27T10:00:00Z"}))
        return build

    def run_job(self, build_id="2.0.0", rev="200", patch="2.0.0"):
        build = self.config.archive / build_id
        if not build.exists():
            self.mark(build_id, rev, patch)
        out = per_build.process(build, self.config)
        self.payload = json.loads((out / "pr.json").read_text()) if out else None
        return out

    def on_branch(self, path, branch="ci/build-200"):
        return git(self.data, "show", f"{branch}:{path}")

    def test_proposes_the_previous_snapshot_carried_forward_with_the_boot_record_diff(self):
        out = self.run_job()
        self.assertEqual(self.on_branch("snapshots/200/linux.json").encode(), SNAPSHOT)
        self.assertEqual(self.on_branch("snapshots/200/windows.json").encode(), SNAPSHOT)
        self.assertEqual(json.loads(self.on_branch("snapshots/200/build.json")), {"patchVersion": "2.0.0"})
        self.assertEqual((out / "release/gamedata.installed.json").read_bytes(), SNAPSHOT)
        body = self.payload["body"]
        self.assertIn("-Bindings for build <build>: all 114 resolved, 4 unverified", body)
        self.assertIn("+Bindings for build <build>: all 114 resolved, 1 healed, 4 unverified", body)
        self.assertIn("+  Healed ISource2Server::GameFrame: CSource2Server (server) slot 19 -> 20", body)
        self.assertNotIn("-  Gamedata", body)
        self.assertIn("| release | `v9.9.9` | ok | 2 passed, 0 failed, 1 skipped of 3 |", body)
        self.assertEqual(self.payload["labels"], [])
        self.assertEqual(self.payload["title"], "Snapshot for 2.0.0 (SourceRevision 200)")
        self.assertIn("healed", self.on_branch("reports/200/release.linux.txt"))
        self.assertEqual(git(self.data, "log", "-1", "--format=%B", "ci/build-200").strip(),
                         f"{self.payload['title']}\n\n{body}".strip())
        self.assertFalse(git(self.data, "show", "main:snapshots").count("200"))
        self.assertEqual(len(git(self.data, "worktree", "list").splitlines()), 1)

    def test_a_build_whose_boot_record_equals_the_previous_builds_is_labelled_no_change(self):
        self.boot_result(OLD_REPORT.replace("1.0.0 (SourceRevision 100)", "2.0.0 (SourceRevision 200)"), SMOKE_OK)
        self.run_job()
        self.assertEqual(self.payload["labels"], ["no change"])
        self.assertIn("**No change**", self.payload["body"])
        self.assertIn("Identical to the previous build's.", self.payload["body"])

    def test_a_boot_failure_is_reported_in_the_body(self):
        self.boot_result("Loading gameinfo\nSegmentation fault (core dumped)\n", None,
                         status="boot failure: server exited with code 139 after 3s", rc=2)
        self.run_job()
        body = self.payload["body"]
        self.assertIn("| release | `v9.9.9` | boot failure: server exited with code 139 after 3s | no results |", body)
        self.assertIn("No Resolution Report", body)
        self.assertIn("Segmentation fault (core dumped)", body)
        self.assertEqual(self.payload["labels"], [])
        self.assertEqual(self.on_branch("snapshots/200/linux.json").encode(), SNAPSHOT)
        self.assertNotIn("reports/200", git(self.data, "ls-tree", "-r", "--name-only", "ci/build-200"))

    def test_failed_native_tests_are_listed_and_never_no_change(self):
        smoke = json.loads(json.dumps(SMOKE_OK))
        smoke.update(passed=1, failed=1)
        smoke["tests"][1]["outcome"] = "failed"
        self.boot_result(OLD_REPORT.replace("1.0.0 (SourceRevision 100)", "2.0.0 (SourceRevision 200)"), smoke)
        self.run_job()
        body = self.payload["body"]
        self.assertIn("1 passed, 1 failed, 1 skipped of 3", body)
        self.assertIn("- `NativeTestsPlugin.B`", body)
        self.assertIn("+  NativeTestsPlugin.B", body)
        self.assertEqual(self.payload["labels"], [])

    def test_a_server_on_another_build_is_a_boot_failure_and_nothing_boots(self):
        steam_inf(self.config.server, "100")
        self.run_job()
        self.assertIn(f"boot failure: server install {self.config.server} is on SourceRevision 100, not 200",
                      self.payload["body"])
        self.assertFalse((self.dir / "booted").exists())
        self.assertEqual(self.payload["labels"], [])

    def test_the_server_is_updated_with_the_harness_when_it_is_on_another_build(self):
        steam_inf(self.config.server, "100")
        self.config.harness = self.dir / "cs2-harness"
        executable(self.config.harness, f"""#!/usr/bin/env bash
[ "$1 $2 $3" = "install --install-dir {self.config.server}" ] && printf 'SourceRevision=200\\n' >"$3/game/csgo/steam.inf"
""")
        self.run_job()
        self.assertTrue((self.dir / "booted").exists())
        self.assertIn("| release | `v9.9.9` | ok |", self.payload["body"])

    def test_a_proposed_or_published_build_is_skipped(self):
        self.assertIsNotNone(self.run_job())
        self.assertIsNone(self.run_job())
        self.mark("1.0.0", "100", "1.0.0")
        self.assertIsNone(per_build.process(self.config.archive / "1.0.0", self.config))

    def test_a_build_without_an_older_snapshot_is_a_job_error(self):
        self.mark("0.9", "50", "0.9")
        with self.assertRaisesRegex(per_build.JobError, "no snapshot older than SourceRevision 50"):
            per_build.process(self.config.archive / "0.9", self.config)
        self.assertEqual(git(self.data, "branch", "--format=%(refname:short)").split(), ["main"])

    def test_scan_proposes_every_marked_build_and_ignores_unmarked_ones(self):
        self.mark("2.0.0", "200", "2.0.0")
        self.mark("3.0.0", "300", "3.0.0")
        (self.config.archive / "1.41.9.6/linux").mkdir(parents=True)
        steam_inf(self.config.server, "300")
        self.config.harness = self.dir / "cs2-harness"
        executable(self.config.harness, "#!/usr/bin/env bash\nexit 1\n")
        self.assertEqual(per_build.scan(self.config), 0)
        branches = git(self.data, "branch", "--format=%(refname:short)").split()
        self.assertEqual(sorted(branches), ["ci/build-200", "ci/build-300", "main"])

    def test_with_a_git_remote_the_branch_is_pushed_and_gh_opens_the_labelled_pr(self):
        remote = self.dir / "remote.git"
        subprocess.run(["git", "init", "-q", "--bare", str(remote)], check=True)
        git(self.data, "remote", "add", "origin", str(remote))
        gh_log = self.dir / "gh.log"
        executable(self.dir / "bin/gh", f'#!/usr/bin/env bash\nprintf "%s\\n" "$@" >{gh_log}\n')
        self.boot_result(OLD_REPORT.replace("1.0.0 (SourceRevision 100)", "2.0.0 (SourceRevision 200)"), SMOKE_OK)
        path = os.environ["PATH"]
        os.environ["PATH"] = f"{self.dir / 'bin'}:{path}"
        self.addCleanup(os.environ.__setitem__, "PATH", path)
        self.run_job()
        self.assertIn("ci/build-200", git(remote, "branch", "--format=%(refname:short)"))
        args = gh_log.read_text().splitlines()
        self.assertEqual(args[:4], ["pr", "create", "--head", "ci/build-200"])
        self.assertEqual(args[-2:], ["--label", "no change"])


ARCHIVE = pathlib.Path.home() / "dev/cs2-builds"
DRY_RUN_FORK = os.environ.get("CSS_CI_DRY_RUN_FORK")
DRY_RUN_SERVER = pathlib.Path(os.environ.get("CSS_E2E_SERVER_SRC", pathlib.Path.home() / ".cache/cs2-14201"))
# 1.41.9.7's Gamedata: the generator's carry-forward of the 1.42.0.1 seed back to 1.41.9.7 (every ISource2Server
# Slot Binding one slot lower, CSource2Server 104 slots), as the data repo would have held it before 1.42.0.1.
GAMEDATA_1_41_9_7 = HERE / "fixtures/11228971.linux.json"
ISOURCE2SERVER_HEALS = ["PreWorldUpdate", "GameFrame", "ServerHibernationUpdate", "IsPaused",
                        "GameServerSteamAPIActivated", "GameServerSteamAPIDeactivated", "OnHostNameChanged",
                        "PreFatalShutdown", "UpdateWhenNotInGame", "GetEconItemSystem"]


@unittest.skipUnless(DRY_RUN_FORK and (ARCHIVE / "1.42.0.1/linux/steam.inf").is_file() and
                     (ARCHIVE / "1.41.9.7/linux/libserver.so").is_file() and (DRY_RUN_SERVER / "game").is_dir(),
                     "laptop only: needs CSS_CI_DRY_RUN_FORK, the build archive and a 1.42.0.1 server")
class DryRunTest(unittest.TestCase):
    def test_1_41_9_7_to_1_42_0_1_proposes_the_snapshot_with_the_isource2server_heals(self):
        work = pathlib.Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, work)
        data = init_repo(work / "data")
        build = data / "snapshots/11228971"
        build.mkdir(parents=True)
        (build / "build.json").write_text('{"patchVersion": "1.41.9.7"}\n')
        shutil.copy(GAMEDATA_1_41_9_7, build / "linux.json")
        commit_all(data)
        # The archiver's event for 1.42.0.1, next to the archived build's files.
        marked = work / "archive/1.42.0.1"
        marked.mkdir(parents=True)
        (marked / "linux").symlink_to(ARCHIVE / "1.42.0.1/linux")
        (marked / "archived.json").write_text(json.dumps(
            {"build_id": "1.42.0.1", "patch_version": "1.42.0.1", "source_revision": "11268945",
             "server_version": "2000950", "archived_at": "2026-11-23T15:00:00Z"}))
        os.environ.setdefault("CSS_E2E_HOME", str(pathlib.Path.home() / ".cache/cssharp-e2e"))
        config = per_build.Config(home=work / "ci", archive=work / "archive", fork=pathlib.Path(DRY_RUN_FORK),
                                  server=DRY_RUN_SERVER, harness=work / "no-harness", data_repo=data)
        out = per_build.process(marked, config)
        payload = json.loads((out / "pr.json").read_text())
        body = payload["body"]
        print(f"\n{payload['title']} {payload['labels']}\n\n{body}")
        self.assertEqual(git(data, "show", "ci/build-11268945:snapshots/11268945/linux.json").encode(),
                         GAMEDATA_1_41_9_7.read_bytes())
        self.assertIn("| ok |", body)
        self.assertRegex(body, r"\+Bindings for build <build>: all \d+ resolved, 10 healed")
        for method in ISOURCE2SERVER_HEALS:
            self.assertRegex(body, rf"\n\+  Healed ISource2Server::{method}: CSource2Server \(server\) slot \d+ -> ")
        self.assertEqual(payload["labels"], [])


if __name__ == "__main__":
    unittest.main()
