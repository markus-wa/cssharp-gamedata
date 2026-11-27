#!/usr/bin/env python3
"""CI per build: proposes a snapshot for every new CS2 build the archiver marks, with a boot record as evidence.

  per_build.py scan            every marked build in the archive that has no snapshot or proposal yet (the timer)
  per_build.py run BUILD_DIR   one marked build, e.g. ~/dev/cs2-builds/1.42.0.1

A build is marked by the archiver's new-build event, `<archive>/<build-id>/archived.json` (README, New-build event).
Per build the job runs STEPS on a temporary worktree of ROOT's `main` (ROOT = this repo, or CSS_CI_DATA_REPO):

  carry_forward  snapshots/<SourceRevision>/ = the newest older snapshot, unchanged (what the feed serves this build)
  generate       its linux.json = spec B's generator carrying the older one's Slot Bindings forward to this build
                 (flagged entries stay as they were and are listed in the body)
  ensure_server  the CI server install is on the build (updates it with the PoC harness when it is not)
  boot_release   boots it headless with the fork release on the older snapshot (eng/e2e/run.sh: Resolution Report +
                 native xUnit suite) and writes the boot record reports/<SourceRevision>/release.linux.txt
  boot_main      the same with the fork's main: reports/<SourceRevision>/main.linux.txt
  propose        commits all to ci/build-<SourceRevision> and opens the pull request (tools/pull_request.py), labelled
                 "no change" (both boot records equal the previous build's, no slot moved), "gamedata" (the release
                 fails) or "code regression" (only main fails); payload also in <run dir>/pr.json

A failed boot, test or generator run lands in the pull request body; only a job error (no event, no older snapshot)
stops a build.

Environment (defaults in brackets):
  CSS_CI_HOME       state: runs/, the e2e cache, the lock [~/.cache/cssharp-ci]
  CSS_CI_ARCHIVE    build archive [~/dev/cs2-builds]
  CSS_CI_FORK       fork checkout at the latest release, submodules initialised [$CSS_CI_HOME/fork]
  CSS_CI_MAIN       fork checkout at main, submodules initialised [$CSS_CI_HOME/main]
  CSS_CI_GENERATOR  gamedata-generator binary [$CSS_CI_MAIN/build-tests/gamedata-generator]
  CSS_CI_SERVER     server install the job updates and boots [$CSS_CI_HOME/server]
  CSS_CI_HARNESS    PoC harness used to update it [~/dev/cs2-0downtime-mod-stack-poc/harness/cs2-harness]
  CSS_CI_DATA_REPO  data repo to propose to [this repo]
  CSS_E2E_*         passed to eng/e2e/run.sh; CSS_E2E_HOME defaults to $CSS_CI_HOME/e2e
"""

import dataclasses
import datetime
import difflib
import fcntl
import json
import os
import pathlib
import re
import shutil
import subprocess
import sys
import tempfile

import pull_request
from pull_request import git

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent / "publisher"))  # snapshots.py
from snapshots import builds

HOME = pathlib.Path.home()
NO_CHANGE = "no change"
GAMEDATA = "gamedata"
CODE_REGRESSION = "code regression"
ALL_AVAILABLE = re.compile(r"^Engine Features for build <build>: all \d+ available$", re.M)


@dataclasses.dataclass
class Config:
    home: pathlib.Path
    archive: pathlib.Path
    fork: pathlib.Path
    main: pathlib.Path
    generator: pathlib.Path
    server: pathlib.Path
    harness: pathlib.Path
    data_repo: pathlib.Path

    @classmethod
    def from_env(cls, env=os.environ):
        home = pathlib.Path(env.get("CSS_CI_HOME", HOME / ".cache/cssharp-ci"))
        main = pathlib.Path(env.get("CSS_CI_MAIN", home / "main"))
        return cls(home=home,
                   archive=pathlib.Path(env.get("CSS_CI_ARCHIVE", HOME / "dev/cs2-builds")),
                   fork=pathlib.Path(env.get("CSS_CI_FORK", home / "fork")),
                   main=main,
                   generator=pathlib.Path(env.get("CSS_CI_GENERATOR", main / "build-tests/gamedata-generator")),
                   server=pathlib.Path(env.get("CSS_CI_SERVER", home / "server")),
                   harness=pathlib.Path(env.get("CSS_CI_HARNESS",
                                                HOME / "dev/cs2-0downtime-mod-stack-poc/harness/cs2-harness")),
                   data_repo=pathlib.Path(env.get("CSS_CI_DATA_REPO", pathlib.Path(__file__).resolve().parent.parent)))


