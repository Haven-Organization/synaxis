# Maintaining Synaxis

Synaxis is stock Synapse plus a small set of patches. This document describes
how those patches are tracked and how new upstream releases are merged.

## Layout

- `develop` contains the complete upstream Synapse history, with the Synaxis
  commits on top. Upstream commits keep their original authors.
- Upstream is the `upstream` remote, `https://github.com/element-hq/synapse.git`.
  Synaxis follows upstream release tags (`v1.x.y`), not `develop`.
- `.synaxis/UPSTREAM_BASE` records the last unmodified upstream release that
  was merged (tag and commit). It is the reference point for everything below.

Files that exist only in Synaxis: `README.md`, `SYNAXIS.md`, `.synaxis/`,
`tests/synaxis/`, `scripts-dev/synaxis-sync-upstream.sh`,
`scripts-dev/synaxis-check.sh`, `scripts-dev/synaxis_untested.py`,
`scripts-dev/synaxis-aur.sh`,
`packaging/`, `.github/workflows/synaxis-release.yml`,
`.github/workflows/synaxis-aur-git.yml`,
`.github/workflows/synaxis-aur-release.yml`, and a block at the end of `.gitignore`.

`.github/dependabot.yml` is deleted in Synaxis. Dependency updates arrive
through upstream release merges, so the fork does not take separate Dependabot
pull requests. If upstream changes that file, the merge reports a
modify/delete conflict; resolve it by keeping the file deleted
(`git rm .github/dependabot.yml`).

Synaxis is AGPL only. `LICENSE-COMMERCIAL` is deleted and the license fields in
`pyproject.toml`, `docker/Dockerfile` and `debian/copyright` name only
`AGPL-3.0-or-later`. If an upstream merge touches those lines or restores the
file, keep the AGPL-only version. Copyright and license headers inside source
files are upstream's and are left as they are.

## Versioning

A Synaxis version has our own number first and the upstream release after a
`+`: `0.1.0+synapse.1.166.0` is Synaxis 0.1.0 based on Synapse 1.166.0.

- Our number lives in `synapse/util/synaxis_version.py` (`SYNAXIS_VERSION`).
  The upstream part is read from the installed package at run time.
- Bump the minor number for a new feature and the patch number for fixes. An
  upstream merge with nothing else changed is a patch release too, so no two
  releases differ only after the `+`.
- Tag each release `synaxis-v<full version>`, for example
  `synaxis-v0.1.0+synapse.1.166.0`. The `synaxis-` prefix keeps our tags apart
  from upstream's `v1.x.y` tags, which this repository also carries.
- Packages use the full version as is (`+` is allowed in Arch `pkgver`, and
  `vercmp` orders our number first, the upstream version second).

## Releasing

1. Run `scripts-dev/synaxis-check.sh -j8` and the full test suite; both must
   pass (see "Tests for the Synaxis changes").
2. Bump `SYNAXIS_VERSION` (see "Versioning"), the version named in
   `README.md`, and `_synaxisver` / `_synapsever` in `packaging/arch/PKGBUILD`
   (reset `pkgrel` to 1). The package build fails if they disagree with the
   code.
