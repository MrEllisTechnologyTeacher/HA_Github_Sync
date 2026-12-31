# Changelog

## [0.2.0] - unreleased

- Add opt-in local file watching and GitHub Actions signed push notifications.
- Keep manual commands, startup checks and configurable fallback syncs.

## [0.1.8] - unreleased

- Clear stale conflict reports after a successful sync with no changes.

## [0.1.7] - unreleased

- Accept status, validation, preview, export, import and sync requests over Supervisor stdin.
- Preserve the version module newline during release builds.

## [0.1.6] - unreleased

- Protect previews, retry unpublished commits, and stop on conflicting edits or removals.
- Recover interrupted imports and verify replacements before advancing the checkout.
- Restrict imports to automation, script and scene YAML by default. Review `inbound_paths` on upgrade.
- Remove credentials from Git remotes, block suspected secrets and report the installed version.

## [0.1.5] - unreleased

### Changed
- Automated version bump.

## [0.1.4] - unreleased

### Changed
- Automated version bump.

## [0.1.3] - unreleased

### Changed
- Automated version bump.

## [0.1.2] - unreleased

### Changed
- Automated version bump.

## [0.1.1] - unreleased

### Changed
- Automated version bump.

## [0.1.0] - 2026-07-04

### Added
- Initial release: export-only sync of selected HA config files to GitHub.
- Configurable include/exclude path lists.
- Hardcoded deny-list for secrets, runtime state, and privacy-sensitive files.
- YAML syntax validation before committing.
- Secret pattern scanning with warnings.
- Bidirectional mode (off by default) with validation and rollback on failure.
- Conflict detection: halts inbound sync when branches have diverged.
- Dry-run mode for safe testing.
- `/data/status.json` health/status summary.
- Process lock file to prevent overlapping sync runs.
- Automatic backup branch (`backup/pre-inbound`) before any inbound apply.
- Structured commit messages referencing changed files.
- `.ha-sync-manifest.json` written into the synced repository.
- Default `.gitignore` written to the repo on first run.
