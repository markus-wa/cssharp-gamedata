#!/usr/bin/env python3
"""Upstream Gamedata intake: proposes upstream's gamedata.json changes as a pull request on this data repo.

  upstream_intake.py --upstream-repo REPO [--ref REF] [ROOT]

Run after the fork syncs upstream, with REPO = the fork checkout whose REF (default origin/main) is upstream.
Compares upstream's bundled gamedata.json at REF with the newest snapshot per OS in ROOT (default this repo).
Every value upstream has and the snapshot lacks or holds differently is taken from upstream, on a branch
upstream-intake/<commit> whose pull request lists each key with the upstream value, ours and the upstream commit
that set it. Keys and fields only we have (Slot Binding `vtable`, `disabledEngineFeatures`, interface slots) are
never touched, and neither is a value we blanked as a Kill Switch. No differences: no branch, no pull request.
"""

import argparse
import functools
import json
import pathlib
import sys

import pull_request
from pull_request import git

UPSTREAM_GAMEDATA = "configs/addons/counterstrikesharp/gamedata/gamedata.json"
OPERATING_SYSTEMS = ("linux", "windows")
MISSING = object()


def newest_snapshots(root):
    """{os: path} of the newest SourceRevision's snapshot per OS (SourceRevisions only grow)."""
    builds = sorted((p for p in (root / "snapshots").iterdir() if p.name.isdigit()), key=lambda p: int(p.name))
    newest = {}
    for build in builds:
        for os_name in OPERATING_SYSTEMS:
            if (build / f"{os_name}.json").exists():
                newest[os_name] = build / f"{os_name}.json"
    return newest


def differences(upstream, ours, path=()):
    """(path, upstream value, our value or MISSING) for every upstream value ours lacks or holds differently."""
    for name, value in upstream.items():
        mine = ours.get(name, MISSING)
        if isinstance(value, dict) and isinstance(mine, dict):
            yield from differences(value, mine, path + (name,))
        elif value != mine:
            yield path + (name,), value, mine


def is_kill(value):
    """A Binding killed by blanking its value (README, Add a kill)."""
    return value == "" or value is None


def set_path(document, path, value):
    for name in path[:-1]:
        document = document.setdefault(name, {})
    document[path[-1]] = value


def value_at(document, path):
    for name in path:
        if not isinstance(document, dict) or name not in document:
            return MISSING
        document = document[name]
    return document


class Upstream:
    def __init__(self, repo, ref):
        self.repo = repo
        self.commit = git(repo, "rev-parse", "--verify", f"{ref}^{{commit}}").strip()
        self.history = git(repo, "log", "--format=%H", self.commit, "--", UPSTREAM_GAMEDATA).split()
        self.gamedata = self.at(self.commit)

    @functools.cache
    def at(self, commit):
        return json.loads(git(self.repo, "show", f"{commit}:{UPSTREAM_GAMEDATA}"))

    def setter(self, path):
        """The oldest commit of the unbroken run, newest first, in which upstream's value at path is today's."""
        value, setter = value_at(self.gamedata, path), self.commit
        for commit in self.history:
            if value_at(self.at(commit), path) != value:
                break
            setter = commit
        return setter

    def describe(self, commit):
        return git(self.repo, "log", "-1", "--format=`%h` %s", commit).strip()


def code(value):
    if value is MISSING:
        return "(missing)"
    return "`" + json.dumps(value, ensure_ascii=False).replace("|", "\\|") + "`"


def intake(root, upstream):
    """Applies upstream's values to the newest snapshots in ROOT; returns (title, body) or None without changes."""
    rows, kept, keys = [], [], set()
    for snapshot in newest_snapshots(root).values():
        ours = json.loads(snapshot.read_text(encoding="utf-8"))
        changed = False
        for path, value, mine in differences(upstream.gamedata, ours):
            field = f"`{'.'.join(path[1:])}`" if len(path) > 1 else "(entry)"
            row = (f"| `{path[0]}` | {field} | {code(value)} | {code(mine)} | "
                   f"`{snapshot.relative_to(root)}` | {upstream.describe(upstream.setter(path))} |")
            if is_kill(mine):
                kept.append(row)
                continue
            set_path(ours, path, value)
            rows.append(row)
            keys.add(path[0])
            changed = True
        if changed:
            snapshot.write_text(json.dumps(ours, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    for row in kept:
        print("kill kept, upstream value not taken:", row)
    if not rows:
        return None
    header = "| Key | Field | Upstream | Ours | Snapshot | Upstream commit |\n|---|---|---|---|---|---|"
    body = (f"Upstream `{UPSTREAM_GAMEDATA}` at {upstream.commit} differs from the newest snapshots. "
            "This takes upstream's value for each row; keys, fields and Kill Switches only we have are kept.\n\n"
            + header + "\n" + "\n".join(rows))
    if kept:
        body += ("\n\nKill Switches kept (we blanked the value; upstream has one). Lift a kill by hand if upstream's "
                 "value fixes it:\n\n" + header + "\n" + "\n".join(kept))
    return f"Upstream Gamedata intake from {upstream.commit[:12]}: {', '.join(sorted(keys))}", body


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--upstream-repo", type=pathlib.Path, required=True)
    parser.add_argument("--ref", default="origin/main")
    parser.add_argument("root", nargs="?", type=pathlib.Path, default=pathlib.Path(__file__).resolve().parent.parent)
    args = parser.parse_args(argv)
    pull_request.require_clean(args.root)
    upstream = Upstream(args.upstream_repo, args.ref)
    proposal = intake(args.root, upstream)
    if proposal is None:
        print(f"no differences from upstream {upstream.commit[:12]}: no pull request")
        return
    pull_request.open(args.root, f"upstream-intake/{upstream.commit[:12]}", *proposal)


if __name__ == "__main__":
    sys.exit(main())
