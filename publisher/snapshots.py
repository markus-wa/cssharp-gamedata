"""The layout of snapshots/ in this repo: snapshots/<SourceRevision>/{build.json, <os>.json}. Stdlib only, shared by the
publisher, tools/ and the fork's eng/gamedata/bundle.py. SourceRevisions are compared as numbers, never as text."""

import pathlib

OPERATING_SYSTEMS = ("linux", "windows")


def builds(root):
    """The snapshots/<SourceRevision> directories under root, oldest first (other names are ignored here)."""
    found = (path for path in (pathlib.Path(root) / "snapshots").iterdir() if path.is_dir() and path.name.isdigit())
    return sorted(found, key=lambda path: int(path.name))


def newest(root, os_name, before=None):
    """snapshots/<rev>/<os_name>.json of the highest rev (below int(before) when given) that has one, or None."""
    for build in reversed(builds(root)):
        if (before is None or int(build.name) < int(before)) and (build / f"{os_name}.json").is_file():
            return build / f"{os_name}.json"
    return None
