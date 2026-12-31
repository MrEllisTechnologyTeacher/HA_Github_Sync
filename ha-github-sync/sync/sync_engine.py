"""Conservative two-way sync with explicit conflicts and recoverable imports."""
import json
import logging
import os
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

from .config import DEFAULT_INBOUND_PATHS
from .git_ops import GitOps
from .status import StatusTracker
from .transaction import Conflict, ImportTransaction, checked, matches, replace_file
from .validator import Validator
from .version import APP_VERSION

logger = logging.getLogger("ha_github_sync.engine")
HA_CONFIG_DIR = "/config"
MANIFEST_FILE = ".ha-sync-manifest.json"


class SyncEngine:
    def __init__(
        self, git: GitOps, validator: Validator, status: StatusTracker,
        repo_dir: str, mode: str, dry_run: bool, validate_on_sync: bool,
        include_paths: list[str], exclude_paths: list[str],
        inbound_paths: Optional[list[str]] = None,
    ):
        self.git = git
        self.validator = validator
        self.status = status
        self.mode = mode
        self.dry_run = dry_run
        self.validate_on_sync = validate_on_sync
        self.include_paths = include_paths
        self.exclude_paths = exclude_paths
        self.inbound_paths = DEFAULT_INBOUND_PATHS if inbound_paths is None else inbound_paths
        self.root = Path(HA_CONFIG_DIR)
        if Path(repo_dir) != self.repo:
            raise ValueError("Checkout directories must agree")
        self.transaction = ImportTransaction(git, self.root)
        self.unmatched: list[str] = []

    @property
    def repo(self) -> Path:
        return Path(self.git.repo_dir)

    def _record(self, state: str, files: list[str], commit: Optional[str] = None,
                skipped: Optional[list[str]] = None, error: Optional[Exception] = None) -> None:
        self.status.record_sync(
            commit=commit, message=f"{state}: {len(files)} files",
            changed_files=files, validation_result=(
                "failed" if error else "yaml_only" if self.validate_on_sync else "skipped"
            ),
            apply_result=state, conflict_state=isinstance(error, Conflict),
            mode=self.mode, errors=[str(error)] if error else [],
            unmatched_paths=self.unmatched, skipped_paths=skipped,
        )

    def _recover(self) -> None:
        if self.dry_run and self.transaction.journal.exists():
            raise Conflict("An interrupted import needs recovery before preview")
        self.transaction.recover()

    def _local(self) -> set[str]:
        paths: set[str] = set()
        self.unmatched = []
        for entry in self.include_paths:
            entry = entry.rstrip("/")
            source = checked(self.root, entry)
            if not source.exists():
                self.unmatched.append(entry)
                continue
            if source.is_file():
                if self.validator.is_path_allowed(entry):
                    paths.add(entry)
                continue
            for parent, dirs, files in os.walk(source, onerror=self._walk_failed):
                dirs[:] = [d for d in dirs if not d.startswith(".")]
                for item in dirs + files:
                    name = str((Path(parent) / item).relative_to(self.root))
                    if self.validator.is_path_allowed(name):
                        path = checked(self.root, name)
                        if path.is_file():
                            paths.add(name)
        return paths

    @staticmethod
    def _walk_failed(error: OSError) -> None:
        raise error

    def _changes(self) -> list[str]:
        local = self._local()
        local -= self.git.ignored(sorted(local))
        tracked = self.git.paths("HEAD") if self.git.current_commit() else set()
        missing = sorted(p for p in tracked - local if self.validator.is_path_allowed(p))
        if missing:
            raise Conflict(f"Local removal requires review: {missing[0]}")
        return sorted(p for p in local if not matches(checked(self.root, p),
                                                      checked(self.repo, p)))

    def _manifest(self) -> None:
        checked(self.repo, MANIFEST_FILE).write_text(json.dumps({
            "managed_by": "ha-github-sync", "version": APP_VERSION,
            "tracked_paths": self.include_paths, "excluded_paths": self.exclude_paths,
            "unmatched_paths": self.unmatched,
            "last_generated": datetime.now(timezone.utc).isoformat(),
        }, indent=2))

    def _prepare(self) -> tuple[int, int]:
        if not self.git.clean():
            raise Conflict("Review uncommitted changes in the add-on checkout")
        self.git.fetch()
        ahead, behind = self.git.distance()
        if ahead and behind:
            raise Conflict("Branches diverged. Reconcile before syncing.")
        return ahead, behind

    def _check(self, directory: Path, paths: list[str]) -> None:
        for name in paths:
            self.validator.check_file(str(checked(directory, name)), self.validate_on_sync)

    def validate_local(self) -> int:
        """Always check local YAML and credentials without contacting the remote."""
        local = sorted(self._local())
        if not local:
            raise Conflict("No local files matched the configured paths")
        for name in local:
            self.validator.check_file(str(checked(self.root, name)), True)
        return len(local)

    def _retry(self) -> None:
        # Validate a pending commit even when /config has not changed since a failed push.
        upstream = self.git.revision(self.git.upstream)
        changed = (self.git.changed_paths(upstream, "HEAD") if upstream
                   else sorted(self.git.paths("HEAD")))
        for name in changed:
            if name not in (MANIFEST_FILE, ".gitignore") and (
                    not self.validator.is_path_allowed(name) or not (self.repo / name).is_file()):
                raise Conflict(f"Unapproved pending export path: {name}")
        self._check(self.repo, changed)
        if not self.dry_run:
            self.git.push()

    def _commit_export(self, source: Path, changed: list[str]) -> str:
        base = self.git.current_commit()
        paths = [*changed, MANIFEST_FILE]
        if not checked(self.repo, ".gitignore").exists():
            paths.append(".gitignore")
        try:
            for name in changed:
                replace_file(checked(source, name), checked(self.repo, name))
            self._manifest()
            self.git.set_gitignore(self.exclude_paths)
            self.git.stage(paths)
            return self.git.commit(f"chore: sync HA config ({len(changed)} files)")
        except Exception:
            self.git.discard_failed_export(base, paths)
            raise

    def run_outbound(self) -> tuple[bool, Optional[str], list[str], list[str]]:
        try:
            self._recover()
            with self.git.preview(self.dry_run):
                ahead, behind = self._prepare()
                changed = self._changes()
                if behind and (changed or self.mode == "export"):
                    raise Conflict("Upstream changes pending. Review before exporting.")
                if ahead:
                    self._retry()
                if not changed:
                    published = self.git.current_commit() if ahead and not self.dry_run else None
                    if ahead:
                        self._record("dry_run" if self.dry_run else "published", [], published)
                    return True, published, [], []
                # Validate the exact bytes that will be staged before touching the checkout.
                with tempfile.TemporaryDirectory() as tmp:
                    for name in changed:
                        replace_file(checked(self.root, name), checked(Path(tmp), name))
                    self._check(Path(tmp), changed)
                    if self.dry_run:
                        self._record("dry_run", changed)
                        return True, None, changed, []
                    commit = self._commit_export(Path(tmp), changed)
                self.git.push()
                self._record("published", changed, commit)
                return True, commit, changed, []
        except Exception as exc:
            self._record("export_failed", [], error=exc)
            return False, None, [], [str(exc)]

    def _permitted(self, name: str) -> bool:
        return any(name == p or name.startswith(p.rstrip("/") + "/") for p in self.inbound_paths)

    def run_inbound(self) -> tuple[bool, list[str], list[str]]:
        try:
            self._recover()
            with self.git.preview(self.dry_run):
                _, behind = self._prepare()
                if not behind:
                    return True, [], []
                base = self.git.current_commit()
                target = self.git.revision(self.git.upstream)
                if not base or not target:
                    raise Conflict("Missing sync baseline. Review the remote before importing.")
                names = self.git.changed_paths(base, target)
                tracked = self.git.paths(target)
                paths, skipped = [], []
                for name in names:
                    if not self.validator.is_path_allowed(name):
                        skipped.append(name)
                        continue
                    if name not in tracked or not self._permitted(name):
                        raise Conflict(f"Deletion or restricted import needs review: {name}")
                    if not matches(checked(self.root, name), checked(self.repo, name)):
                        raise Conflict(f"Concurrent local and GitHub changes: {name}")
                    paths.append(name)

                with tempfile.TemporaryDirectory() as tmp:
                    self.git.export_tree(target, tmp)
                    self._check(Path(tmp), paths)
                    if self.dry_run:
                        self._record("dry_run", paths, skipped=skipped)
                        return True, paths, []
                    self.git.backup_branch("backup/pre-inbound")
                    self.transaction.apply(Path(tmp), paths, base, target)
                self._record("applied", paths, target, skipped)
                return True, paths, []
        except Exception as exc:
            self._record("import_failed", [], error=exc)
            return False, [], [str(exc)]
