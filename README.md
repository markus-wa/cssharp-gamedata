# cssharp-gamedata

The Gamedata Feed for the CounterStrikeSharp fork: the only place Gamedata is edited. CI and humans open pull
requests; a human merges; a merge publishes a signed feed that servers verify before using it
(CounterStrikeSharp ADR-0006).

## Layout

```
snapshots/<SourceRevision>/build.json     {"patchVersion": "1.42.0.1"}, the human label for the build
snapshots/<SourceRevision>/linux.json     the Gamedata Snapshot a Linux server on that build boots on
snapshots/<SourceRevision>/windows.json   the same for Windows (optional; may lag Linux)
publisher/publish.py                      builds and signs the feed
publisher/fixtures/                       a tiny feed the fork's native tests verify (cross-implementation check)
tools/upstream_intake.py                  proposes upstream's gamedata.json changes as a pull request
tools/pull_request.py                     commits a proposal to a branch and opens its pull request
.github/workflows/publish.yml             lint, test and dry run on PRs; publish on merge to main
```

`SourceRevision` is the `SourceRevision=` line of the build's `game/csgo/steam.inf`. A snapshot is a complete
`gamedata.json` in today's shape (top-level entries with `signatures`, `offsets`, `vtable`) plus the optional
`disabledEngineFeatures` list. It is never a delta.

The first snapshot, `snapshots/11268945` (1.42.0.1), is the fork's bundled `gamedata.json` as of spec C ticket 08,
identical for both OSes (each OS reads its own keys from it).

## Edit a snapshot

1. Edit `snapshots/<SourceRevision>/<os>.json` for the build you are fixing. For a new build, copy the previous
   build's directory to the new `SourceRevision` and set its `build.json` `patchVersion`.
2. Check it locally: `python3 publisher/publish.py publish --key publisher/test-key.pem --out /tmp/feed`.
   It refuses (and says which file) anything the core would not take: invalid JSON, a top-level value that is not an
   object, a malformed kill list, a snapshot over 1 MiB, an index over 64 KiB, an unexpected file name.
3. Open a PR. CI lints, tests and does the same dry run.

## Add a kill

A Kill Switch turns a broken Engine Feature or Binding off on servers without a release.

- **Engine Feature:** add to the top-level list in each affected OS's snapshot:
  ```json
  "disabledEngineFeatures": [
    { "id": "cssharp.server/game-system-events", "reason": "crashes on 1.42.0.1, see #1234" }
  ]
  ```
  `id` is the Engine Feature id the startup report prints; `reason` shows in the report and in plugin errors.
  Operators can override it with `ForceEnableEngineFeatures` in `core.json`.
- **Binding:** blank its value for the OS: `""` for a signature, `null` for an offset or slot. That is "disabled by
  gamedata", distinct from a key missing from Gamedata. Do not delete the key.

Kills in a snapshot stay in force on later builds that carry that snapshot forward, until a snapshot for the new
build drops them.

## Upstream intake

Upstream CounterStrikeSharp still edits its bundled `gamedata.json`. After syncing the fork with upstream, run from
a clean checkout of this repo's `main`:

```
python3 tools/upstream_intake.py --upstream-repo <fork checkout> [--ref origin/main]
```

It compares upstream's `configs/addons/counterstrikesharp/gamedata/gamedata.json` at that ref with the newest
snapshot per OS. Each value upstream has that a snapshot lacks or holds differently is taken from upstream on a new
branch `upstream-intake/<commit>`, in one commit whose message is the pull request: a row per key and field with
upstream's value, ours, the snapshot and the upstream commit that set it. Keys and fields only we have (`vtable`,
`disabledEngineFeatures`, the interface slots) are never touched, and neither is a value blanked as a kill (listed
apart; lift it by hand). No differences, no branch. With a git remote it pushes the branch and runs `gh pr create`;
without one it stops after the commit.

Tests: `python3 -m unittest discover -s tools`. The replay of upstream's Nov 13 edits needs a fork checkout
(`CSSHARP_FORK_REPO`, default `~/dev/other/CounterStrikeSharp`) and is skipped without one.

## What a merge publishes

On a merge to `main`, the `publish` job runs in the protected `gamedata-feed` environment and:

1. fetches the last published `index.json` and sets `seq` to its `seq` + 1 (1 for the very first publish; any other
   fetch failure stops the publish, because a lower `seq` is rejected by every server as a rollback);
2. builds `index.json` from every snapshot here: per `SourceRevision` its `patchVersion` and per OS
   `{file, size, sha256}`, plus `seq` and `issued_at` (the merge commit's time, so a re-run gives the same bytes);
3. signs it: `index.json.sig` = 8-byte key id (first 8 bytes of sha256 of the public key) + Ed25519 signature over
   `"cssharp-gamedata-index-v1\0"` + the index bytes;
4. deploys `index.json`, `index.json.sig` and `snapshots/<SourceRevision>/<os>.json`.

Servers boot on it from their next restart.

**Until ticket 09** the job signs with the public test key `publisher/test-key.pem` (the key the fork's core trusts
for now; key id `de4a068ed7d94def`) and deploys to a dry-run target: the feed is uploaded as the `gamedata-feed`
workflow artifact, nothing goes live. Ticket 09 adds the signing-key secret, `GAMEDATA_FEED_URL` and the host.

## Publisher

```
python3 publisher/publish.py publish --key KEY.pem [--previous INDEX] [--issued-at TIME] --out DIR [ROOT]
python3 publisher/publish.py pubkey KEY.pem      # public key hex (for GamedataFeedPublicKeys) and key id
```

Needs `pip install -r publisher/requirements.txt`. Tests:

```
python3 -m unittest discover -s publisher
python3 -m unittest discover -s .github          # the action SHA-pin lint
```

Every third-party action in the workflows is pinned by full commit SHA; `.github/check-action-pins.sh` fails the
build otherwise.

## Cross-implementation fixtures

`publisher/fixtures` is published in place by the publisher and checked byte for byte by its tests. The fork keeps a
copy at `tests/native/fixtures/gamedata-feed`, which its native verifier must accept (and reject when mutated). After
a change to the publisher's output, regenerate and copy it over, then run the fork's native tests:

```
python3 publisher/publish.py publish --key publisher/test-key.pem --issued-at 2026-11-27T00:00:00Z \
    --out publisher/fixtures publisher/fixtures
cp -r publisher/fixtures/. <fork>/tests/native/fixtures/gamedata-feed/
```