@dataclasses.dataclass
class Boot:
    """One headless boot: its name ("release"), what it booted, how it went and its boot record (None: no report)."""
    name: str
    version: str
    status: str
    record: str | None
    tests: str
    failed_tests: list
    log_tail: str = ""

    @property
    def ok(self):
        return self.status == "ok"

    @property
    def failed(self):
        """Did not get through the boot, or booted with an Engine Feature disabled. shortcut: failed native tests do
        not count, the suite is flaky on the laptop server (0-6 different failures per boot of the same code); count
        them once it is stable."""
        return not self.ok or not ALL_AVAILABLE.search(self.record or "")


@dataclasses.dataclass
class Generated:
    """The generator's carry-forward of the linux snapshot (its stderr, parsed), or why it did not run."""
    error: str | None = None
    log: str = ""
    summary: str = ""
    moved: list = dataclasses.field(default_factory=list)  # (key, "from -> to")
    held: list = dataclasses.field(default_factory=list)  # (key, reason)
    warnings: list = dataclasses.field(default_factory=list)

    @classmethod
    def parse(cls, stderr):
        generated = cls(log=stderr)
        for line in stderr.splitlines():
            kind, _, rest = line.partition(" ")
            key, _, detail = rest.partition(": ")  # keys hold "::", never ": "
            if kind == "moved":
                generated.moved.append((key, detail))
            elif kind == "held":
                generated.held.append((key, detail))
            elif kind == "warning:":
                generated.warnings.append(rest)
            elif kind == "carried":
                generated.summary = line
        return generated


@dataclasses.dataclass
class Run:
    config: Config
    event: dict
    work: pathlib.Path  # worktree of the data repo's main; becomes the pull request's tree
    out: pathlib.Path  # run dir
    previous: str | None = None  # SourceRevision of the snapshot carried forward
    generated: Generated | None = None
    server_error: str | None = None
    boots: list = dataclasses.field(default_factory=list)

    @property
    def rev(self):
        return self.event["source_revision"]

    @property
    def label(self):
        return f"{self.event['patch_version']} (SourceRevision {self.rev})"

    def previous_patch(self):
        return json.loads((self.work / "snapshots" / self.previous / "build.json").read_text())["patchVersion"]

    def previous_label(self):
        return f"{self.previous_patch()} (SourceRevision {self.previous})"


class JobError(Exception):
    pass


def read_event(build_dir):
    """The archiver's new-build event for build_dir (README, New-build event)."""
    marker = pathlib.Path(build_dir) / "archived.json"
    try:
        event = json.loads(marker.read_text())
    except (OSError, ValueError) as error:
        raise JobError(f"{marker}: no readable new-build event: {error}")
    for key in ("build_id", "patch_version", "source_revision"):
        if not isinstance(event.get(key), str) or not event[key]:
            raise JobError(f"{marker}: {key} missing")
    if not event["source_revision"].isdigit():
        raise JobError(f"{marker}: source_revision must be digits, got {event['source_revision']!r}")
    return event


def branch_for(rev):
    return f"ci/build-{rev}"


def proposed(data_repo, rev):
    """Whether main already has rev's snapshot or a proposal branch for it exists."""
    for ref in (f"main:snapshots/{rev}", f"refs/heads/{branch_for(rev)}"):
        if subprocess.run(["git", "-C", str(data_repo), "rev-parse", "--verify", "-q", ref],
                          capture_output=True).returncode == 0:
            return True
    return False


# ----------------------------------------------------------------------------------------------------------- steps


def carry_forward(run):
    """snapshots/<rev>/ = the newest older snapshot (byte copy) with this build's patchVersion."""
    snapshots = run.work / "snapshots"
    older = [build.name for build in builds(run.work) if int(build.name) < int(run.rev)]
    if not older:
        raise JobError(f"no snapshot older than SourceRevision {run.rev} to carry forward")
    run.previous = older[-1]
    target = snapshots / run.rev
    shutil.copytree(snapshots / run.previous, target)
    (target / "build.json").write_text(json.dumps({"patchVersion": run.event["patch_version"]}) + "\n")


