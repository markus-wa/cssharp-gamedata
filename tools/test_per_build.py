#!/usr/bin/env python3
"""Tests for per_build.py: python3 -m unittest discover -s tools

The boots are faked by two fork checkouts (release, main) whose eng/e2e/run.sh writes a canned e2e output dir (main's
also eng/e2e/cases/coexistence.sh and fetch-mm-addons.sh, printing canned results), and the generator by a script
printing canned output, so every case runs the job as the timer does, through its real data repo,
archive marker and pull request step. The dry runs (the archived pair 1.41.9.7 -> 1.42.0.1, and 1.42.0.1 run twice
for "no change") boot a real server and run the real generator: laptop only, opt in with
CSS_CI_DRY_RUN_FORK=<fork checkout, build-tests/ built>.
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
UNCHANGED_REPORT = OLD_REPORT.replace("1.0.0 (SourceRevision 100)", "2.0.0 (SourceRevision 200)")
DISABLED_REPORT = """\
[14:26:19.511] CSSharp: Bindings for build 2.0.0 (SourceRevision 200): 1 of 114 failed: Host_Say (not found)
14:26:19 [INFO] (cssharp:Core) Engine Features for build 2.0.0 (SourceRevision 200): 71 of 72 available, 1 disabled:
  Chat: Host_Say (not found)
  Gamedata: bundled gamedata.json
"""
FIRST_PARTY_ROWS = ["plugin", "proxy", "proxy unload", "proxy late"]
THIRD_PARTY_ROWS = ["third-party plugin", "third-party proxy"]
SNAPSHOT = b'{ "Foo": { "offsets": { "linux": 1, "windows": 2 } } }\n'
GENERATED = b'{ "Foo": { "offsets": { "linux": 2, "windows": 2 } } }\n'
UNMOVED = "carried 1 Slot Binding(s) from 1.0.0 to 2.0.0 (1 unmoved), held 0\n"
MOVED_AND_HELD = """\
moved Foo: 1 -> 2
warning: Foo: uniqueNearby shrank to 3
held Bar: ambiguous: window matches 2 times in CSource2Server
held Baz: no fingerprint window for linux
carried 1 Slot Binding(s) from 1.0.0 to 2.0.0 (0 unmoved), held 2
"""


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
        (self.data / "reports/100/main.linux.txt").write_text(OLD_RECORD)
        (self.data / "reports/100/proxy.linux.txt").write_text(OLD_RECORD)
        commit_all(self.data)
        self.fork = self.fake_fork("release")
        self.main = self.fake_fork("main", commits_after_tag=1, proxy_mode=True)
        self.generator = self.dir / "gamedata-generator"
        executable(self.generator, f"""#!/usr/bin/env bash
