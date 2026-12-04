# cssharp-gamedata

The Gamedata Feed for the CounterStrikeSharp fork: the only place Gamedata is edited. CI and humans open pull
requests; a human merges; a merge publishes a signed feed that servers verify before using it
(CounterStrikeSharp ADR-0006).

## Layout

```
snapshots/<SourceRevision>/build.json     {"patchVersion": "1.42.0.1"}, the human label for the build
snapshots/<SourceRevision>/linux.json     the source of the Gamedata Snapshot a Linux server on that build boots on
snapshots/<SourceRevision>/windows.json   the same for Windows (optional; may lag Linux)
publisher/publish.py                      builds and signs the feed
publisher/snapshots.py                    this layout (OSes, builds in SourceRevision order, newest snapshot per OS)
publisher/fixtures/source/                a tiny snapshots/ tree, and fixtures/feed/ its published feed, which the
                                          fork's native tests verify (cross-implementation check)
tools/upstream_intake.py                  proposes upstream's gamedata.json changes as a pull request
tools/pull_request.py                     commits a proposal to a branch and opens its pull request
tools/per_build.py                        CI per build: proposes a snapshot for each newly archived CS2 build
tools/systemd/                            the user timer and service that run it on the laptop
reports/<SourceRevision>/release.linux.txt  CI's boot record of the build (not published)
.github/workflows/publish.yml             lint, test and dry run on PRs; publish on merge to main
```

`SourceRevision` is the `SourceRevision=` line of the build's `game/csgo/steam.inf`. A snapshot is a complete
`gamedata.json` in today's shape (top-level entries with `signatures`, `offsets`, `vtable`) plus the optional
`disabledEngineFeatures` list. It is never a delta. The files here are the editable sources; what a merge publishes
from them is immutable (see What a merge publishes).

The first snapshot, `snapshots/11268945` (1.42.0.1), is the fork's bundled `gamedata.json` as of spec C ticket 08,
identical for both OSes (each OS reads its own keys from it).

