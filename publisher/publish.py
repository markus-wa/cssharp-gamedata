#!/usr/bin/env python3
"""Builds and signs the Gamedata Feed that CounterStrikeSharp verifies natively (its src/core/gamedata_feed.h, ADR-0006).

  publish.py publish --key KEY.pem [--previous INDEX] [--issued-at TIME] --out DIR [ROOT]
      Reads ROOT/snapshots/<SourceRevision>/{build.json, linux.json, windows.json} (ROOT defaults to this repo) and
      writes DIR/snapshots/<SourceRevision>/<os>.json, DIR/index.json and DIR/index.json.sig. seq is the previous
      index's seq + 1 (INDEX = the last published index.json), or 1 without one. Refuses snapshots that are not
      Gamedata JSON or exceed the core's caps, and writes nothing then.

  publish.py pubkey KEY.pem
      Prints the Ed25519 public key (64 hex digits, as GamedataFeedPublicKeys takes it) and its key id.

Index bytes are deterministic for the same input. The signature file is the key id (first 8 bytes of sha256 of the
public key) followed by the Ed25519 signature over b"cssharp-gamedata-index-v1\\0" + the index bytes.

Keys are PEM Ed25519 private keys (openssl genpkey -algorithm ed25519). test-key.pem next to this script is the test
key the core trusts until production keys ship; it is public, never use it for a real feed.
"""

import argparse
import datetime
import hashlib
import json
import pathlib
import sys

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat, load_pem_private_key

from snapshots import OPERATING_SYSTEMS, builds

INDEX_SIGNATURE_PREFIX = b"cssharp-gamedata-index-v1\0"
KILL_SWITCHES = "disabledEngineFeatures"
# The core's transport caps (spec C, Transport): larger files never reach a server.
SNAPSHOT_CAP = 1024 * 1024
INDEX_CAP = 64 * 1024


def load_key(path):
    key = load_pem_private_key(pathlib.Path(path).read_bytes(), password=None)
    if not isinstance(key, Ed25519PrivateKey):
        raise SystemExit(f"{path}: not an Ed25519 private key")
    return key


def public_key_bytes(key):
    return key.public_key().public_bytes(Encoding.Raw, PublicFormat.Raw)


def key_id(public_key):
    return hashlib.sha256(public_key).digest()[:8]


def sign_index(key, index):
    """The signature file's bytes for the index bytes."""
    return key_id(public_key_bytes(key)) + key.sign(INDEX_SIGNATURE_PREFIX + index)


def parse_json(data):
    """Strict JSON as the core's parser takes it: UTF-8 without BOM, no NaN or Infinity."""
    def refuse_constant(name):
        raise ValueError(f"{name} is not JSON")

    return json.loads(data.decode("utf-8"), parse_constant=refuse_constant)


def check_gamedata(name, snapshot):
    """Raises ValueError unless snapshot is Gamedata the core accepts: an object of entry objects plus an optional
    disabledEngineFeatures list of {id, reason}. The core skips anything else silently, which would hide an edit."""
    if len(snapshot) > SNAPSHOT_CAP:
        raise ValueError(f"{name}: {len(snapshot)} bytes, over the {SNAPSHOT_CAP} byte cap")
    try:
        gamedata = parse_json(snapshot)
    except ValueError as error:  # UnicodeDecodeError and JSONDecodeError are ValueErrors
        raise ValueError(f"{name}: not JSON ({error})") from None
    if not isinstance(gamedata, dict):
        raise ValueError(f"{name}: not a JSON object")
    for key, value in gamedata.items():
        if key == KILL_SWITCHES:
            if not isinstance(value, list) or not all(
                    isinstance(kill, dict) and isinstance(kill.get("id"), str) and isinstance(kill.get("reason"), str)
                    for kill in value):
                raise ValueError(f"{name}: {KILL_SWITCHES} must be a list of {{\"id\", \"reason\"}} strings")
        elif not isinstance(value, dict):
            raise ValueError(f"{name}: entry {key!r} is not an object")


def previous_seq(previous):
    try:
        seq = parse_json(previous).get("seq")
    except (ValueError, AttributeError):
        seq = None
    if type(seq) is not int or seq < 0:
        raise ValueError("previous index has no valid seq")
    return seq