def generate(run):
    """snapshots/<rev>/linux.json = `gamedata-generator carry-forward` of the previous build's onto this build. Exit 4
    (some Slot Bindings held, left unchanged) still writes it; on any other failure the byte copy stays."""
    if not run.config.generator.is_file():
        run.generated = Generated(error=f"{run.config.generator} not found")
        return
    output = run.out / "generator.linux.json"
    # shortcut: the previous build's archive dir is taken to be its patchVersion, so a letter-suffixed build_id (two
    # builds with one PatchVersion) fails as "not in the archive"; record build_id in build.json when that happens.
    result = subprocess.run([str(run.config.generator), "carry-forward", "--from", run.previous_patch(),
                             "--to", run.event["build_id"],
                             "--gamedata", str(run.work / "snapshots" / run.previous / "linux.json"),
                             "--archive", str(run.config.archive), "--out", str(output)],
                            capture_output=True, text=True)
    (run.out / "generator.log").write_text(result.stderr)
    run.generated = Generated.parse(result.stderr)
    if result.returncode not in (0, 4):
        run.generated.error = f"exit {result.returncode}"
        return
    shutil.copyfile(output, run.work / "snapshots" / run.rev / "linux.json")


def source_revision(server):
    match = re.search(r"^SourceRevision=(\d+)", read_text(server / "game/csgo/steam.inf"), re.M)
    return match.group(1) if match else None


def ensure_server(run):
    """Updates the CI server with the PoC harness unless it is on the build already (Steam serves only the newest)."""
    server = run.config.server
    if source_revision(server) != run.rev:
        result = subprocess.run([str(run.config.harness), "install", "--install-dir", str(server)],
                                capture_output=True, text=True) if run.config.harness.is_file() else None
        (run.out / "server-install.log").write_text(result.stdout + result.stderr if result else "")
    have = source_revision(server)
    if have != run.rev:
        run.server_error = (f"boot failure: server install {server} is on SourceRevision {have or 'unknown'}, not "
                            f"{run.rev} (update with {run.config.harness} install --install-dir {server})")


def boot_release(run):
    run.boots.append(boot(run, "release", run.config.fork))


def boot_main(run):
    run.boots.append(boot(run, "main", run.config.main))


def propose(run):
    branch = branch_for(run.rev)
    found = labels(run)
    payload = {"branch": branch, "title": f"Snapshot for {run.label}", "body": pr_body(run, found), "labels": found}
    (run.out / "pr.json").write_text(json.dumps(payload, indent=2) + "\n")
    pull_request.propose(run.work, branch, payload["title"], payload["body"], payload["labels"])


STEPS = [carry_forward, generate, ensure_server, boot_release, boot_main, propose]


# ---------------------------------------------------------------------------------------------------------- booting


def boot(run, name, fork):
    """Boots the build with FORK's e2e harness on the feed's current Gamedata for it (the previous build's linux
    snapshot, carried forward until this one is merged); writes the boot record."""
    version = describe(fork)
    if run.server_error:
        return Boot(name, version, run.server_error, None, "not run", [])
    out = run.out / name
    env = dict(os.environ, CSS_E2E_SERVER_SRC=str(run.config.server))
    env.setdefault("CSS_E2E_HOME", str(run.config.home / "e2e"))
    gamedata = run.work / "snapshots" / run.previous / "linux.json"
    with open(run.out / f"{name}.log", "w") as log:
        rc = subprocess.run([str(fork / "eng/e2e/run.sh"), "--gamedata", str(gamedata), "--out", str(out)],
                            stdout=log, stderr=subprocess.STDOUT, env=env).returncode
    summary = read_text(out / "summary.txt")
    status = re.search(r"^status: (.*)$", summary, re.M)
    status = status.group(1) if status else f"eng/e2e/run.sh exited {rc} before booting"
    report = resolution_report(read_text(out / "server-console.log"))
    smoke = read_json(out / "smoke-results.json")
    failed = sorted(t["name"] for t in smoke.get("tests", []) if t.get("outcome") == "failed")
    tests = (f"{smoke['passed']} passed, {smoke['failed']} failed, {smoke['skipped']} skipped of {smoke['total']}"
             if smoke else "no results")
    record = None
    if report:
        record = "\n".join(report + ["", "Failed native tests:"] + [f"  {t}" for t in failed] + [""])
        target = run.work / "reports" / run.rev / f"{name}.linux.txt"
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(record)
    tail = "" if status == "ok" else "\n".join(
        (read_text(out / "server-console.log") or read_text(run.out / f"{name}.log")).splitlines()[-40:])
    return Boot(name, version, status, record, tests, failed, tail)


