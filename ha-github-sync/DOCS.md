# HA GitHub Sync

Sync and backup your Home Assistant configuration to a GitHub repository,
enabling agentic editing with GitHub Copilot.

## Overview

HA GitHub Sync is a Home Assistant Add-on that:

- **Exports** selected config files from your HA instance to a GitHub repository on file changes or on a configurable schedule.
- **Optionally imports** changes merged into GitHub back into your running HA config *(bidirectional mode)*.
- Acts as the bridge between your live Home Assistant environment and a GitHub repository that GitHub Copilot can read, edit, and submit pull requests against.

## Prerequisites

- Home Assistant OS or Supervised installation
- A GitHub account with a repository created for your HA config
- A [GitHub Personal Access Token](https://docs.github.com/en/authentication/keeping-your-account-and-data-secure/creating-a-personal-access-token) with Contents read/write access only to the config repository

## Installation

1. In Home Assistant, navigate to **Settings → Add-ons → Add-on Store**.
2. Click the **⋮ menu → Repositories** and add:
   ```
   https://github.com/MrEllisTechnologyTeacher/HA_Github_Sync
   ```
3. Find **HA GitHub Sync** in the store and click **Install**.

## Versioning

Addon versioning is automated on `main`. Every push that changes addon files
triggers a patch bump unless the changelog announces the next minor version.

## Configuration

| Option | Default | Description |
|--------|---------|-------------|
| `github_repo` | *(required)* | Full HTTPS URL of your GitHub config repository, e.g. `https://github.com/you/ha-config` |
| `github_token` | *(required)* | GitHub Personal Access Token with Contents read/write access to the config repository |
| `branch` | `main` | Branch to commit to and pull from |
| `commit_author_name` | `HA GitHub Sync` | Git commit author name |
| `commit_author_email` | `ha-sync@localhost` | Git commit author email |
| `watch_changes` | `false` | Watch managed local files and batch saves over a 30-second quiet period |
| `github_repository_id` | empty | Numeric GitHub repository ID as text. Enables signed push notifications in bidirectional mode with the relay below |
| `sync_interval` | `3600` | Startup and fallback timer in seconds (60–86400). Use 86400 for a daily check after verifying notifications |
| `mode` | `export` | `export` – push HA → GitHub only. `bidirectional` – also apply GitHub → HA |
| `dry_run` | `false` | Preview in a disposable copy. Only diagnostic status and logs persist |
| `validate_on_sync` | `true` | Check YAML syntax. Credential checks always run |
| `include_paths` | *see below* | Shared outer boundary for export and import, relative to `/config` |
| `exclude_paths` | *see below* | List of file/directory paths or glob patterns to never sync |
| `inbound_paths` | `automations.yaml`, `scripts.yaml`, `scenes.yaml` | Additional import allowlist. Use exact files or directory names under `include_paths`. An empty list blocks all managed imports. |

### Default include_paths

```yaml
include_paths:
  - automations.yaml
  - scripts.yaml
  - scenes.yaml
  - groups.yaml
  - customize.yaml
  - input_boolean.yaml
  - input_number.yaml
  - input_select.yaml
  - input_text.yaml
  - input_datetime.yaml
  - packages
  - blueprints
  - custom_components
  - lovelace
  - dashboards
```

### Default exclude_paths (always enforced)

The following paths are **always excluded** regardless of configuration to
protect secrets and runtime state:

- `secrets.yaml`
- `.storage/`
- `*.log`, `*.db`, `*.db-shm`, `*.db-wal`
- `home-assistant_v2.db`
- `.cloud/`, `deps/`, `tts/`
- `.HA_VERSION`
- `known_devices.yaml`

## Modes

### Export (default, recommended for first-time use)

Changes in your HA config are committed and pushed to GitHub automatically.
Nothing is ever written back to HA without your explicit action.

### Bidirectional

Start with a matching baseline and an independent Home Assistant backup.
Review the configured branch before connecting a checkout for the first
time. A new clone uses the branch tip as its baseline. The first export
uses local files as the source of truth.

**Upgrade note.** Review the new `inbound_paths` option before allowing
additional files back into Home Assistant. Only the three core YAML files
are enabled by default. Changes to other managed files, including
`custom_components/`, pause the import for review. Never allow a directory
unless you trust everyone who can write to the deployment branch.

1. Stop local edits while the remote change is being prepared. Run a
   preview and review paths, validation messages and pending conflicts.
2. With dry run off, the add-on checks for divergence, retries unpublished
   commits, and stages allowed imports. An export error stops the cycle.
3. The add-on saves original files under `/data/pending-import`, replaces
   one file at a time, verifies the contents and then advances the checkout.
   Recovery runs before the next live sync if the process was interrupted.
   The temporary journal is retired on success. Keep normal backups.
4. Run the Home Assistant configuration check before reloading affected
   integrations. Syntax validation cannot verify entity IDs, action schemas
   or the effect of reloading a running automation. No reload or restart
   is performed automatically.

### Conflict handling

- If both sides changed, compare live files with the deployment branch
  and resolve differences before retrying. A rejected push stays local
  and retries automatically unless the remote has also advanced.
- A managed deletion or rename requires review. Restore the original file
  on the side where it disappeared or revert the removal on GitHub.
  Coordinate permanent removals outside the scheduled sync.
- If recovery finds a later user edit, it stops. Save a copy of the live
  files and compare with the journal before resolving the conflict.
  Do not delete a pending journal or force-push to bypass the checks.
- A dirty private checkout blocks sync. Inspect it for changes from older
  versions or an interrupted export before resuming.

### Diagnostics and credentials

Inspect `/data/status.json` for the last operation, applied paths, skipped
paths, conflicts, validation result and installed version. `yaml_only`
indicates a syntax check. `ha_config_check` remains `not_run` until a
Home Assistant validation integration is available. A successful full live
sync with nothing to transfer reports `no_changes` and clears stale errors.
It updates `last_success` while preserving the previous transfer timestamps.

Use a credential-free HTTPS URL. The add-on replaces legacy remote URLs on
live startup and provides the GitHub token to Git through a temporary
credential helper. Keep backup copies of old app data private and rotate
any previously exposed credentials. Secret detection is heuristic. Use
`!secret` for sensitive values and keep the config repository private.

## Event-driven sync

These triggers are optional. The timer and manual commands remain active.
Start with the existing interval. Enable `watch_changes` in the app settings.
The observer watches the config tree, filters to managed paths and coalesces
changes for 30 seconds (at most two minutes per batch). Local files that
already match the checkout after an import do not trigger a second sync.

For GitHub-to-HA notifications use a private GitHub.com repo, an externally
reachable HTTPS Home Assistant URL and bidirectional mode.

1. Set `github_repository_id` to the numeric ID for your config repo. Save
   and restart the app. Check the log for both startup messages.
2. Create a Home Assistant automation from [the relay](examples/signed-push.yaml).
   Use the full installed app slug and a unique random webhook ID. Use a
   local `!secret` reference for the ID where supported. Keep the webhook
   URL private. Leave the fixed proof-only input and trace settings intact.
3. Set the config repository Actions secret `HA_SYNC_URL` to the complete
   HTTPS webhook URL with the path `/api/webhook/<id>`. Do not put an HA
   access token or a GitHub personal access token in the workflow.
4. Install [the workflow](../ha-config-template/.github/workflows/ha-sync-notify.yml)
   as `.github/workflows/ha-sync-notify.yml` in the config repository.
   Set the push filter to the synchronized branch. The workflow only requests
   a short-lived GitHub OIDC proof. The app verifies the GitHub signature,
   audience, expiry, repository ID and name, push event, branch and workflow
   path. Duplicate token IDs are suppressed in memory. The notification is
   only a wake-up signal. All content comes from the configured Git remote.
5. Verify a local edit and a push in the app log before changing
   `sync_interval` to 86400. An HTTP success alone does not confirm delivery.
   Startup and the daily check cover missed events or failed Actions runs.
   To revert, restore the old interval, turn off watching, clear the repository
   ID and disable the relay and workflow.

Exports with the app's standard commit prefix skip the notification job.
A push already at the checked-out revision also skips sync. Files outside
the import allowlist retain the same restrictions. Imported changes still
require appropriate Home Assistant validation and reload.

## On-demand commands

On Home Assistant OS an administrator can send a request to the running
app with [Write data to app stdin](https://www.home-assistant.io/actions/hassio.app_stdin/).
Use the app slug from the installation page, including its repository prefix.
The example slug below is a placeholder. Start with a status request.

```yaml
action: hassio.app_stdin
data:
  app: replace_with_installed_app_slug
  input:
    command: status
```

| Command | Behavior |
| --- | --- |
| `status` | Log the mode, configured preview flag, last result, conflict flag and last successful export/import times. |
| `validate` | Inspect local managed files for YAML syntax and possible credentials without using Git or contacting the remote. |
| `dry_run` | Preview one cycle in the configured mode, leaving checkout, configuration and remote unchanged. |
| `export` | Check for conflicts and export to the configured branch only. |
| `import` | Check and apply eligible upstream changes without exporting. Requires bidirectional mode. |
| `sync` | Run the scheduled operation now, preserving the existing schedule. |

Send one JSON object per request. The only manual request key is `command`.
The signed relay accepts a separate proof-only envelope.
There are no overrides for branch, paths, credentials or dry-run settings.
If the app has dry run enabled, write commands remain previews.
Requests run sequentially. A scheduled cycle still runs on startup and at
the configured interval. A one-time preview does not suspend that schedule.

Delivery and completion are separate. Check the app log for the result
before issuing a dependent command. Status and validation are local.
The write action does not return file contents or a synchronous result.
For an MCP client, use the Home Assistant action tool and then read the
app log if both capabilities are exposed. No new network listener is needed.

After a successful import, run Home Assistant's own configuration check,
inspect errors, then reload only the relevant domain if the check passes.
The app never runs arbitrary commands, reloads integrations or restarts Core.
