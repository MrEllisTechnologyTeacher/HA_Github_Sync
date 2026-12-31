"""Batch file notifications and authenticated GitHub push hints on the sync thread."""
import logging
import os
import re
import sys
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Optional
from urllib.parse import urlsplit

import jwt
from watchdog.events import FileSystemEvent, FileSystemEventHandler
if sys.platform == "darwin":
    from watchdog.observers.polling import PollingObserver as Observer
else:
    from watchdog.observers import Observer

from .git_ops import GitError
from .sync_engine import SyncEngine
from .transaction import Conflict, checked, matches

logger = logging.getLogger("ha_github_sync.events")
ISSUER = "https://token.actions.githubusercontent.com"
WORKFLOW = ".github/workflows/ha-sync-notify.yml"


class PushVerifier:
    """A verified push may wake the existing sync, never select a revision or path."""

    def __init__(self, url: str, branch: str, repository_id: str):
        parsed = urlsplit(url)
        self.repo = parsed.path.strip("/").removesuffix(".git").lower()
        if parsed.hostname != "github.com" or not re.fullmatch(r"[\w.-]+/[\w.-]+", self.repo):
            raise ValueError("Signed notifications require a github.com repository")
        self.ref = "refs/heads/" + branch
        self.repository_id = repository_id
        self.keys = jwt.PyJWKClient(ISSUER + "/.well-known/jwks", timeout=5, lifespan=3600)
        self.seen: dict[str, int] = {}

    def verify(self, proof: str) -> Optional[str]:
        if not re.fullmatch(r"[\w-]+\.[\w-]+\.[\w-]+", proof, re.ASCII):
            return None
        try:
            if jwt.get_unverified_header(proof).get("alg") != "RS256":
                return None
            key = self.keys.get_signing_key_from_jwt(proof)
            claims = jwt.decode(
                proof, key.key, algorithms=["RS256"], issuer=ISSUER,
                audience="ha-github-sync-" + self.repository_id,
                options={"require": ["exp", "iat", "nbf", "jti", "sub"], "strict_aud": True},
            )
            expected = f"{self.repo}/{WORKFLOW}@{self.ref}"
            now = int(time.time())
            if (claims.get("repository_id") != self.repository_id
                    or str(claims.get("repository")).lower() != self.repo
                    or claims.get("ref") != self.ref or claims.get("event_name") != "push"
                    or str(claims.get("workflow_ref")).lower() != expected.lower()
                    or not re.fullmatch("[0-9a-f]{40}", str(claims.get("sha")))
                    or now - int(claims["iat"]) > 300):
                return None
            self.seen = {k: exp for k, exp in self.seen.items() if exp > now}
            if claims["jti"] in self.seen:
                return None
            self.seen[claims["jti"]] = int(claims["exp"])
            return str(claims["sha"])
        except Exception:
            # Neither network exceptions nor malformed tokens may escape or reveal input.
            return None


class Changes(FileSystemEventHandler):
    """Collect only relevant paths. Never call Git from an observer thread."""

    def __init__(self, engine: SyncEngine, verifier: Optional[PushVerifier] = None):
        self.engine = engine
        self.verifier = verifier
        self.lock = threading.Lock()
        self.paths: set[str] = set()
        self.remote: Optional[str] = None
        self.first: Optional[float] = None
        self.due = 0.0
        self.overflow = False

    def _wake(self) -> None:
        now = time.monotonic()
        if self.first is None:
            self.first = now
        self.due = min(now + 30, self.first + 120)

    def push(self, proof: str) -> None:
        sha = self.verifier.verify(proof) if self.verifier else None
        if sha is None:
            logger.warning("Rejected unverified or duplicate push notification")
            return
        logger.info("Verified GitHub push for configured branch")
        with self.lock:
            self.remote = sha
            self._wake()

    def on_any_event(self, event: FileSystemEvent) -> None:
        if event.event_type not in ("created", "modified", "moved", "deleted", "closed"):
            return
        if event.is_directory and event.event_type == "modified":
            return
        for raw in (event.src_path, event.dest_path):
            if not raw:
                continue
            try:
                path = Path(os.fsdecode(raw)).relative_to(self.engine.root)
            except ValueError:
                continue
            if (not path.parts or any(p.startswith(".") for p in path.parts[:-1])
                    or not self.engine.validator.is_path_allowed(str(path))):
                continue
            with self.lock:
                if len(self.paths) < 4096:
                    self.paths.add(str(path))
                else:
                    self.overflow = True
                self._wake()

    def ready(self) -> bool:
        with self.lock:
            if self.first is None or time.monotonic() < self.due:
                return False
            paths, remote, overflow = self.paths, self.remote, self.overflow
            self.first, self.remote, self.overflow, self.paths = None, None, False, set()
        try:
            if remote and remote != self.engine.git.current_commit():
                logger.info("Sync triggered by signed GitHub push")
                return True
            # Compare after imports have finished, including atomic rename destinations.
            if overflow or any(not matches(checked(self.engine.root, name),
                                           checked(self.engine.repo, name)) for name in paths):
                logger.info("Sync triggered by local file changes")
                return True
        except (OSError, Conflict, GitError):
            # Route exceptional paths through the full conflict and validation rules.
            return True
        return False


@contextmanager
def observing(engine: SyncEngine, watch: bool, repository_id: str) -> Iterator[Optional[Changes]]:
    verifier = None
    if repository_id and engine.mode == "bidirectional":
        verifier = PushVerifier(engine.git.url, engine.git.branch, repository_id)
        logger.info("Signed GitHub push notifications enabled")
    changes = Changes(engine, verifier)
    observer = None
    if watch:
        try:
            observer = Observer()
            observer.schedule(changes, str(engine.root), recursive=True)
            observer.start()
            logger.info("Watching managed files with a 30-second quiet period")
        except (OSError, RuntimeError):
            logger.error("Cannot start file watcher. Scheduled safety sync remains active")
            if observer:
                observer.stop()
            observer = None
    try:
        yield changes if observer or verifier else None
    finally:
        if observer:
            observer.stop()
            observer.join(timeout=5)