def describe(fork):
    try:
        return git(fork, "describe", "--tags", "--always", "--dirty").strip()
    except (subprocess.CalledProcessError, OSError):
        return f"{fork} (not a git checkout)"


BUILD_LABEL = re.compile(r"for build [^:]+:")


def resolution_report(console):
    """The Resolution Report lines of a server console log, build label replaced by <build> so builds compare: the
    native Bindings line and the managed startup report block (its first line and the indented lines after it)."""
    lines, in_block = [], False
    for line in console.splitlines():
        if in_block and line.startswith("  "):
            lines.append(line.rstrip())
            continue
        in_block = False
        for start in ("Bindings for build ", "Engine Features for build "):
            if start in line:
                lines.append(BUILD_LABEL.sub("for build <build>:", line[line.index(start):].rstrip(), count=1))
                in_block = start.startswith("Engine")
    return lines


# ---------------------------------------------------------------------------------------------------- pull request


def previous_record(run, boot):
    path = run.work / "reports" / run.previous / f"{boot.name}.linux.txt"
    return path.read_text() if path.is_file() else None


def no_change(run):
    return (run.generated.error is None and not run.generated.moved and
            all(b.ok and b.record is not None and b.record == previous_record(run, b) for b in run.boots))


def labels(run):
    """"no change"; else who is to blame for a failure: the Gamedata when the release fails, the fork's code when only
    main does (both boot on the same Gamedata). None when nothing booted (the server install, not either)."""
    if no_change(run):
        return [NO_CHANGE]
    if run.server_error:
        return []
    # shortcut: a release checkout that fails to build (run.sh exit 1) is labelled "gamedata" too; the body shows why.
    # Split setup errors out if that mislabels real builds.
    boots = {b.name: b for b in run.boots}
    if boots["release"].failed:
        return [GAMEDATA]
    return [CODE_REGRESSION] if boots["main"].failed else []


VERDICTS = {
    NO_CHANGE: "**No change** against the previous build.",
    GAMEDATA: "**Gamedata**: the release fails on this build; review the sections below before merging.",
    CODE_REGRESSION: "**Code regression**: `main` fails where the release passes on the same Gamedata; the fix "
                     "belongs in the fork, not in this snapshot.",
}


def generator_section(run, previous):
    g = run.generated
    lines = ["", f"### Generator: {previous} -> {run.label}", ""]
    if g.error:
        lines.append(f"Generator failed: {g.error}. `snapshots/{run.rev}/linux.json` is {previous}'s unchanged.")
        if g.log:
            lines += ["", "```", *g.log.splitlines()[-40:], "```"]
        return lines
    lines.append(f"`gamedata-generator carry-forward` regenerated `snapshots/{run.rev}/linux.json`: {g.summary}")
    if g.moved:
        lines += ["", "Moved:", *[f"- `{key}`: slot {detail}" for key, detail in g.moved]]
    if g.held:
        lines += ["", f"Flagged for a human, left as in {previous} (not regenerated):",
                  *[f"- `{key}`: {reason}" for key, reason in g.held]]
    if g.warnings:
        lines += ["", "Warnings:", *[f"- {warning}" for warning in g.warnings]]
    return lines