The fork's bundled `gamedata.json` is generated from here (`eng/gamedata/bundle.py` in the fork): each OS's release
package carries that OS's newest snapshot plus a top-level `"sourceRevision"` stamp, and the release embeds the last
published `seq` as its floor (after verifying the published index's signature). Never put the stamp in a snapshot (the publisher refuses it). The fork's CI fails when
its committed copy (the Linux one) differs from the newest Linux snapshot here, so a merge that changes it needs a
matching fork commit before the fork's next CI run.

## Edit a snapshot

1. Edit the source snapshot `snapshots/<SourceRevision>/<os>.json` for the build you are fixing. For a new build,
   copy the previous build's directory to the new `SourceRevision` and set its `build.json` `patchVersion`. The
   snapshot servers already have stays as it is: the merge publishes your edit as a new immutable snapshot.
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

## New-build event

The contract between the CS2 build archiver (owned by `~/dev/cs2-0downtime-mod-stack-poc`, ticket
`build-archive/01`) and CI per build. The archive layout is `~/dev/cs2-builds/README.md`.

When the archiver has put every file of a new build in place under `~/dev/cs2-builds/<build-id>/` (`linux/` with
`libserver.so`, `libengine2.so`, `libtier0.so`, `steam.inf`, `manifest.txt`; `windows/` once archived), it writes
the marker `~/dev/cs2-builds/<build-id>/archived.json` **last and atomically** (write a temp file in that directory,
then rename). The marker's existence is the event; nothing reads a build directory without one.

```json
{
  "build_id": "1.42.0.1",
  "patch_version": "1.42.0.1",
  "source_revision": "11268945",
  "server_version": "2000950",
  "steam_build_id": "20871234",
  "archived_at": "2026-11-23T15:00:00Z"
}
```

- Required: `build_id` (= the directory name: PatchVersion, letter suffix when two builds share one),
  `patch_version` and `source_revision` (digits), both from the build's `steam.inf`. Optional: `server_version`,
  `steam_build_id` (the appmanifest `buildid`; the PoC harness's `build-id` command prints it as `build_id`, renamed
  here because `build_id` means the archive directory), `archived_at` (UTC, ISO 8601).
- Paths are fixed by the layout, relative to the marker: `linux/`, `linux/steam.inf`, `windows/`.
- The marker is never rewritten. A build archived without a marker (all builds before the archiver) is never picked up.
- Delivery: CI scans `~/dev/cs2-builds/*/archived.json` every 15 minutes (user timer), so a sleeping laptop or a
  stopped CI only delays a build. Optionally, right after writing the marker, the archiver may run
  `systemctl --user start --no-block cssharp-ci-per-build.service` to start the scan at once; it must not wait for
  it or depend on it.

## CI per build

`tools/per_build.py` turns each new-build event into a pull request here; the pull request is the notification and
a human merges it (nothing is auto-merged). Per build not yet in `main` and without a `ci/build-<SourceRevision>`
branch, oldest first:

1. `snapshots/<SourceRevision>/` = the newest older snapshot, byte for byte, with the build's `patchVersion`: the
   Gamedata the feed's carry-forward gives servers on the new build today.
2. Its `linux.json` is regenerated by the fork's `gamedata-generator carry-forward --from <previous patchVersion>
   --to <build_id>` (spec B) against both builds in the archive: every Slot Binding moved to where its window matches
   exactly once on the new build. Entries it cannot carry unambiguously (exit 4, "held") stay as they were and are
   listed in the pull request as flagged for a human; on any other failure the byte copy stays and the failure is
   listed. `windows.json` stays a byte copy (no Windows binaries archived).
3. The CI server install (`~/.cache/cssharp-ci/server`) is updated to the build with the PoC harness
   (`cs2-harness install`; Steam serves only the newest build) unless it is on it already. If it is still not on the
   build, nothing boots and the result is "steam auth denied" / "steam login failed" (Steam refused the harness's
   keyring login; steamcmd's content_log tail is in the run dir's `server-install.log`) or "boot failure".
4. The fork release checkout, then the fork `main` checkout, boot it headless on the feed's current Gamedata (the
   previous build's snapshot, unchanged) with each fork's `eng/e2e/run.sh`, which collects the Resolution Report and
   runs the native xUnit suite (the Native Tests plugin). Each boot record, the Resolution Report with the build label
   replaced by `<build>` plus the failed tests, goes to `reports/<SourceRevision>/{release,main}.linux.txt`.
   When `main` has Proxy Mode (spec D: `eng/e2e/cases/coexistence.sh`), it also boots:
   - in Proxy Mode without Metamod (`run.sh --gameinfo proxy`), the same boot record:
     `reports/<SourceRevision>/proxy.linux.txt`;
   - the job `proxy-metamod`: `coexistence.sh`'s first-party rows, Plugin Mode and Proxy Mode under Metamod with the
     fork's fixture Metamod plugin (boot, map change, `MetaFactory`, `meta unload`, shutdown): pass or fail;
   - the job `third-party`: `coexistence.sh` with CS2Fixes and MultiAddonManager, the releases pinned by sha256 in
     `main`'s `eng/e2e/mm-addons.txt` (fetched by its `eng/e2e/fetch-mm-addons.sh` into the run directory), in Plugin
     Mode (the reference) and Proxy Mode under Metamod (boot, map change, `MetaFactory("MultiAddonManager003")`,
     `meta unload` of CS2Fixes and of the Bootstrap, shutdown). Pass; fail when only the Proxy Mode row fails;
     **inconclusive** when they fail in Plugin Mode too (they lag game updates) or cannot be fetched. It runs
     third-party binaries, so only with `CSS_CI_THIRD_PARTY=1` (set in the systemd unit); otherwise "not run".
5. All of it is committed to `ci/build-<SourceRevision>` (the commit message is the pull request) and the pull
   request is opened with `tools/pull_request.py`: title, a result table (fork version, boot status, test counts per
   boot), a job table (each job's pass, fail, inconclusive or not run, and why; failed checks below it), the generator's moved, flagged and warned Slot Bindings, the diff of each boot record against the previous
   build's, failed tests and, when a boot failed, the last log lines. Labels:
   - `no change`: every boot succeeded with records equal to the previous build's, no job failed (inconclusive and
     not run do not count), and the generator moved nothing;
   - `gamedata`: the release fails (the boot did not get through, an Engine Feature is disabled, or a native test
     failed), whatever `main` does;
   - `code regression`: only `main` fails (in Plugin Mode, in Proxy Mode or a job), on the same Gamedata the release
     passes on: fix the fork, not the snapshot.

   Without a git remote it stops after the commit; the payload is also in the run directory as `pr.json` (branch,
   title, body, labels).

A boot, test or generator failure never stops the job: it is the pull request's content. Only a job error
(unreadable marker, no older snapshot) skips the build, and the next scan retries it.

shortcut: the server boots on the snapshot installed as its bundled `gamedata.json` (feed off), not by fetching the
published feed (a fresh server has no cache to carry forward from), until ticket 09 publishes a feed: then boot with
the feed on.

shortcut: two builds archived before the first pull request merges both carry forward from `main`, until
back-to-back builds happen often enough to stack proposals on the open pull request's branch.

### Runbook (laptop; owner: Markus)

Setup, once:

```
# the fork at its latest release, with the native submodules the e2e harness builds
git -C ~/dev/other/CounterStrikeSharp worktree add ~/.cache/cssharp-ci/fork <latest release tag>
git -C ~/.cache/cssharp-ci/fork submodule update --init --recursive libraries/{DynoHook,Protobufs,asmjit,dyncall,funchook,metamod-source,spdlog}
# the fork at main (for now the integration branch hardening/spec-d: the first with Proxy Mode), same submodules, and
# its generator
git -C ~/dev/other/CounterStrikeSharp worktree add --detach ~/.cache/cssharp-ci/main hardening/spec-d
git -C ~/.cache/cssharp-ci/main submodule update --init --recursive libraries/{DynoHook,Protobufs,asmjit,dyncall,funchook,metamod-source,spdlog}
cmake -S ~/.cache/cssharp-ci/main/tests/native -B ~/.cache/cssharp-ci/main/build-tests
cmake --build ~/.cache/cssharp-ci/main/build-tests --target gamedata-generator
# a server install the job may update (reflink seed from the e2e server, then steamcmd logged in with a Steam
# account that holds CS2, Steam Guard off, from gnome-keyring: secret-tool store --label=... service
# cssharp-ci-steam-user, and service cssharp-ci-steam-pass; anonymous Steam is denied CS2's content depot)
~/dev/cs2-0downtime-mod-stack-poc/harness/cs2-harness install --install-dir ~/.cache/cssharp-ci/server --seed ~/.cache/cs2-14201
systemctl --user link ~/dev/markus-wa/cssharp-gamedata/tools/systemd/cssharp-ci-per-build.{service,timer}
```

After each fork release: `git -C ~/.cache/cssharp-ci/fork checkout <new tag>` and `submodule update --init --recursive` as above.
To move `main` on: `git -C ~/.cache/cssharp-ci/main checkout --detach <branch>`, then the submodule update and the
generator build as above. The job never moves either checkout; the result table names what each booted.

- Start: `systemctl --user enable --now cssharp-ci-per-build.timer`
- Stop: `systemctl --user disable --now cssharp-ci-per-build.timer` (a running scan finishes; `systemctl --user stop
  cssharp-ci-per-build.service` kills it)
- Run now: `systemctl --user start cssharp-ci-per-build.service`, or in a shell
  `python3 tools/per_build.py run ~/dev/cs2-builds/<build-id>` (one build) or `... scan`
- Re-run a build: delete its proposal (`git branch -D ci/build-<SourceRevision>`, and close the pull request and
  delete the remote branch once there is a remote), then run it again
- Logs: `journalctl --user -u cssharp-ci-per-build`; each build's run directory
  `~/.cache/cssharp-ci/runs/<SourceRevision>-<time>/` holds the event, `pr.json`, the e2e output and logs
- Settings: environment variables in `tools/per_build.py`'s header (`systemctl --user edit
  cssharp-ci-per-build.service` to set them). Server runs share the e2e harness's lock with other e2e runs.
- The job commits with this repo's git identity and signing settings; a signing key that needs a pinentry makes the
  timer's commit fail (visible in the journal).

Tests: `python3 -m unittest discover -s tools` (boots and generator are faked). The dry runs run the real generator
and boot a real server (that checkout as both release and `main`): the archived pair 1.41.9.7 -> 1.42.0.1, and
1.42.0.1 run twice on the seed, whose second run must be labelled `no change` (with a Proxy Mode checkout also the
proxy boot and the job `proxy-metamod`; never `third-party`: `CSS_CI_THIRD_PARTY` is not read there and the job
drops `CSS_E2E_MM_ADDONS` from the e2e harness's environment); they are skipped unless
`CSS_CI_DRY_RUN_FORK=<fork checkout with build-tests/gamedata-generator built>` is set and the archive and the
1.42.0.1 server (`~/.cache/cs2-14201`) exist. The 1.41.9.7 snapshot
`tools/fixtures/11228971.linux.json` is the fork generator's `carry-forward --from 1.42.0.1 --to 1.41.9.7` of the
seed; carrying it forward again gives the seed byte for byte.

## What a merge publishes

On a merge to `main`, the `publish` job runs in the protected `gamedata-feed` environment (after a required
reviewer approves it) and:

1. fetches the last published `index.json` and `index.json.sig` from the feed, verifies the signature against the
   production keys (`TRUSTED_KEYS` in `publisher/publish.py`) before reading anything from the index, and sets `seq` to
   its `seq` + 1 (1 for the very first publish, when the feed answers 404). A missing or invalid signature, a redirect
   or any other fetch failure stops the publish, because a lower `seq` is rejected by every server as a rollback; a
   `seq` of 2^63 or more is never produced;
2. builds `index.json` from every snapshot here: per `SourceRevision` its `patchVersion` and per OS
   `{file, size, sha256}`, plus `seq` and `issued_at` (the merge commit's time, so a re-run gives the same bytes);
3. signs it with the CI key (secret `GAMEDATA_SIGNING_KEY` of the environment): `index.json.sig` = 8-byte key id (first 8 bytes of sha256 of the public key) + Ed25519 signature over
   `"cssharp-gamedata-index-v1\0"` + the index bytes;
4. hands the feed to the `deploy` job, which deploys `index.json`, `index.json.sig` and each snapshot to GitHub Pages as `snapshots/<SourceRevision>/<os>.<hash>.json`, `<hash>`
   being the first 16 hex digits of its sha256 (the index's `file`). A published snapshot is immutable: an edited
   source publishes under a new name, so a server or CDN never meets two contents under one name.

Servers boot on it from their next restart.

Pull requests run a dry run instead: built and signed with the public test key `publisher/test-key.pem` (key id
`de4a068ed7d94def`), nothing deployed.

### Hosting

The feed is at **`http://cssharp-gamedata.saiko.tech`** (`index.json`, `index.json.sig`, `snapshots/...`): GitHub
Pages of this repo, deployed by the workflow, on a custom domain with "Enforce HTTPS" off. Plain HTTP is deliberate:
servers verify signatures and hashes, not the transport (ADR-0006), and the core's HTTP client follows no redirect.
The URL is written once, as `FEED_URL` in `.github/workflows/publish.yml`. The custom domain is a repo setting: a
workflow-deployed Pages site ignores a `CNAME` file, so the feed has none.

Pages limits that matter: a 1 GB site and a soft 100 GB/month of bandwidth (a snapshot is ~35 KB, fetched once
per server and build); responses carry `Cache-Control: max-age=600`, so a publish reaches a fetching server within
10 minutes (the publisher's own fetch bypasses that cache).

The production keys (raw Ed25519 public keys, as `GamedataFeedPublicKeys` takes them):

| Key | Public key | Key id | Held |
| --- | --- | --- | --- |
| CI signing key | `851950cec60f9bfd5b2e15479445c93b945bb7e7d8399997ad9997ce85a38441` | `46e04bbbeb56f109` | secret `GAMEDATA_SIGNING_KEY`, environment `gamedata-feed` |
| Offline backup key | `0f09375d59bf952e7b2954a0cf4243a8f95e017e8e863f4b6a44045ce196539c` | `45bd7b4152d72541` | Markus, age-encrypted on offline media |

### Operator setup (done 2026-12-04, kept as the record)

1. [x] Make the repo public (Pages needs a public repo on the free plan):
   `gh repo edit markus-wa/cssharp-gamedata --visibility public --accept-visibility-change-consequences`
2. [x] Enable Pages, deployed by workflow:
   `gh api -X POST repos/markus-wa/cssharp-gamedata/pages -f build_type=workflow`
3. [x] Set the custom domain, before the DNS record so nobody else can claim it:
   `gh api -X PUT repos/markus-wa/cssharp-gamedata/pages -f cname=cssharp-gamedata.saiko.tech`.
   "Enforce HTTPS" is off by default for a new domain; while the certificate is pending, passing
   `-F https_enforced=false` fails ("The certificate has not finished being issued"). Check it stays off:
   `gh api repos/markus-wa/cssharp-gamedata/pages --jq .https_enforced` (`false`; else
   `gh api -X PUT repos/markus-wa/cssharp-gamedata/pages -F https_enforced=false`).
4. [x] Cloudflare DNS for `saiko.tech`: `CNAME cssharp-gamedata → markus-wa.github.io`, proxy status DNS only (grey
   cloud), so Cloudflare neither redirects to HTTPS nor caches.
5. [x] Required reviewers on the signing environment:
   `gh api -X PUT repos/markus-wa/cssharp-gamedata/environments/gamedata-feed --input - <<<'{"reviewers":[{"type":"User","id":5138316}],"prevent_self_review":false}'`
   (`prevent_self_review` stays false: the merger approves their own publish).
6. [x] The CI key as the environment's secret (generated offline, never committed):
   `gh secret set GAMEDATA_SIGNING_KEY --env gamedata-feed --repo markus-wa/cssharp-gamedata < ci-key.pem`
7. [ ] The first merge after this setup publishes `seq` 1 (the site answers 404 until then); approve its `publish`
   job, then check the live feed (spike checks of ticket 02):

```
base=http://cssharp-gamedata.saiko.tech
# served over plain HTTP, no redirect: expect "200 " (empty redirect URL)
curl -sS -o /dev/null -w '%{http_code} %{redirect_url}\n' $base/index.json
# ETag, and If-None-Match answers 304
etag=$(curl -sS -o /dev/null -D - $base/index.json | tr -d '\r' | awk 'tolower($1) == "etag:" {print $2}')
curl -sS -o /dev/null -w '%{http_code}\n' -H "If-None-Match: $etag" $base/index.json   # expect 304
# JSON, signature and a snapshot byte-identical to what the workflow deployed
run=$(gh run list --repo markus-wa/cssharp-gamedata --workflow publish.yml --branch main --status success -L 1 --json databaseId --jq '.[0].databaseId')
dir=$(mktemp -d) && gh run download $run --repo markus-wa/cssharp-gamedata -n github-pages -D $dir && mkdir $dir/site && tar -xf $dir/artifact.tar -C $dir/site
curl -sS $base/index.json | cmp - $dir/site/index.json && curl -sS $base/index.json.sig | cmp - $dir/site/index.json.sig && echo identical
file=$(python3 -c 'import json, sys; print(json.load(sys.stdin)["builds"]["11268945"]["linux"]["file"])' <$dir/site/index.json)
curl -sS $base/$file | cmp - $dir/site/$file && echo snapshot identical
# signed by a production key: prints the live seq
curl -sS -o $dir/index.json $base/index.json && curl -sS -o $dir/index.json.sig $base/index.json.sig
(cd publisher && python3 -c 'import pathlib, sys, publish; d = pathlib.Path(sys.argv[1]); print(publish.verified_seq((d / "index.json").read_bytes(), (d / "index.json.sig").read_bytes(), publish.TRUSTED_KEYS))' $dir)
```

### Key rotation

The core trusts only the keys compiled into its release (or an operator's `GamedataFeedPublicKeys`), so rotating
means shipping a release. A server on an older release keeps booting on its cache and bundled file once the feed is
signed by a key it does not know; it gets new Gamedata again after its update.

Rotate the CI key (routine, or after it leaked):

1. Generate the new key offline: `openssl genpkey -algorithm ed25519 -out ci-new.pem`, and read its public key and
   key id: `python3 publisher/publish.py pubkey ci-new.pem`.
2. Ship a fork release whose compiled key list is the new CI key plus the backup key (leaked: without the old key).
3. Here, by pull request: add the new public key to `TRUSTED_KEYS` in `publisher/publish.py` and the table above.
   Keep the old key for now: it signed the live index, which the next publish must verify.
4. Switch the secret: `gh secret set GAMEDATA_SIGNING_KEY --env gamedata-feed --repo markus-wa/cssharp-gamedata < ci-new.pem`,
   then delete `ci-new.pem`.
5. The next merge (or a re-run of the last publish) publishes signed by the new key, at the next `seq`.
6. By pull request: remove the old key from `TRUSTED_KEYS` and the table.

If the CI key leaked and the release of step 2 is not out yet, switch the secret to the backup key (every release
already trusts it) and publish, so servers stop needing the leaked key; the backup key is then online, so replace it
too: the release of step 2 lists a new CI key and a new backup key, and the next publish after it signs with the new
CI key. Rotate the backup key the same way, without step 4.

## Publisher

```
python3 publisher/publish.py publish --key KEY.pem [--previous INDEX] [--issued-at TIME] --out DIR [ROOT]   # reads INDEX.sig too
python3 publisher/publish.py publish ... --previous INDEX --trust-key PUBKEY   # test feeds: verify INDEX.sig against PUBKEY instead of the production keys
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

`publisher/fixtures/feed` is the publisher's output for `publisher/fixtures/source`, checked file set and bytes by its
tests. The fork keeps a copy of `feed/` at `tests/native/fixtures/gamedata-feed`, which its native verifier must
accept (and reject when mutated); the fork's `eng/gamedata/bundle.py check` fails its CI while that copy differs from
`publisher/fixtures/feed`. After a change to the publisher's output, regenerate and copy it over, then run the fork's
native tests:

```
rm -r publisher/fixtures/feed
python3 publisher/publish.py publish --key publisher/test-key.pem --issued-at 2026-11-27T00:00:00Z \
    --out publisher/fixtures/feed publisher/fixtures/source
rm -r <fork>/tests/native/fixtures/gamedata-feed && mkdir <fork>/tests/native/fixtures/gamedata-feed
cp -r publisher/fixtures/feed/. <fork>/tests/native/fixtures/gamedata-feed/
```
