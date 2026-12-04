#!/usr/bin/env python3
"""Builds and signs the Gamedata Feed that CounterStrikeSharp verifies natively (its src/core/gamedata_feed.h, ADR-0006).

  publish.py publish --key KEY.pem [--previous INDEX [--trust-key PUBKEY]...] [--issued-at TIME] --out DIR [ROOT]
      Reads ROOT/snapshots/<SourceRevision>/{build.json, linux.json, windows.json} (ROOT defaults to this repo) and
      writes DIR/snapshots/<SourceRevision>/<os>.<hash>.json, DIR/index.json and DIR/index.json.sig. seq is the previous
      index's seq + 1 (INDEX = the last published index.json, with its INDEX.sig next to it, which must verify
      against one of TRUSTED_KEYS before INDEX is read), or 1 without one. --trust-key (64 hex digits, repeatable)
      verifies INDEX.sig against the given keys instead of TRUSTED_KEYS: for test feeds signed with test-key.pem
      (CounterStrikeSharp's e2e restart-notice.sh); the publish job never passes it. Refuses snapshots that are not
      Gamedata JSON or exceed the core's caps, a previous index that does not verify, and a seq of 2^63 or more (the
      core rejects those); it writes nothing then.

  publish.py pubkey KEY.pem
      Prints the Ed25519 public key (64 hex digits, as GamedataFeedPublicKeys takes it) and its key id.

A published snapshot is immutable: its file name carries the first 16 hex digits of its sha256 (<hash>), so an edited
source snapshot publishes as a new file and a cached old copy can never be served under the new name. Index bytes are
deterministic for the same input. The signature file is the key id (first 8 bytes of sha256 of the
public key) followed by the Ed25519 signature over b"cssharp-gamedata-index-v1\\0" + the index bytes.

Keys are PEM Ed25519 private keys (openssl genpkey -algorithm ed25519). test-key.pem next to this script is the public
test key of pull request dry runs and the cross-implementation fixtures; never use it for a real feed.
"""

import argparse
import datetime
import hashlib
import json
import pathlib
import sys

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey, Ed25519PublicKey
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat, load_pem_private_key

from snapshots import OPERATING_SYSTEMS, builds

INDEX_SIGNATURE_PREFIX = b"cssharp-gamedata-index-v1\0"
KILL_SWITCHES = "disabledEngineFeatures"
# The core's transport caps (spec C, Transport): larger files never reach a server.
SNAPSHOT_CAP = 1024 * 1024
INDEX_CAP = 64 * 1024
# The core rejects an index whose seq is 2^63 or more: never publish one.
SEQ_LIMIT = 2 ** 63
# The keys that may have signed the live index (raw Ed25519 public keys): the production CI key (key id
# 46e04bbbeb56f109) and the offline backup key (45bd7b4152d72541). Key rotation (README) adds a key here before the
# signing-key secret switches to it.
TRUSTED_KEYS = (
    bytes.fromhex("851950cec60f9bfd5b2e15479445c93b945bb7e7d8399997ad9997ce85a38441"),
    bytes.fromhex("0f09375d59bf952e7b2954a0cf4243a8f95e017e8e863f4b6a44045ce196539c"),
)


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


def verified_seq(index, signature, trusted):
    """The seq of a published index whose signature file verifies against one of the trusted public keys (key id,
    domain prefix, Ed25519), checked before a byte of index is parsed. Raises ValueError otherwise: the seq of an index
    nobody can vouch for must not decide the next seq."""
    signer = next((key for key in trusted if key_id(key) == signature[:8]), None)
    if len(signature) != 72 or signer is None:
        raise ValueError("previous index signature is not a signature file by a trusted key")
    try:
        Ed25519PublicKey.from_public_bytes(signer).verify(signature[8:], INDEX_SIGNATURE_PREFIX + index)
    except InvalidSignature:
        raise ValueError("previous index signature invalid") from None
    try:
        seq = parse_json(index).get("seq")
    except (ValueError, AttributeError):
        seq = None
    if type(seq) is not int or not 0 <= seq < SEQ_LIMIT:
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


def publish(root, key, previous, issued_at, out, trusted):
    """Writes the feed for root's snapshots into out. previous is the last published (index bytes, signature file
    bytes), or None; it must verify against one of the trusted public keys."""
    seq = 1 if previous is None else verified_seq(*previous, trusted) + 1
    if seq >= SEQ_LIMIT:
        raise ValueError(f"seq would reach 2^63 ({seq}), which the core rejects")
    listed, files = {}, {}
    # shortcut: the index lists every build and refuses past 64 KiB (~250 builds); prune old builds from the index
    # when the data repo nears that.
    directories = [path for path in (pathlib.Path(root) / "snapshots").iterdir() if path.is_dir()]
    for build in [path for path in directories if not path.name.isdigit()] + builds(root):  # the misnamed are refused
        patch_version, snapshots = read_build(build)
        entry = listed[build.name] = {"patchVersion": patch_version}
        for os_name, snapshot in snapshots.items():
            sha256 = hashlib.sha256(snapshot).hexdigest()
            file = f"snapshots/{build.name}/{os_name}.{sha256[:16]}.json"
            entry[os_name] = {"file": file, "size": len(snapshot), "sha256": sha256}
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


def public_key_hex(text):
    key = bytes.fromhex(text)
    if len(key) != 32:
        raise ValueError
    return key


def main(argv):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    commands = parser.add_subparsers(dest="command", required=True)
    pubkey = commands.add_parser("pubkey")
    pubkey.add_argument("key")
    build = commands.add_parser("publish")
    build.add_argument("--key", required=True)
    build.add_argument("--previous", type=pathlib.Path, help="the last published index.json")
    build.add_argument("--trust-key", type=public_key_hex, action="append", metavar="PUBKEY",
                       help="verify --previous against this public key instead of the production keys (test feeds)")
    build.add_argument("--issued-at", default=datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"))
    build.add_argument("--out", required=True)
    build.add_argument("root", nargs="?", default=pathlib.Path(__file__).resolve().parent.parent)
    args = parser.parse_args(argv)

    key = load_key(args.key)
    if args.command == "pubkey":
        print(public_key_bytes(key).hex(), key_id(public_key_bytes(key)).hex())
        return
    try:
        previous = None
        if args.previous:
            signature = args.previous.with_name(args.previous.name + ".sig")
            previous = (args.previous.read_bytes(), signature.read_bytes() if signature.is_file() else b"")
        publish(args.root, key, previous, args.issued_at, args.out, args.trust_key or TRUSTED_KEYS)
    except ValueError as error:
        raise SystemExit(f"refused: {error}")


if __name__ == "__main__":
    main(sys.argv[1:])