def read_build(build):
    """The build's patchVersion and {os: snapshot bytes}, validated."""
    name = f"snapshots/{build.name}"
    if not build.name.isdigit():
        raise ValueError(f"{name}: directory name must be a SourceRevision")
    allowed = {"build.json"} | {f"{os_name}.json" for os_name in OPERATING_SYSTEMS}
    for path in build.iterdir():
        if path.name not in allowed:
            raise ValueError(f"{name}/{path.name}: unexpected file, expected one of {sorted(allowed)}")
    try:
        patch_version = parse_json((build / "build.json").read_bytes()).get("patchVersion")
    except (OSError, ValueError, AttributeError):
        patch_version = None
    if not isinstance(patch_version, str) or not patch_version:
        raise ValueError(f"{name}/build.json: must be {{\"patchVersion\": \"<PatchVersion>\"}}")
    snapshots = {os_name: (build / f"{os_name}.json").read_bytes()
                 for os_name in OPERATING_SYSTEMS if (build / f"{os_name}.json").is_file()}
    if not snapshots:
        raise ValueError(f"{name}: no snapshot, expected one of {OPERATING_SYSTEMS}")
    for os_name, snapshot in snapshots.items():
        check_gamedata(f"{name}/{os_name}.json", snapshot)
    return patch_version, snapshots


def publish(root, key, previous, issued_at, out):
    """Writes the feed for root's snapshots into out. previous is the last published index's bytes, or None."""
    seq = 1 if previous is None else previous_seq(previous) + 1
    listed, files = {}, {}
    # shortcut: the index lists every build and refuses past 64 KiB (~250 builds); prune old builds from the index
    # when the data repo nears that.
    directories = [path for path in (pathlib.Path(root) / "snapshots").iterdir() if path.is_dir()]
    for build in [path for path in directories if not path.name.isdigit()] + builds(root):  # the misnamed are refused
        patch_version, snapshots = read_build(build)
        entry = listed[build.name] = {"patchVersion": patch_version}
        for os_name, snapshot in snapshots.items():
            # shortcut: a snapshot's URL is per build, not per content, so an edit can meet a CDN-cached old copy
            # (hash mismatch, the core falls back) until caches expire; use content-addressed names if hosting shows it.
            file = f"snapshots/{build.name}/{os_name}.json"
            entry[os_name] = {"file": file, "size": len(snapshot), "sha256": hashlib.sha256(snapshot).hexdigest()}
            files[file] = snapshot

    index = (json.dumps({"seq": seq, "issued_at": issued_at, "builds": listed}, indent=2, sort_keys=True) + "\n").encode()
    if len(index) > INDEX_CAP:
        raise ValueError(f"index is {len(index)} bytes, over the {INDEX_CAP} byte cap")

    out = pathlib.Path(out)
    for file, snapshot in files.items():
        (out / file).parent.mkdir(parents=True, exist_ok=True)
        (out / file).write_bytes(snapshot)
    (out / "index.json").write_bytes(index)
    (out / "index.json.sig").write_bytes(sign_index(key, index))


def main(argv):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    commands = parser.add_subparsers(dest="command", required=True)
    pubkey = commands.add_parser("pubkey")
    pubkey.add_argument("key")
    build = commands.add_parser("publish")
    build.add_argument("--key", required=True)
    build.add_argument("--previous", type=pathlib.Path, help="the last published index.json")
    build.add_argument("--issued-at", default=datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"))
    build.add_argument("--out", required=True)
    build.add_argument("root", nargs="?", default=pathlib.Path(__file__).resolve().parent.parent)
    args = parser.parse_args(argv)

    key = load_key(args.key)
    if args.command == "pubkey":
        print(public_key_bytes(key).hex(), key_id(public_key_bytes(key)).hex())
        return
    try:
        publish(args.root, key, args.previous.read_bytes() if args.previous else None, args.issued_at, args.out)
    except ValueError as error:
        raise SystemExit(f"refused: {error}")


if __name__ == "__main__":
    main(sys.argv[1:])
