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
import time
from types import FrameType
from typing import TextIO

from .config import load_config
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

def _run_sync_cycle(engine: SyncEngine, mode: str) -> None:
    logger.info("=== Sync cycle start (mode=%s) ===", mode)

    if mode in ("export", "bidirectional"):
        success, commit, changed, errors = engine.run_outbound()
        if success:
            if engine.dry_run:
                logger.info("Outbound preview: %d changed files", len(changed))
            elif commit:
                logger.info(
                    "Outbound complete – commit=%s files=%d", commit[:8], len(changed)
                )
            else:
                logger.info("Outbound complete – no changes")
        else:
            logger.error("Outbound failed: %s", errors)
            return

    if mode == "bidirectional":
        success, changed, errors = engine.run_inbound()
        if success:
            if engine.dry_run:
                logger.info("Inbound preview: %d changed files", len(changed))
            elif changed:
                logger.info("Inbound complete – files=%d", len(changed))
            else:
                logger.info("Inbound complete – no changes")
        else:
            logger.error("Inbound failed: %s", errors)

    logger.info("=== Sync cycle end ===")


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

    # ---- Main sync loop ---------------------------------------------
    last_sync_time: float = -float("inf")
    while not _shutdown:
        now = time.monotonic()
        if now - last_sync_time >= config.sync_interval:
            if _acquire_lock():
                try:
                    with git.preview(config.dry_run):
                        git.init_or_clone()
                        git.checkout_branch()
                        _run_sync_cycle(engine, config.mode)
                except Exception as exc:
                    logger.error("Sync could not start: %s", exc)
                    status.set_error(str(exc))
                finally:
                    _release_lock()
                    last_sync_time = time.monotonic()
            else:
                logger.warning("Sync already running, skipping cycle")

        # Sleep in small increments so SIGTERM is handled quickly
        for _ in range(10):
            if _shutdown:
                break
            time.sleep(0.5)

    logger.info("HA GitHub Sync stopped")
