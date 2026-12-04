# Releasing Phonos

Phonos is versioned with [Semantic Versioning](https://semver.org/). Each
release is a `vX.Y.Z` Git tag and a GitHub release that carries a Linux binary
bundle (`phonos-linux-x64.tar.gz` + `SHA256SUMS.txt`) and a container image on
GHCR. Running servers discover new releases through the in-app updater (Server
Settings → Updates & Instance, backed by `phonos_app/helpers/updater.py`).

## The version lives in two files

- `phonos_app/version.py` — `APP_VERSION`, read by the app and the updater.
- `pyproject.toml` — `version`, the Python package version.

They must agree. CI fails a pull request if they drift, and the release pipeline
refuses to publish a mismatch. Use the helper rather than editing by hand:

```bash
scripts/release-version.sh get          # current version
scripts/release-version.sh check        # fail unless both files agree (valid semver)
scripts/release-version.sh set 1.6.0    # bump both in lockstep
```

## Cutting a release (normal path)

1. On the GitHub **Actions** tab, run **Release prep** and enter the new version
   (for example `1.6.0`, or `1.6.0-rc.1` for a prerelease).
2. It bumps the version, rolls `CHANGELOG.md` (moving the _Unreleased_ entries
   under the new version), and opens a **Release vX.Y.Z** pull request.
3. Review the changelog and merge the pull request.
4. Merging changes `phonos_app/version.py` on `main`, which triggers the
   **Release** workflow: it reruns CI, builds the binary bundle and the container
   image, and publishes the `vX.Y.Z` GitHub release. A version with a
   `-prerelease` suffix is published as a prerelease and does not move `latest`.

Keep an entry under `## [Unreleased]` in `CHANGELOG.md` as you merge changes, so
release prep has something to move.

## Cutting a release from a tag

Pushing a `vX.Y.Z` tag that matches `APP_VERSION` also triggers the Release
workflow. The tag must equal `v$APP_VERSION`, or the `plan` job fails.

## Workflows

- `.github/workflows/ci.yml` — tests, secret scan, version-consistency check,
  Docker build, and one real model-container prediction. Runs on pull requests,
  on pushes to `main`, and is reused by the release workflows.
- `.github/workflows/release-prep.yml` — `workflow_dispatch`; bumps the version
  and opens the release pull request.
- `.github/workflows/release.yml` — builds and publishes when `version.py`
  changes on `main` or a `v*` tag is pushed.
