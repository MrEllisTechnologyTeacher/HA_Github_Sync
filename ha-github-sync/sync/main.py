"""
Main entry point for the HA GitHub Sync addon.

Lifecycle:
  1. Load configuration from /data/options.json
  2. Initialise the local git working copy
  3. Enter the sync loop (outbound every sync_interval; inbound when
     mode=bidirectional)
"""
import fcntl
import logging
import signal
import sys
from types import FrameType
from typing import TextIO

from .commands import COMMANDS, CommandReader, schedule
from .config import load_config
from .events import observing
from .git_ops import GitOps
from .status import StatusTracker
from .sync_engine import SyncEngine
from .validator import Validator
from .version import APP_VERSION

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    handlers=[logging.StreamHandler(sys.stdout)],
    force=True,
)
logger = logging.getLogger("ha_github_sync")

REPO_DIR = "/data/repo"
LOCK_FILE = "/data/.sync.lock"

_shutdown = False


# ------------------------------------------------------------------
# Signal handling
# ------------------------------------------------------------------

def _handle_signal(sig: int, _frame: FrameType | None) -> None:
    global _shutdown
    logger.info("Signal %s received – shutting down gracefully", sig)
    _shutdown = True


# ------------------------------------------------------------------
# Lock file helpers (prevent overlapping sync runs)
# ------------------------------------------------------------------

_lock: TextIO | None = None


def _acquire_lock() -> bool:
    global _lock
    handle = open(LOCK_FILE, "a")
    try:
        fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        handle.close()
        return False
    _lock = handle
    return True


def _release_lock() -> None:
    global _lock
    if _lock is not None:
        _lock.close()
        _lock = None


# ------------------------------------------------------------------
# Single sync cycle
# ------------------------------------------------------------------

def _execute(engine: SyncEngine, command: str) -> None:
    """Use the same lock, branch, mode and validation policy for every entry point."""
    if command not in COMMANDS:
        logger.warning("Unknown command")
        return
    if command == "status":
        info = engine.status.data
        logger.info("Status mode=%s dry_run=%s result=%s conflict=%s export=%s import=%s",
                    engine.mode, engine.dry_run, info.get("apply_result"),
                    info.get("conflict_state"), info.get("last_export"),
                    info.get("last_import"))
        return
    if command == "import" and engine.mode != "bidirectional":
        logger.warning("Import refused in export mode")
        return
    if not _acquire_lock():
        logger.warning("Sync already running, request skipped")
        return

    configured_preview = engine.dry_run
    engine.dry_run = configured_preview or command in ("dry_run", "validate")
    logger.info("Starting command=%s preview=%s", command, engine.dry_run)
    try:
        if command == "validate":
            checked = engine.validate_local()
            logger.info("Local checks passed files=%d ha_config_check=not_run", checked)
            return
        git = engine.git
        records_before = engine.status.record_count
        with git.preview(engine.dry_run):
            git.init_or_clone()
            git.checkout_branch()
            if command != "import":
                success, commit, files, errors = engine.run_outbound()
                if not success:
                    logger.error("Outbound failed: %s", errors)
                    return
                logger.info("Outbound %s files=%d commit=%s",
                            "preview" if engine.dry_run else "complete",
                            len(files), commit[:8] if commit else "-")
            if command != "export" and engine.mode == "bidirectional":
                success, files, errors = engine.run_inbound()
                if not success:
                    logger.error("Inbound failed: %s", errors)
                    return
                logger.info("Inbound %s files=%d",
                            "preview" if engine.dry_run else "complete", len(files))
        # Only a complete live cycle can resolve a stale conflict. Keep any
        # more specific result, including retries or an import of skipped paths.
        if (command == "sync" and not engine.dry_run
                and engine.status.record_count == records_before):
            engine.status.record_sync(
                commit=None, message=None, changed_files=[], validation_result="not_run",
                apply_result="no_changes", conflict_state=False, mode=engine.mode,
                errors=[], unmatched_paths=engine.unmatched,
            )
        logger.info("Completed command=%s preview=%s", command, engine.dry_run)
    except Exception as exc:
        logger.error("Command %s failed: %s", command, exc)
        engine.status.set_error(str(exc))
    finally:
        engine.dry_run = configured_preview
        _release_lock()


# ------------------------------------------------------------------
# Main
# ------------------------------------------------------------------

def main() -> None:
    signal.signal(signal.SIGTERM, _handle_signal)
    signal.signal(signal.SIGINT, _handle_signal)

    logger.info("HA GitHub Sync v%s starting", APP_VERSION)

    # ---- Load config -------------------------------------------------
    try:
        config = load_config()
    except (FileNotFoundError, ValueError) as exc:
        logger.error("Configuration error: %s", exc)
        sys.exit(1)

    logger.info(
        "Config: branch=%s mode=%s interval=%ds dry_run=%s",
        config.branch,
        config.mode,
        config.sync_interval,
        config.dry_run,
    )

    # ---- Initialise components --------------------------------------
    status = StatusTracker()
    status.set_mode(config.mode)

    git = GitOps(
        repo_dir=REPO_DIR,
        repo_url=config.github_repo,
        token=config.github_token,
        branch=config.branch,
        author_name=config.commit_author_name,
        author_email=config.commit_author_email,
    )

    validator = Validator(
        config_dir="/config",
        allow_paths=config.include_paths,
        deny_paths=config.exclude_paths,
    )

    engine = SyncEngine(
        git=git,
        validator=validator,
        status=status,
        repo_dir=REPO_DIR,
        mode=config.mode,
        dry_run=config.dry_run,
        validate_on_sync=config.validate_on_sync,
        include_paths=config.include_paths,
        exclude_paths=config.exclude_paths,
        inbound_paths=config.inbound_paths,
    )

    logger.info("Ready – entering sync loop (interval=%ds)", config.sync_interval)

    with observing(engine, config.watch_changes, config.github_repository_id) as events:
        reader = CommandReader(sys.stdin.fileno(), events.push if events else None)
        schedule(reader, config.sync_interval, lambda name: _execute(engine, name),
                 lambda: _shutdown, events.ready if events else None)
    logger.info("HA GitHub Sync stopped")