printf '%s\\n' "$@" >{self.dir}/generator.args
while [ $# -gt 0 ]; do case $1 in --out) out=$2; shift ;; esac; shift; done
cp {self.dir}/generator.json "$out" && cat {self.dir}/generator.stderr >&2
exit $(cat {self.dir}/generator.rc)
""")
        self.generator_result(SNAPSHOT, UNMOVED)
        self.config = per_build.Config(home=self.dir / "ci", archive=self.dir / "archive", fork=self.fork,
                                       main=self.main, generator=self.generator, server=self.dir / "server",
                                       harness=self.dir / "no-harness", data_repo=self.data)
        steam_inf(self.config.server, "200")
        self.boot_result(HEALED_REPORT, SMOKE_OK)
        self.coexistence_result("first", {row: "PASS" for row in FIRST_PARTY_ROWS})
        self.coexistence_result("third", {row: "PASS" for row in THIRD_PARTY_ROWS})
        self.fetch_result("/fetched/cs2fixes /fetched/multiaddonmanager")

    def fake_fork(self, name, commits_after_tag=0, proxy_mode=False):
        """A fork checkout at tag v9.9.9 (+ commits) whose run.sh copies canned/NAME (canned/GAMEINFO for --gameinfo)
        into its --out dir. With PROXY_MODE, coexistence.sh prints canned/coexistence-{first,third} (third: with
        CSS_E2E_MM_ADDONS set) as its results dir and fetch-mm-addons.sh prints canned/fetch.out."""
        fork = init_repo(self.dir / name)
        (self.dir / "canned" / name).mkdir(parents=True)
        executable(fork / "eng/e2e/run.sh", f"""#!/usr/bin/env bash
canned={self.dir}/canned/{name}
while [ $# -gt 0 ]; do case $1 in --gamedata) gd=$2; shift ;; --out) out=$2; shift ;;
    --gameinfo) canned={self.dir}/canned/$2; shift ;; esac; shift; done
mkdir -p "$out" && cp -r "$canned"/. "$out"/ && cp "$gd" "$out/gamedata.installed.json"
touch {self.dir}/booted
exit $(cat "$canned"/rc)
""")
        if proxy_mode:
            executable(fork / "eng/e2e/cases/coexistence.sh", f"""#!/usr/bin/env bash
printf '%s\\n' "$@" >{self.dir}/coexistence.args
kind=first
[ -n "${{CSS_E2E_MM_ADDONS:-}}" ] && kind=third && echo "$CSS_E2E_MM_ADDONS" >{self.dir}/mm_addons
echo "coexistence results ({self.dir}/canned/coexistence-$kind)"
cat {self.dir}/canned/coexistence-$kind/results.txt
""")
            executable(fork / "eng/e2e/fetch-mm-addons.sh", f"""#!/usr/bin/env bash
cat {self.dir}/canned/fetch.out; cat {self.dir}/canned/fetch.err >&2; exit $(cat {self.dir}/canned/fetch.rc)
""")
        commit_all(fork)
        git(fork, "tag", "v9.9.9")
        for i in range(commits_after_tag):
            (fork / "change").write_text(str(i))
            commit_all(fork)
        return fork

    def generator_result(self, snapshot, stderr, rc=0):
        (self.dir / "generator.json").write_bytes(snapshot)
        (self.dir / "generator.stderr").write_text(stderr)
        (self.dir / "generator.rc").write_text(str(rc))

    def add_build(self, rev, patch, **snapshots):
        build = self.data / "snapshots" / rev
        build.mkdir(parents=True)
        (build / "build.json").write_text(json.dumps({"patchVersion": patch}))
        for os_name, snapshot in snapshots.items():
            (build / f"{os_name}.json").write_bytes(snapshot)

    def coexistence_result(self, kind, rows, failures=""):
        """coexistence.sh's results.txt (row, PASS or FAIL, output dir) and failures.txt for KIND, first or third."""
        results = self.dir / "canned" / f"coexistence-{kind}"
        results.mkdir(parents=True, exist_ok=True)
        (results / "results.txt").write_text(f"coexistence results ({results})\nrow                    result output\n" +
                                             "".join(f"{row:<22} {result:<6} /runs/{row}\n" for row, result in rows.items()) +
                                             "build: abc\n")
        (results / "failures.txt").write_text(failures)

    def fetch_result(self, out, rc=0, err=""):
        for name, text in (("fetch.out", out), ("fetch.rc", str(rc)), ("fetch.err", err)):
            (self.dir / "canned" / name).write_text(text)

    def job(self, name):
        rows = [line for line in self.payload["body"].splitlines() if line.startswith(f"| {name} | ")]
        self.assertEqual(len(rows), 1, self.payload["body"])
        return rows[0]

    def boot_result(self, console, smoke, status="ok", rc=0, boots=("release", "main", "proxy")):
        for name in boots:
            canned = self.dir / "canned" / name
            canned.mkdir(parents=True, exist_ok=True)
            (canned / "server-console.log").write_text(console)
            (canned / "summary.txt").write_text(f"status: {status}\nexit: {rc}\n")
            (canned / "rc").write_text(str(rc))
            if smoke is None:
                (canned / "smoke-results.json").unlink(missing_ok=True)
            else:
                (canned / "smoke-results.json").write_text(json.dumps(smoke))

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
        self.assertRegex(body, r"\| main \| `v9\.9\.9-1-g[0-9a-f]+` \| ok \| 2 passed, 0 failed, 1 skipped of 3 \|")
        self.assertIn("healed", self.on_branch("reports/200/main.linux.txt"))
        self.assertEqual(self.payload["labels"], [])
        self.assertEqual(self.payload["title"], "Snapshot for 2.0.0 (SourceRevision 200)")
        self.assertIn("healed", self.on_branch("reports/200/release.linux.txt"))
        self.assertEqual(git(self.data, "log", "-1", "--format=%B", "ci/build-200").strip(),
                         f"{self.payload['title']}\n\n{body}".strip())
        self.assertFalse(git(self.data, "show", "main:snapshots").count("200"))
        self.assertEqual(len(git(self.data, "worktree", "list").splitlines()), 1)

    def test_a_build_whose_boot_record_equals_the_previous_builds_is_labelled_no_change(self):
        self.boot_result(UNCHANGED_REPORT, SMOKE_OK)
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
        self.assertEqual(self.payload["labels"], ["gamedata"])
        self.assertEqual(self.on_branch("snapshots/200/linux.json").encode(), SNAPSHOT)
        self.assertNotIn("reports/200", git(self.data, "ls-tree", "-r", "--name-only", "ci/build-200"))

    def test_failed_native_tests_are_listed_and_fail_the_boot(self):
        smoke = json.loads(json.dumps(SMOKE_OK))
        smoke.update(passed=1, failed=1)
        smoke["tests"][1]["outcome"] = "failed"
        self.boot_result(UNCHANGED_REPORT, smoke)
        self.run_job()
        body = self.payload["body"]
        self.assertIn("1 passed, 1 failed, 1 skipped of 3", body)
        self.assertIn("- `NativeTestsPlugin.B`", body)
        self.assertIn("+  NativeTestsPlugin.B", body)
        self.assertEqual(self.payload["labels"], ["gamedata"])

    def test_the_generators_snapshot_is_proposed_while_both_forks_boot_on_the_feeds_current_one(self):
        self.generator_result(GENERATED, MOVED_AND_HELD, rc=4)
        self.boot_result(UNCHANGED_REPORT, SMOKE_OK)
        out = self.run_job()
        self.assertEqual(self.on_branch("snapshots/200/linux.json").encode(), GENERATED)
        self.assertEqual(self.on_branch("snapshots/200/windows.json").encode(), SNAPSHOT)
        self.assertEqual((out / "release/gamedata.installed.json").read_bytes(), SNAPSHOT)
        self.assertEqual((out / "main/gamedata.installed.json").read_bytes(), SNAPSHOT)
        args = (self.dir / "generator.args").read_text().splitlines()
        self.assertEqual(args[0], "carry-forward")
        options = dict(zip(args[1::2], args[2::2]))
        self.assertEqual((options["--from"], options["--to"], options["--archive"]),
                         ("1.0.0", "2.0.0", str(self.config.archive)))
        self.assertTrue(options["--gamedata"].endswith("/snapshots/100/linux.json"), options["--gamedata"])
        body = self.payload["body"]
        self.assertIn("- `Foo`: slot 1 -> 2", body)
        self.assertIn("- `Bar`: ambiguous: window matches 2 times in CSource2Server", body)
        self.assertIn("- `Baz`: no fingerprint window for linux", body)
        self.assertIn("- Foo: uniqueNearby shrank to 3", body)
        self.assertEqual(self.payload["labels"], [])  # a moved slot is a change even when both boots are unchanged

    def test_a_generator_failure_keeps_the_carried_forward_snapshot_and_is_never_no_change(self):
        self.generator_result(b"", "gamedata-generator: build 1.0.0 is not in the archive\n", rc=2)
        self.boot_result(UNCHANGED_REPORT, SMOKE_OK)
        self.run_job()
        self.assertEqual(self.on_branch("snapshots/200/linux.json").encode(), SNAPSHOT)
        self.assertIn("Generator failed: exit 2", self.payload["body"])
        self.assertIn("gamedata-generator: build 1.0.0 is not in the archive", self.payload["body"])
        self.assertEqual(self.payload["labels"], [])

    def test_a_missing_generator_is_a_generator_failure(self):
        self.config.generator = self.dir / "missing-generator"
        self.run_job()
        self.assertEqual(self.on_branch("snapshots/200/linux.json").encode(), SNAPSHOT)
        self.assertIn(f"Generator failed: {self.dir / 'missing-generator'} not found", self.payload["body"])

    def test_main_changed_while_release_is_unchanged_is_not_no_change(self):
        self.boot_result(UNCHANGED_REPORT, SMOKE_OK, boots=["release"])
        self.run_job()
        self.assertEqual(self.payload["labels"], [])

    def test_a_failure_on_main_only_is_a_code_regression_and_a_failure_on_release_is_gamedata(self):
        # A failure is a boot that did not get through, one with an Engine Feature disabled, or a failed native test.
        failed_test = dict(SMOKE_OK, passed=1, failed=1,
                           tests=[dict(SMOKE_OK["tests"][0], outcome="failed")] + SMOKE_OK["tests"][1:])
        results = {
            "ok": dict(console=UNCHANGED_REPORT, smoke=SMOKE_OK),
            "failed test": dict(console=UNCHANGED_REPORT, smoke=failed_test),
            "disabled": dict(console=DISABLED_REPORT, smoke=SMOKE_OK),
            "crash": dict(console="Segmentation fault\n", smoke=None,
                          status="boot failure: server exited with code 139", rc=2),
        }
        cases = {("ok", "disabled"): ["code regression"], ("ok", "crash"): ["code regression"],
                 ("crash", "crash"): ["gamedata"], ("disabled", "disabled"): ["gamedata"],
                 ("disabled", "ok"): ["gamedata"], ("ok", "failed test"): ["code regression"], ("failed test", "failed test"): ["gamedata"]}
        for (release, main), labels in cases.items():
            with self.subTest(release=release, main=main):
                subprocess.run(["git", "-C", str(self.data), "branch", "-D", "ci/build-200"], capture_output=True)
                shutil.rmtree(self.config.home / "runs", ignore_errors=True)  # run dirs are named to the second
                for name, result in (("release", release), ("main", main)):
                    self.boot_result(**results[result], boots=[name])
                self.run_job()
                self.assertEqual(self.payload["labels"], labels)

    def test_main_boots_in_proxy_mode_too_with_its_own_boot_record(self):
        out = self.run_job()
        self.assertRegex(self.payload["body"], r"\| proxy \| `v9\.9\.9-1-g[0-9a-f]+` \| ok \| 2 passed, 0 failed, 1 skipped of 3 \|")
        self.assertEqual((out / "proxy/gamedata.installed.json").read_bytes(), SNAPSHOT)
        self.assertIn("healed", self.on_branch("reports/200/proxy.linux.txt"))
        self.assertIn("### Boot record diff (proxy)", self.payload["body"])

    def test_a_failure_in_proxy_mode_only_is_a_code_regression(self):
        self.boot_result(UNCHANGED_REPORT, SMOKE_OK, boots=["release", "main"])
        self.boot_result(DISABLED_REPORT, SMOKE_OK, boots=["proxy"])
        self.run_job()
        self.assertEqual(self.payload["labels"], ["code regression"])

    def test_proxy_mode_under_metamod_runs_the_first_party_coexistence_rows_on_the_feeds_gamedata(self):
        self.run_job()
        self.assertIn("| proxy-metamod | Plugin Mode and Proxy Mode under Metamod, with the fixture Metamod plugin | "
                      "**pass** | rows plugin, proxy, proxy unload, proxy late |", self.payload["body"])
        args = (self.dir / "coexistence.args").read_text().splitlines()
        self.assertEqual(args[0], "--gamedata")
        self.assertTrue(args[1].endswith("/snapshots/100/linux.json"), args)

    def test_a_failed_coexistence_row_fails_its_job_and_is_a_code_regression(self):
        self.boot_result(UNCHANGED_REPORT, SMOKE_OK)
        self.coexistence_result("first", dict({row: "PASS" for row in FIRST_PARTY_ROWS}, proxy="FAIL"),
                                "coexistence: proxy: server exit code 139 at quit\n")
        self.run_job()
        self.assertIn("| proxy-metamod |", self.job("proxy-metamod"))
        self.assertIn("| **fail** | failed rows: proxy |", self.job("proxy-metamod"))
        self.assertIn("coexistence: proxy: server exit code 139 at quit", self.payload["body"])
        self.assertEqual(self.payload["labels"], ["code regression"])

    def test_coexistence_without_results_fails_its_job(self):
        executable(self.main / "eng/e2e/cases/coexistence.sh", "#!/usr/bin/env bash\necho e2e: missing tool: jq >&2; exit 1\n")
        self.run_job()
        self.assertRegex(self.job("proxy-metamod"), r"\*\*fail\*\* \| eng/e2e/cases/coexistence.sh reported no rows")

    def test_third_party_runs_only_when_opted_in(self):
        self.boot_result(UNCHANGED_REPORT, SMOKE_OK)
        self.run_job()
        self.assertIn("| **not run** | CSS_CI_THIRD_PARTY is not 1", self.job("third-party"))
        self.assertFalse((self.dir / "mm_addons").exists())
        self.assertEqual(self.payload["labels"], ["no change"])

    def test_third_party_plugins_from_the_callers_environment_are_never_loaded_unless_opted_in(self):
        os.environ["CSS_E2E_MM_ADDONS"] = "/elsewhere/cs2fixes"
        self.addCleanup(os.environ.pop, "CSS_E2E_MM_ADDONS")
        self.boot_result(UNCHANGED_REPORT, SMOKE_OK)
        self.run_job()
        self.assertFalse((self.dir / "mm_addons").exists())
        self.assertIn("| **pass** | rows plugin, proxy, proxy unload, proxy late |", self.job("proxy-metamod"))
        self.assertIn("| **not run** |", self.job("third-party"))

    def test_third_party_loads_the_fetched_releases_and_passes_when_both_rows_pass(self):
        self.config.third_party = True
        self.run_job()
        self.assertEqual((self.dir / "mm_addons").read_text().strip(), "/fetched/cs2fixes /fetched/multiaddonmanager")
        self.assertIn("| **pass** | rows third-party plugin, third-party proxy |", self.job("third-party"))

    def test_a_third_party_plugin_failing_in_plugin_mode_too_is_inconclusive_not_a_failure(self):
        self.config.third_party = True
        self.boot_result(UNCHANGED_REPORT, SMOKE_OK)
        self.coexistence_result("third", {row: "FAIL" for row in THIRD_PARTY_ROWS},
                                "coexistence: third-party plugin: meta list does not show CS2Fixes running\n")
        self.run_job()
        self.assertIn("| **inconclusive** | they fail in Plugin Mode too", self.job("third-party"))
        self.assertIn("meta list does not show CS2Fixes running", self.payload["body"])
        self.assertEqual(self.payload["labels"], ["no change"])

    def test_third_party_releases_that_cannot_be_fetched_are_inconclusive(self):
        self.config.third_party = True
        self.fetch_result("", rc=1, err="fetch-mm-addons: https://x/CS2Fixes.tar.gz does not match its pinned sha256\n")
        self.run_job()
        self.assertIn("| **inconclusive** | could not fetch the pinned releases: fetch-mm-addons: https://x/CS2Fixes.tar.gz "
                      "does not match its pinned sha256 |", self.job("third-party"))
        self.assertFalse((self.dir / "mm_addons").exists())

    def test_third_party_failing_in_proxy_mode_only_is_a_code_regression(self):
        self.config.third_party = True
        self.boot_result(UNCHANGED_REPORT, SMOKE_OK)
        self.coexistence_result("third", {"third-party plugin": "PASS", "third-party proxy": "FAIL"})
        self.run_job()
        self.assertIn("| **fail** | row third-party proxy fails where Plugin Mode passes", self.job("third-party"))
        self.assertEqual(self.payload["labels"], ["code regression"])

    def test_a_main_without_proxy_mode_boots_in_plugin_mode_only(self):
        git(self.main, "rm", "-q", "-r", "eng/e2e/cases", "eng/e2e/fetch-mm-addons.sh")
        commit_all(self.main)
        self.boot_result(UNCHANGED_REPORT, SMOKE_OK)
        self.run_job()
        self.assertNotIn("| proxy |", self.payload["body"])
        self.assertIn("| **not run** | `main` has no Proxy Mode", self.job("proxy-metamod"))
        self.assertEqual(self.payload["labels"], ["no change"])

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

    def test_steam_refusing_the_update_is_steam_auth_denied_not_a_boot_failure(self):
        steam_inf(self.config.server, "100")
        self.config.harness = self.dir / "cs2-harness"
        executable(self.config.harness, """#!/usr/bin/env bash
echo "[cs2-harness] content_log.txt (this run, last 20 lines):" >&2
echo "[12:59] Depot: 2347770 ... Failed to get manifest request code, 'Access Denied'" >&2
echo "[cs2-harness] error: steam auth denied: [12:59] Depot: 2347770 ... 'Access Denied'" >&2
exit 1
""")
        out = self.run_job()
        self.assertIn(f"| release | `v9.9.9` | steam auth denied: server install {self.config.server} is on "
                      f"SourceRevision 100, not 200 ([12:59] Depot: 2347770 ... 'Access Denied'; steamcmd's "
                      f"content_log tail in {out / 'server-install.log'}) | not run |", self.payload["body"])
        self.assertNotIn("boot failure", self.payload["body"])
        self.assertIn("Failed to get manifest request code", (out / "server-install.log").read_text())
        self.assertFalse((self.dir / "booted").exists())
        self.assertEqual(self.payload["labels"], [])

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

    def test_the_proposal_is_committed_unsigned_even_when_git_config_asks_to_sign(self):
        git(self.data, "config", "commit.gpgsign", "true")
        git(self.data, "config", "gpg.program", "false")  # any signing attempt fails the commit
        self.mark("2.0.0", "200", "2.0.0")
        self.assertEqual(per_build.scan(self.config), 0)
        self.assertIn("ci/build-200", git(self.data, "branch", "--format=%(refname:short)").split())

    def test_with_a_git_remote_the_branch_is_pushed_and_gh_opens_the_labelled_pr(self):
        remote = self.dir / "remote.git"
        subprocess.run(["git", "init", "-q", "--bare", str(remote)], check=True)
        git(self.data, "remote", "add", "origin", str(remote))
        gh_log = self.dir / "gh.log"
        executable(self.dir / "bin/gh", f'#!/usr/bin/env bash\nprintf "%s\\n" "$@" >{gh_log}\n')
        self.boot_result(UNCHANGED_REPORT, SMOKE_OK)
        path = os.environ["PATH"]
        os.environ["PATH"] = f"{self.dir / 'bin'}:{path}"
        self.addCleanup(os.environ.__setitem__, "PATH", path)
        self.run_job()
        self.assertIn("ci/build-200", git(remote, "branch", "--format=%(refname:short)"))
        args = gh_log.read_text().splitlines()
        self.assertEqual(args[:4], ["pr", "create", "--head", "ci/build-200"])
        self.assertEqual(args[-2:], ["--label", "no change"])


ARCHIVE = pathlib.Path.home() / "dev/cs2-builds"
DRY_RUN_FORK = pathlib.Path(os.environ.get("CSS_CI_DRY_RUN_FORK", "/nonexistent"))
DRY_RUN_GENERATOR = DRY_RUN_FORK / "build-tests/gamedata-generator"
DRY_RUN_SERVER = pathlib.Path(os.environ.get("CSS_E2E_SERVER_SRC", pathlib.Path.home() / ".cache/cs2-14201"))
# 1.41.9.7's Gamedata: the generator's carry-forward of the 1.42.0.1 seed back to 1.41.9.7 (every ISource2Server
# Slot Binding one slot lower, CSource2Server 104 slots), as the data repo would have held it before 1.42.0.1.
GAMEDATA_1_41_9_7 = HERE / "fixtures/11228971.linux.json"
# 1.42.0.1's Gamedata as maintained by hand: the seed, the fork's bundled gamedata.json.
GAMEDATA_1_42_0_1 = HERE.parent / "snapshots/11268945/linux.json"
ISOURCE2SERVER_HEALS = ["PreWorldUpdate", "GameFrame", "ServerHibernationUpdate", "IsPaused",
                        "GameServerSteamAPIActivated", "GameServerSteamAPIDeactivated", "OnHostNameChanged",
                        "PreFatalShutdown", "UpdateWhenNotInGame", "GetEconItemSystem"]
BOOTS = ("release", "main", "proxy") if per_build.proxy_mode(DRY_RUN_FORK) else ("release", "main")
WINDOWLESS = ["INetworkMessages::FindNetworkMessagePartial", "INetworkMessages::FindNetworkMessageById",
              "CSchemaSystem::GlobalTypeScope", "CSchemaSystem::FindTypeScopeForModule"]


@unittest.skipUnless(DRY_RUN_GENERATOR.is_file() and (ARCHIVE / "1.42.0.1/linux/steam.inf").is_file() and
                     (ARCHIVE / "1.41.9.7/linux/libserver.so").is_file() and (DRY_RUN_SERVER / "game").is_dir(),
                     "laptop only: needs CSS_CI_DRY_RUN_FORK with build-tests/gamedata-generator built, the build "
                     "archive and a 1.42.0.1 server")
class DryRunTest(unittest.TestCase):
    def process_1_42_0_1(self, previous_rev, previous_patch, gamedata, records=None):
        """Runs the job for 1.42.0.1 on a new data repo whose only snapshot is GAMEDATA as build PREVIOUS_PATCH at
        PREVIOUS_REV, with RECORDS ({boot name: record}) as its boot records; returns (data repo, pr.json payload)."""
        work = pathlib.Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, work)
        data = init_repo(work / "data")
        build = data / "snapshots" / previous_rev
        build.mkdir(parents=True)
        (build / "build.json").write_text(json.dumps({"patchVersion": previous_patch}) + "\n")
        shutil.copy(gamedata, build / "linux.json")
        for name, record in (records or {}).items():
            (data / "reports" / previous_rev).mkdir(parents=True, exist_ok=True)
            (data / "reports" / previous_rev / f"{name}.linux.txt").write_text(record)
        commit_all(data)
        # Both archived builds (the generator reads them); the archiver's event only for 1.42.0.1.
        for build_id in ("1.41.9.7", "1.42.0.1"):
            (work / "archive" / build_id).mkdir(parents=True)
            (work / "archive" / build_id / "linux").symlink_to(ARCHIVE / build_id / "linux")
        marked = work / "archive/1.42.0.1"
        (marked / "archived.json").write_text(json.dumps(
            {"build_id": "1.42.0.1", "patch_version": "1.42.0.1", "source_revision": "11268945",
             "server_version": "2000950", "archived_at": "2026-11-23T15:00:00Z"}))
        os.environ.setdefault("CSS_E2E_HOME", str(pathlib.Path.home() / ".cache/cssharp-e2e"))
        config = per_build.Config(home=work / "ci", archive=work / "archive", fork=DRY_RUN_FORK, main=DRY_RUN_FORK,
                                  generator=DRY_RUN_GENERATOR, server=DRY_RUN_SERVER, harness=work / "no-harness",
                                  data_repo=data)
        out = per_build.process(marked, config)
        payload = json.loads((out / "pr.json").read_text())
        print(f"\n{payload['title']} {payload['labels']}\n\n{payload['body']}")
        return data, payload

    def test_1_42_0_1_booted_twice_is_no_change(self):
        # The same build, Gamedata and code booted twice (the seed as an older build of the same PatchVersion, so the
        # generator moves nothing): the second boot records equal the first's. Needs a stable native suite.
        data, first = self.process_1_42_0_1("11268944", "1.42.0.1", GAMEDATA_1_42_0_1)
        records = {name: git(data, "show", f"ci/build-11268945:reports/11268945/{name}.linux.txt")
                   for name in BOOTS}
        self.assertEqual(first["labels"], [])  # no boot records to compare with yet
        _, second = self.process_1_42_0_1("11268944", "1.42.0.1", GAMEDATA_1_42_0_1, records)
        self.assertEqual(second["labels"], ["no change"])

    def test_1_41_9_7_to_1_42_0_1_proposes_the_regenerated_snapshot_and_boots_release_and_main(self):
        data, payload = self.process_1_42_0_1("11228971", "1.41.9.7", GAMEDATA_1_41_9_7)
        body = payload["body"]
        proposed = git(data, "show", "ci/build-11268945:snapshots/11268945/linux.json")
        before, after = json.loads(GAMEDATA_1_41_9_7.read_text()), json.loads(proposed)
        for method in ISOURCE2SERVER_HEALS:
            key = f"ISource2Server::{method}"
            self.assertEqual(after[key]["offsets"]["linux"], before[key]["offsets"]["linux"] + 1, key)
            self.assertIn(f"- `{key}`: slot {before[key]['offsets']['linux']} -> {after[key]['offsets']['linux']}",
                          body)
        for key in WINDOWLESS:  # flagged: listed for a human, left as they were
            self.assertEqual(after[key], before[key], key)
            self.assertIn(f"- `{key}`: no fingerprint window for linux", body)
        self.assertEqual(proposed.encode(), GAMEDATA_1_42_0_1.read_bytes())  # nothing else differs from the seed
        for name in BOOTS:
            self.assertRegex(body, rf"\| {name} \| `[^`]+` \| ok \| \d+ passed, ")
        if per_build.proxy_mode(DRY_RUN_FORK):
            self.assertRegex(body, r"\| proxy-metamod \| [^|]+ \| \*\*pass\*\* \|")
        self.assertRegex(body, r"\+Bindings for build <build>: all \d+ resolved, 10 healed")
        for method in ISOURCE2SERVER_HEALS:
            self.assertRegex(body, rf"\n\+  Healed ISource2Server::{method}: CSource2Server \(server\) slot \d+ -> ")
        self.assertEqual(payload["labels"], [])


if __name__ == "__main__":
    unittest.main()
