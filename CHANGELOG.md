# Changelog

All notable changes to Phonos are recorded here. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and the project uses
[Semantic Versioning](https://semver.org/spec/v2.0.0.html).

Each released version matches a `vX.Y.Z` tag and a GitHub release. Cut a release
with the **Release prep** workflow (`.github/workflows/release-prep.yml`): it
bumps the version, moves the entries below from _Unreleased_ into the new
version, and opens a pull request. Merging that pull request publishes the
release.

## [Unreleased]

### Added
- Release tooling: `scripts/release-version.sh` keeps `phonos_app/version.py` and
  `pyproject.toml` in step, CI checks they agree, and a **Release prep** workflow
  cuts a release through a pull request.

## [1.5.0]

- Baseline for the changelog. Earlier history is in the Git log and in the
  GitHub releases.

[Unreleased]: https://github.com/mxsp/phonos/compare/v1.5.0...HEAD
[1.5.0]: https://github.com/mxsp/phonos/releases/tag/v1.5.0
