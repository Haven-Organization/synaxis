# Maintaining Synaxis

Synaxis is stock Synapse plus a small set of patches. This document describes
how those patches are tracked and how new upstream releases are merged.

## Layout

- `main` contains the complete upstream Synapse history, with the Synaxis
  commits on top. Upstream commits keep their original authors.
- Upstream is the `upstream` remote, `https://github.com/element-hq/synapse.git`.
  Synaxis follows upstream release tags (`v1.x.y`), not `develop`.
- `.synaxis/UPSTREAM_BASE` records the last unmodified upstream release that
  was merged (tag and commit). It is the reference point for everything below.

Files that exist only in Synaxis: `README.md`, `SYNAXIS.md`, `.synaxis/`,
`scripts-dev/synaxis-sync-upstream.sh`, `scripts-dev/synaxis-aur.sh`,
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

1. Bump `SYNAXIS_VERSION` (see "Versioning"), the version named in
   `README.md`, and `_synaxisver` / `_synapsever` in `packaging/arch/PKGBUILD`
   (reset `pkgrel` to 1). The package build fails if they disagree with the
   code.
2. Write the release notes as `.synaxis/release-notes/<full version>.md`.
3. Commit, then tag and push: `git tag -a 'synaxis-v<full version>' -m 'Synaxis <version>, based on Synapse <version>'`
   and `git push origin main 'refs/tags/synaxis-v<full version>'`.
4. The `Synaxis release` workflow builds the Arch package from the tag,
   creates a draft release with the notes, and attaches the package and
   `SHA256SUMS`. Review the draft on GitHub and publish it.
5. Publishing the release starts the `Synaxis AUR release` workflow, which
   pushes `synaxis` and `synaxis-bin` to the AUR. It takes the packaging from
   `main` (so step 1 must be on `main`), and fills in `synaxis-bin`'s version,
   release pkgrel, Python version and checksum from the release's own files.
   To push them again for an existing release, run it by hand with the tag.

`synaxis-git` needs nothing: the `Synaxis AUR git` workflow pushes it with a
new pkgver on every push to `main`, using the `AUR_SSH_PRIVATE_KEY` secret.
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

Tests for the first three are in `tests/media/test_base.py`,
`tests/media/test_media_storage.py` and `tests/rest/client/test_media.py`;
upload and download size overrides are tested in
`tests/rest/admin/test_upload_size_override.py` and
`tests/rest/admin/test_download_size_override.py`.

### Database changes

The size overrides add two tables, created by deltas in
`synapse/storage/schema/main/delta/95/`:

- `upload_size_override`, by `50_synaxis_upload_size_override.sql`
- `download_size_override`, by `51_synaxis_download_size_override.sql`

Stock Synapse ignores the tables, so rolling back to stock Synapse of the same
version stays safe.

A new database is built from the newest snapshot in
`synapse/storage/schema/main/full_schemas/` plus the deltas after it, so a
Synaxis delta in a directory at or below that snapshot would be skipped. When
an upstream merge adds a snapshot at or above 95, copy the Synaxis deltas into
the first delta directory after the snapshot under new file names. They use
`CREATE TABLE IF NOT EXISTS`, so running them twice is harmless.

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
3. Compares the recorded base with `main` to get the Synaxis changes, and lists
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
- Run the media tests:

  ```sh
  python -m twisted.trial tests.media tests.rest.client.test_media \
      tests.rest.admin.test_upload_size_override tests.rest.admin.test_download_size_override
  ```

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