def pr_body(run, found):
    previous = run.previous_label()
    regenerated = ("carried forward unchanged (the generator failed, see below)" if run.generated.error else
                   "carried forward with its linux Slot Bindings regenerated by the generator (windows unchanged)")
    lines = [
        f"CI per build for {run.label}, archived {run.event.get('archived_at', 'at an unknown time')}.",
        "",
        f"Adds `snapshots/{run.rev}/`: the snapshot of {previous} {regenerated}, and the boot records "
        f"`reports/{run.rev}/`. Both forks boot on {previous}'s snapshot unchanged: what servers on this build boot "
        f"on until a merge publishes this one.",
        "",
        VERDICTS[found[0]] if found else "**Changed or failed**: review the sections below before merging.",
        "",
        "| Boot | Fork | Result | Native tests |",
        "|---|---|---|---|",
    ]
    lines += [f"| {b.name} | `{b.version}` | {b.status} | {b.tests} |" for b in run.boots]
    lines += generator_section(run, previous)
    for b in run.boots:
        before = previous_record(run, b)
        lines += ["", f"### Boot record diff ({b.name}): {previous} -> {run.label}", ""]
        if b.record is None:
            lines.append("No Resolution Report: the server did not boot far enough (see the log below).")
        elif before is None:
            lines.append(f"No boot record for {previous} (never booted by this job): the whole record is new.")
        if b.record is not None and b.record != before:
            diff = difflib.unified_diff((before or "").splitlines(), b.record.splitlines(),
                                        previous, run.label, lineterm="")
            lines += ["```diff", *diff, "```"]
        elif b.record is not None:
            lines.append("Identical to the previous build's.")
        if b.failed_tests:
            lines += ["", f"Failed native tests ({b.name}):", *[f"- `{t}`" for t in b.failed_tests]]
        if b.log_tail:
            lines += ["", f"<details><summary>Last log lines ({b.name})</summary>", "", "```", b.log_tail, "```",
                      "", "</details>"]
    lines += ["", f"Job run: `{run.out}`. A human merges; nothing is auto-merged."]
    return "\n".join(lines)


# ------------------------------------------------------------------------------------------------------------ main


def process(build_dir, config, steps=STEPS):
    """Runs STEPS for one marked build; returns the run dir, or None when the build is proposed already."""
    event = read_event(build_dir)
    if proposed(config.data_repo, event["source_revision"]):
        print(f"{event['build_id']}: SourceRevision {event['source_revision']} already has a snapshot or proposal")
        return None
    stamp = datetime.datetime.now().strftime("%Y%m%d-%H%M%S")
    out = config.home / "runs" / f"{event['source_revision']}-{stamp}"
    out.mkdir(parents=True)
    (out / "archived.json").write_text(json.dumps(event, indent=2) + "\n")
    work = pathlib.Path(tempfile.mkdtemp(prefix="cssharp-ci-")) / "work"
    git(config.data_repo, "worktree", "add", "-q", "--detach", str(work), "main")
    try:
        run = Run(config, event, work, out)
        for step in steps:
            step(run)
    finally:
        git(config.data_repo, "worktree", "remove", "--force", str(work))
        shutil.rmtree(work.parent, ignore_errors=True)
    return out


def scan(config):
    """Processes every marked build, oldest SourceRevision first; a job error skips that build (retried next scan)."""
    events, status = [], 0
    for marker in config.archive.glob("*/archived.json"):
        try:
            events.append((int(read_event(marker.parent)["source_revision"]), marker.parent))
        except JobError as error:
            print(error, file=sys.stderr)
            status = 1
    for _, build_dir in sorted(events):
        try:
            process(build_dir, config)
        except JobError as error:
            print(f"{build_dir}: {error}", file=sys.stderr)
            status = 1
    return status


def read_text(path):
    try:
        return pathlib.Path(path).read_text(errors="replace")
    except OSError:
        return ""


def read_json(path):
    try:
        return json.loads(pathlib.Path(path).read_text())
    except (OSError, ValueError):
        return {}


def main(argv):
    if len(argv) not in (1, 2) or argv[0] not in ("scan", "run") or (argv[0] == "run") != (len(argv) == 2):
        raise SystemExit(__doc__)
    config = Config.from_env()
    config.home.mkdir(parents=True, exist_ok=True)
    with open(config.home / "lock", "w") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise SystemExit(f"another run holds {config.home / 'lock'}")
        if argv[0] == "scan":
            return scan(config)
        try:
            out = process(argv[1], config)
        except JobError as error:
            raise SystemExit(f"error: {error}")
        if out:
            print(f"run dir: {out}")
        return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
