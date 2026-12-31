# HA GitHub Sync

[![Validate Add-on](https://github.com/MrEllisTechnologyTeacher/HA_Github_Sync/actions/workflows/validate-addon.yml/badge.svg)](https://github.com/MrEllisTechnologyTeacher/HA_Github_Sync/actions/workflows/validate-addon.yml)

A Home Assistant app (formerly called an add-on) that synchronizes selected configuration files with GitHub, enabling version-controlled backups and AI-assisted editing with ChatGPT, GitHub Copilot, or other GitHub-enabled tools.

Version 0.2.0 introduces optional event-driven synchronization alongside scheduled and manual sync.

## Features

| Feature | Description |
|---|---|
| Export | Commit selected Home Assistant configuration files to GitHub on local changes or a schedule |
| Bidirectional sync | Import eligible changes from the configured GitHub branch |
| Local file watching | Batch managed file changes over a 30-second quiet period |
| Signed push notifications | GitHub Actions sends a short-lived OIDC proof through a Home Assistant webhook relay to wake the sync process |
| Manual commands | Request status, validation, dry run, export, import or sync through Supervisor stdin |
| Validation | YAML syntax validation and heuristic credential scanning |
| Safety | Import allowlist, recoverable imports, conflict detection and a process lock |

Event-driven sync is optional. Verify both directions before reducing the fallback polling frequency. Notification delivery is not guaranteed; startup and scheduled checks remain available.

## Quick start

1. Add this repository to your Home Assistant app store (called the add-on store in older versions):
   ```
   https://github.com/MrEllisTechnologyTeacher/HA_Github_Sync
   ```
2. Install HA GitHub Sync and configure a private GitHub configuration repository and a token with Contents read/write access to that repository.
3. Review the [configuration guide](ha-github-sync/DOCS.md) and copy the relevant files from [ha-config-template/](ha-config-template/) into your configuration repository.
4. Start in export mode and verify the baseline. Before enabling bidirectional mode, create an independent Home Assistant backup and review the [import and recovery guidance](ha-github-sync/DOCS.md#bidirectional).
5. Optionally enable [event-driven sync](ha-github-sync/DOCS.md#event-driven-sync).

## Event-driven synchronization

- Enable `watch_changes` for local file watching.
- For inbound notifications, enable bidirectional mode and set `github_repository_id` to the numeric ID of your **configuration repository**, not this app repository. The ID is available as the `id` field in GitHub's repository API response.
- Install the [Home Assistant relay](ha-github-sync/examples/signed-push.yaml) and [GitHub Actions workflow](ha-config-template/.github/workflows/ha-sync-notify.yml) following the setup guide. Store the private HTTPS webhook URL in the configuration repository's Actions secret `HA_SYNC_URL`.
- Keep the existing fallback interval until both directions are verified in the app logs. Then optionally set `sync_interval` to 86400 seconds for a daily fallback.

The signed notification is only a wake-up signal; configuration content is fetched from the configured Git remote. An HTTP success alone does not establish that a notification was accepted or an import completed.

## Recommended workflow

```text
Home Assistant config ── local file event / timer ──► GitHub config repo
                                                        │
                                              AI-assisted edits / PR
                                                        │
                                               Review and merge
                                                        │
                                           GitHub Actions (OIDC proof)
                                                        │
                                              HA webhook relay
                                                        │
Home Assistant config ◄── validated Git import ── HA GitHub Sync

Startup, scheduled checks and manual commands remain available.
```

Review proposed changes before merging. By default, imports are limited to automations, scripts and scenes. Other managed files require explicit import permission. The app does not automatically reload integrations or restart Home Assistant. After an import, run Home Assistant's configuration check and reload the relevant domain only if validation passes.

## Diagnostics and troubleshooting

Use the [manual commands](ha-github-sync/DOCS.md#on-demand-commands) to request status, validate local files, preview a sync or trigger a transfer. Inspect the app logs and `/data/status.json` for results.

If inbound notifications do not work, verify the numeric configuration repository ID, synchronized branch, workflow run, webhook relay and installed app slug. Check the app logs for actual delivery and import results. Do not bypass conflict or recovery checks.

## Repository layout

```text
ha-github-sync/        Home Assistant app
  config.yaml          Metadata and option schema
  build.yaml           Multi-architecture image references
  Dockerfile           Container definition
  run.sh               Entrypoint
  DOCS.md              Setup and configuration guide
  CHANGELOG.md         Version history
  examples/            Notification relay example
  sync/                Python sync package

ha-config-template/    Template for your configuration repository
  .gitignore
  manifest.yaml
  README.md
  .github/workflows/ha-sync-notify.yml

.github/
  copilot-instructions.md
  workflows/validate-addon.yml
```

## Development

Install Git and the Python dependencies:

```sh
pip install -r ha-github-sync/requirements.txt pytest
python -m pytest tests/ -v
```

See [coding conventions and security rules](.github/copilot-instructions.md) and the [changelog](ha-github-sync/CHANGELOG.md).

## License

MIT