3. Write the release notes as `.synaxis/release-notes/<full version>.md`,
   starting with a link to the changelog of the Synapse version it is based
   on, at its tag (`https://github.com/element-hq/synapse/blob/v<version>/CHANGES.md`;
   Synapse's GitHub releases only link to that file),
   commit, and push `develop` (not the tag yet).
4. Prove the build before tagging it. Build the package from that commit
   with its `check()` (the full test suite), then:
   1. Install it on a test instance that serves at least two server names,
      start it, and check that it starts with no errors in its logs.
   2. In a private room with a user of each name, send messages both ways
      and check that both users see them all, each event is stored once and
      signed by its sender's name, and the multi-domain self-check passes.
   3. Stop the test instance, install the same package in production, and
      watch its health for longer than on the test instance.

   Only when all of that is clean, tag and push the tag:

   ```sh
   git tag -a 'synaxis-v<full version>' -m 'Synaxis <version>, based on Synapse <version>'
   git push origin 'refs/tags/synaxis-v<full version>'
   ```
5. The `Synaxis release` workflow builds the Arch package from the tag,
   creates a draft release with the notes, and attaches the package and
   `SHA256SUMS`. Review the draft on GitHub and publish it.
6. Publishing the release starts the `Synaxis AUR release` workflow, which
   pushes `synaxis` and `synaxis-bin` to the AUR. It takes the packaging from
   `develop` (so step 2 must be on `develop`), and fills in `synaxis-bin`'s
   version, release pkgrel, Python version and checksum from the release's own
   files.
   To push them again for an existing release, run it by hand with the tag.

`synaxis-git` needs nothing: the `Synaxis AUR git` workflow pushes it with a
new pkgver on every push to `develop`, using the `AUR_SSH_PRIVATE_KEY` secret.
The three PKGBUILDs are in `packaging/arch`, `packaging/arch-bin` and
`packaging/arch-git`; dependency and file changes go into all three.

To rebuild the files of an existing tag, run the workflow by hand from the
Actions tab and give the tag; the packaging files then come from the branch
it runs from. To build the package locally:
`cd packaging/arch && makepkg -s` (from the published tag) or
`SYNAXIS_REPO=file://$PWD/../.. makepkg -s` (from a tag in this clone).

## Seeing what Synaxis changes

```sh
scripts-dev/synaxis-sync-upstream.sh --status
```

This prints the upstream base and a diffstat of every file that differs from
stock Synapse at that base. For the full diff:

```sh
base=$(sed -n 's/^commit: //p' .synaxis/UPSTREAM_BASE)
git diff $base HEAD
```

Current patches and the files they touch:

| Patch | Files |
| --- | --- |
| HTTP Range requests for local media | `synapse/media/_base.py`, `synapse/media/media_storage.py` |
| Legacy media endpoints fetch over federation | `synapse/rest/media/download_resource.py`, `synapse/rest/media/thumbnail_resource.py` |
| Remote media fallback through another homeserver | `synapse/config/repository.py`, `synapse/media/media_repository.py` |
| Per-user upload size overrides | `synapse/storage/schema/main/delta/95/50_synaxis_upload_size_override.sql`, `synapse/storage/databases/main/upload_size_override.py`, `synapse/storage/databases/main/__init__.py`, `synapse/app/generic_worker.py`, `synapse/rest/admin/upload_size_override.py`, `synapse/rest/admin/__init__.py`, `synapse/config/repository.py`, `synapse/app/_base.py`, `synapse/rest/media/upload_resource.py`, `synapse/rest/media/config_resource.py`, `synapse/rest/client/media.py` |
| Per-user download size overrides | `synapse/storage/schema/main/delta/95/51_synaxis_download_size_override.sql`, `synapse/storage/databases/main/download_size_override.py`, `synapse/storage/databases/main/__init__.py`, `synapse/app/generic_worker.py`, `synapse/rest/admin/download_size_override.py`, `synapse/rest/admin/__init__.py`, `synapse/config/repository.py`, `synapse/media/media_repository.py`, `synapse/media/thumbnailer.py`, `synapse/rest/client/media.py`, `synapse/rest/media/download_resource.py`, `synapse/rest/media/thumbnail_resource.py` |
| Several server names from one deployment | see `MULTI_DOMAIN.md` |
| Reported name and version | `synapse/util/synaxis_version.py`, `synapse/federation/transport/server/federation.py` |
| No startup state resync for rooms with no local users | `synapse/handlers/federation.py` (tested in `tests/handlers/test_federation.py`) |
| Joins after an out-of-band invite reach the room's servers | `synapse/storage/controllers/state.py` |
| Read receipts sent while a room was partial-state are synced | `synapse/handlers/sync.py` |
| Media deduplication | `synapse/media/synaxis_dedup.py`, `synapse/media/media_repository.py`, `synapse/config/repository.py`, `synapse/rest/admin/synaxis_media_dedup.py`, `synapse/rest/admin/media.py` |

Every patch is tested in `tests/synaxis/` (see "Tests for the Synaxis
changes").

## Tests for the Synaxis changes

Every Synaxis change has tests, and they all live in `tests/synaxis/`, which
upstream never touches, so a merge cannot drop or rewrite them:

| Module | Covers |
| --- | --- |
| `test_multi_domain.py` | Several server names from one deployment, every separation switch |
| `test_multi_domain_federation.py` | Multi-domain: federation in and out, rooms, visibility, signing keys |
| `test_multi_domain_clients.py` | Multi-domain: sync, accounts, email, bridges, notices, media, statistics |
| `test_multi_domain_config.py` | Multi-domain: configuration checks, key generation, bridge registrations |
| `test_media_range.py` | HTTP Range requests for local media |
| `test_remote_media.py` | Legacy media endpoints over federation, remote media fallback |
| `test_upload_size_override.py` | Per-user upload size overrides |
| `test_download_size_override.py` | Per-user download size overrides |
| `test_version.py` | Reported name and version |
| `test_partial_state_resync.py` | No startup state resync for rooms with no local users |
| `test_state_group_lookup.py` | Joins after an out-of-band invite reach the room's servers |
| `test_sync_partial_state_receipts.py` | Read receipts sent while a room was partial-state are synced |
| `test_media_dedup.py` | Media deduplication |

The only Synaxis test changes outside that directory are to upstream tests
whose behaviour Synaxis changed (`tests/media/test_media_storage.py`), and the
test helpers in `tests/utils.py` and `tests/unittest.py`.

Run them all with:

```sh
scripts-dev/synaxis-check.sh -j8
```

The script fails if a test fails or if one of the modules above is missing.
Run it after every upstream merge and before every release.

To check that the tests still reach every Synaxis change:

```sh
scripts-dev/synaxis-check.sh --coverage
```

This runs the same tests under `coverage` (one process, so a few minutes)
and finds every line Synaxis adds or changes relative to
`.synaxis/UPSTREAM_BASE` that no test executed. It fails if any of them is
not in `.synaxis/untested-baseline`, the short list of lines accepted as
untested (defensive error branches, fallbacks that cannot be reached, and a
PostgreSQL-only line, as the tests run on SQLite). Lines are matched by file
and text, so code moving in a merge does not trip it.

A new entry after a merge usually means upstream moved or replaced the code
around a Synaxis change, so the tests no longer reach it: check that the
change still works there and fix the tests or the code. A new Synaxis change
should come with tests that keep it off the list. Only when a line really
cannot be tested, accept the current list with
`scripts-dev/synaxis-check.sh --coverage --update-baseline` and commit the
baseline. The full list with line numbers is written to
`.git/synaxis-check/untested.txt`. Set `PYTHON` to the venv's interpreter if
`python` is not it.

When adding a Synaxis change, add its tests to `tests/synaxis/` (a new
module goes into `EXPECTED_MODULES` in the script and into the table above).

### Database changes

Synaxis's database changes are deltas in
`synapse/storage/schema/main/delta/95/`. The size overrides add two tables:

- `upload_size_override`, by `50_synaxis_upload_size_override.sql`
- `download_size_override`, by `51_synaxis_download_size_override.sql`

Stock Synapse ignores the tables, so rolling back to stock Synapse of the same
version stays safe.

Multi-domain support also changes one table: `95/52_synaxis_user_threepids_per_name`
makes an email address or phone number unique per account instead of across
the deployment (MULTI_DOMAIN.md, "Migration", says how to undo it).

Put a new Synaxis delta in the directory of the current `SCHEMA_VERSION`
(`synapse/storage/schema/__init__.py`). Synapse runs the deltas of the
version a database is at and of every later version, so a delta added to an
older directory never runs on a database that has already moved past it.

A new database is built from the newest snapshot in
`synapse/storage/schema/main/full_schemas/` plus the deltas after it, so a
Synaxis delta in a directory at or below that snapshot would be skipped. When
an upstream merge adds a snapshot at or above 95, copy the Synaxis deltas into
the first delta directory after the snapshot under new file names. They use
`IF NOT EXISTS` or rebuild the table, so running them twice is harmless.

Keep this table and the list in `README.md` up to date whenever a patch is
added, changed or dropped.

## Merging a new upstream release

Start from a clean working tree, then:

```sh
scripts-dev/synaxis-sync-upstream.sh v1.162.0
```

The script:

1. Fetches the tag from upstream.
2. Compares **stock Synapse at the recorded base** with **stock Synapse at the
   new tag**. That is the true set of upstream changes since the last merge.
3. Compares the recorded base with `develop` to get the Synaxis changes, and lists
   the files changed by both sides.
4. Merges the new tag into the working tree using the recorded base as the
   merge base, updates `.synaxis/UPSTREAM_BASE`, and leaves the merge
   uncommitted for review.

The file lists are written to `.git/synaxis-sync/` (`upstream-changes`,
`synaxis-changes`, `overlap`).

### Rules for resolving the merge

- Keep the Synaxis patches. An upstream change to the same file is merged with
  ours, not chosen over it.
- If upstream has implemented the same feature itself, prefer the upstream
  implementation and drop ours, unless ours still does something we need that
  theirs does not. Check for this even when the merge is clean: upstream may
  add the feature in different files, which produces no conflict. Search the
  upstream delta for it, for example:

  ```sh
  git diff <base> <new-tag> -- synapse/media synapse/rest/media | grep -n -i -E 'range|use_federation'
  ```

- For every file in `overlap`, look at both sides before accepting the result:

  ```sh
  git diff <base> <new-tag> -- <path>   # what upstream changed
  git diff <base> HEAD -- <path>        # what Synaxis changed
  ```

  A clean automatic merge can still drop or break a Synaxis line that sits next
  to an upstream change, so read the merged file, not only the conflict hunks.

### Before committing

- Search the tree for leftover conflict markers.
- Refresh the test venv, which also rebuilds the Rust module:
  `uv pip install --python <venv>/bin/python -e '.[test]' beautifulsoup4 lxml`.
  Without `beautifulsoup4` and `lxml` the URL preview tests are skipped,
  but the package's `check()` runs them.
- Check upstream's new code for things that assume one server name: outbound
  federation requests made for a user (wrap them in `federation_origin()`),
  signing with `hs.signing_key`, comparisons with `hs.hostname`, and new
  config read from the primary only. A text merge cannot catch these:

  ```sh
  git diff <base> <new-tag> -- synapse | grep '^+' | \
      grep -n -E 'hostname|server_name|is_mine|signing_key|federation_client|send_direct_request'
  ```

- Run the Synaxis tests, then the full suite:

  ```sh
  scripts-dev/synaxis-check.sh -j8
  scripts-dev/synaxis-check.sh --coverage
  python -m twisted.trial -j8 tests
  ```

  `--coverage` fails if a Synaxis line is no longer reached by any test.

- Check whether `synapse/storage/schema/main/full_schemas/` gained a snapshot
  (see "Database changes").

- If a patch was dropped or changed, update `README.md` and the table above,
  and change the base version named in `README.md`.
- Bump `SYNAXIS_VERSION` (see "Versioning") and the version named in `README.md`.
- Commit the merge. The commit message is prepared as `Merge Synapse <tag>`.

To abandon a merge in progress: `git merge --abort`.

## Credentials

Never commit deployment files. `homeserver.yaml`, signing keys, log configs,
`.env` files, database dumps and similar are ignored by `.gitignore`; the
access token used by `remote_media_fetch_fallback` lives only in
`homeserver.yaml`.
