#!/usr/bin/env python3
"""Tests for publish.py: python3 -m unittest discover -s publisher (needs the cryptography package)."""

import hashlib
import json
import pathlib
import tempfile
import unittest

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

import publish

HERE = pathlib.Path(__file__).resolve().parent
REPO = HERE.parent
TEST_KEY = HERE / "test-key.pem"
FIXTURES = HERE / "fixtures"
# The test key the core trusts until production keys ship (CounterStrikeSharp src/core/gamedata_feed.cpp).
BUILTIN_TEST_PUBLIC_KEY = "7a8dad7c818602e6381074af43f1bf44903323425627485d51125e2db4f28b5b"
ISSUED_AT = "2026-11-27T00:00:00Z"
SNAPSHOT = b'{ "Foo": { "offsets": { "linux": 1, "windows": 2 } } }\n'


class PublishTest(unittest.TestCase):
    def setUp(self):
        self.key = publish.load_key(TEST_KEY)
        self.dir = pathlib.Path(tempfile.mkdtemp())
        self.root = self.dir / "repo"
        self.add_build("11268945", "1.42.0.1", linux=SNAPSHOT)

    def add_build(self, source_revision, patch_version, **snapshots):
        build = self.root / "snapshots" / source_revision
        build.mkdir(parents=True)
        (build / "build.json").write_text(json.dumps({"patchVersion": patch_version}))
        for os_name, snapshot in snapshots.items():
            (build / f"{os_name}.json").write_bytes(snapshot)
        return build

    def publish(self, out="feed", previous=None):
        out = self.dir / out
        publish.publish(self.root, self.key, previous, ISSUED_AT, out)
        return out

    def index(self, out):
        return json.loads((out / "index.json").read_bytes())

    def assertRefused(self, message):
        with self.assertRaisesRegex(ValueError, message):
            self.publish()

    def test_the_test_key_is_the_one_the_core_trusts(self):
        self.assertEqual(publish.public_key_bytes(self.key).hex(), BUILTIN_TEST_PUBLIC_KEY)

    def test_first_publish_has_seq_1_and_each_publish_increments_the_last_published_seq(self):
        first = self.publish("first")
        second = self.publish("second", previous=(first / "index.json").read_bytes())

        self.assertEqual(self.index(first)["seq"], 1)
        self.assertEqual(self.index(second)["seq"], 2)
        self.assertEqual(self.index(self.publish("later", previous=b'{"seq": 41}'))["seq"], 42)

    def test_a_previous_index_without_a_seq_is_refused(self):
        for previous in (b"not json", b"{}", b'{"seq": "7"}', b'{"seq": -1}', b'{"seq": true}'):
            with self.subTest(previous=previous), self.assertRaisesRegex(ValueError, "previous index"):
                self.publish(previous=previous)

    def test_index_lists_each_build_with_its_patch_version_and_each_snapshot_with_its_size_and_sha256(self):
        windows = b'{ "Foo": { "offsets": { "windows": 2 } } }'
        self.add_build("11228971", "1.41.9.7", linux=SNAPSHOT, windows=windows)
        out = self.publish()
        builds = self.index(out)["builds"]

        self.assertEqual(sorted(builds), ["11228971", "11268945"])
        self.assertEqual(builds["11268945"]["patchVersion"], "1.42.0.1")
        self.assertNotIn("windows", builds["11268945"])
        self.assertEqual(builds["11228971"]["windows"]["size"], len(windows))
        self.assertEqual(builds["11228971"]["windows"]["sha256"], hashlib.sha256(windows).hexdigest())
        for build in builds.values():
            self.assertEqual((out / build["linux"]["file"]).read_bytes(), SNAPSHOT)
        self.assertEqual(self.index(out)["issued_at"], ISSUED_AT)

    def test_signature_file_is_key_id_and_a_signature_over_prefix_and_index(self):
        out = self.publish()
        index = (out / "index.json").read_bytes()
        signature = (out / "index.json.sig").read_bytes()
        public = Ed25519PublicKey.from_public_bytes(bytes.fromhex(BUILTIN_TEST_PUBLIC_KEY))

        self.assertEqual(len(signature), 72)
        self.assertEqual(signature[:8], hashlib.sha256(bytes.fromhex(BUILTIN_TEST_PUBLIC_KEY)).digest()[:8])
        public.verify(signature[8:], b"cssharp-gamedata-index-v1\0" + index)
        with self.assertRaises(InvalidSignature):
            public.verify(signature[8:], index)

    def test_same_input_gives_the_same_index_and_signature_bytes(self):
        first, second = self.publish("a"), self.publish("b")
        for name in ("index.json", "index.json.sig"):
            self.assertEqual((first / name).read_bytes(), (second / name).read_bytes(), name)

    def test_snapshots_that_are_not_gamedata_json_are_refused(self):
        refused = {
            "not json": b"not json",
            "NaN": b'{ "Foo": { "offsets": { "linux": NaN } } }',
            "UTF-8 BOM": b'\xef\xbb\xbf{ "Foo": {} }',
            "invalid UTF-8": b'{ "Foo\xff": {} }',
            "top level not an object": b'[{ "Foo": {} }]',
            "entry not an object": b'{ "Foo": "bar" }',
            "kill list not a list": b'{ "disabledEngineFeatures": { "id": "cssharp.x/y", "reason": "r" } }',
            "kill without id": b'{ "disabledEngineFeatures": [{ "reason": "r" }] }',
            "kill without reason": b'{ "disabledEngineFeatures": [{ "id": "cssharp.x/y" }] }',
            "kill not an object": b'{ "disabledEngineFeatures": ["cssharp.x/y"] }',
        }
        snapshot = self.root / "snapshots" / "11268945" / "linux.json"
        for name, content in refused.items():
            with self.subTest(name):
                snapshot.write_bytes(content)
                self.assertRefused("snapshots/11268945/linux.json")

    def test_a_snapshot_with_entries_and_a_kill_list_is_accepted(self):
        snapshot = b'{ "Foo": {}, "disabledEngineFeatures": [{ "id": "cssharp.x/y", "reason": "crashes on 1.42" }] }'
        (self.root / "snapshots" / "11268945" / "linux.json").write_bytes(snapshot)
        self.assertEqual((self.publish() / "snapshots" / "11268945" / "linux.json").read_bytes(), snapshot)

    def test_a_snapshot_over_1_mib_is_refused(self):
        filler = b'{ "Foo": { "pad": "' + b"x" * (1024 * 1024) + b'" } }'
        (self.root / "snapshots" / "11268945" / "linux.json").write_bytes(filler)
        self.assertRefused("over the 1048576 byte cap")

    def test_an_index_over_64_kib_is_refused(self):
        for revision in range(400):
            self.add_build(str(10000000 + revision), "1.0.0.0", linux=SNAPSHOT, windows=SNAPSHOT)
        self.assertRefused("index is .* over the 65536 byte cap")

    def test_a_malformed_build_directory_is_refused(self):
        self.add_build("11228971", "1.41.9.7", Linux=SNAPSHOT)
        self.assertRefused("snapshots/11228971/Linux.json")

    def test_a_build_without_a_patch_version_or_snapshot_is_refused(self):
        build = self.add_build("11228971", "1.41.9.7")
        self.assertRefused("snapshots/11228971: no snapshot")
        (build / "linux.json").write_bytes(SNAPSHOT)
        (build / "build.json").write_text("{}")
        self.assertRefused("snapshots/11228971/build.json")
        (build / "build.json").write_text('{ "patchVersion": "1.41.9.7" }')
        self.add_build("latest", "1.42.0.1", linux=SNAPSHOT)
        self.assertRefused("snapshots/latest")

    def test_the_cross_implementation_fixtures_are_what_the_publisher_produces(self):
        # CounterStrikeSharp's native tests verify a copy of publisher/fixtures (tests/native/fixtures/gamedata-feed).
        out = self.dir / "fixtures"
        publish.publish(FIXTURES, self.key, None, ISSUED_AT, out)
        for name in ("index.json", "index.json.sig"):
            self.assertEqual((out / name).read_bytes(), (FIXTURES / name).read_bytes(), name)

    def test_the_snapshots_in_this_repo_publish(self):
        out = self.dir / "repo-feed"
        publish.publish(REPO, self.key, None, ISSUED_AT, out)
        self.assertIn("11268945", self.index(out)["builds"])


if __name__ == "__main__":
    unittest.main()
