"""Persist addon health and last-sync metadata to /data/status.json."""
import json
import logging
import os
import tempfile
from datetime import datetime, timezone
from typing import List, Optional, cast

from .version import APP_VERSION

logger = logging.getLogger("ha_github_sync.status")

STATUS_FILE = "/data/status.json"


class StatusTracker:
    """Reads and writes the addon status file."""

    def __init__(self) -> None:
        self.record_count = 0
        self._data: dict[str, object] = {
            "addon_version": APP_VERSION,
            "mode": None,
            "last_sync": None,
            "last_commit": None,
            "last_commit_message": None,
            "changed_files": [],
            "unmatched_paths": [],
            "validation_result": None,
            "apply_result": None,
            "conflict_state": False,
            "errors": [],
        }
        self._load()
        self._data["addon_version"] = APP_VERSION

    def _load(self) -> None:
        if os.path.exists(STATUS_FILE):
            try:
                with open(STATUS_FILE, "r", encoding="utf-8") as f:
                    saved = cast(dict[str, object], json.load(f))
                self._data.update(saved)
            except Exception as exc:
                logger.warning("Could not load status file: %s", exc)

    def save(self) -> None:
        try:
            with tempfile.NamedTemporaryFile(
                mode="w", dir=os.path.dirname(STATUS_FILE), encoding="utf-8", delete=False,
            ) as f:
                json.dump(self._data, f, indent=2, default=str)
            os.replace(f.name, STATUS_FILE)
        except Exception as exc:
            logger.warning("Could not write status file: %s", exc)

    # ------------------------------------------------------------------
    # Mutation helpers
    # ------------------------------------------------------------------

    def set_mode(self, mode: str) -> None:
        self._data["mode"] = mode
        self.save()

    def set_error(self, error: str) -> None:
        self._data["errors"] = [error]
        self._data["apply_result"] = "startup_failed"
        self.save()

    def record_sync(
        self,
        commit: Optional[str],
        message: Optional[str],
        changed_files: List[str],
        validation_result: Optional[str],
        apply_result: Optional[str],
        conflict_state: bool,
        mode: str,
        errors: List[str],
        unmatched_paths: Optional[List[str]] = None,
        skipped_paths: Optional[List[str]] = None,
    ) -> None:
        now = datetime.now(timezone.utc).isoformat()
        self.record_count += 1
        if apply_result in ("published", "applied"):
            key = "last_export" if apply_result == "published" else "last_import"
            self._data[key] = now
        if apply_result in ("published", "applied", "no_changes"):
            self._data["last_success"] = now
        if apply_result == "no_changes":
            commit = cast(Optional[str], self._data.get("last_commit"))
            message = cast(Optional[str], self._data.get("last_commit_message"))
        self._data.update(
            {
                "last_sync": now,
                "last_commit": commit,
                "last_commit_message": message,
                "changed_files": changed_files,
                "unmatched_paths": unmatched_paths or [],
                "skipped_paths": skipped_paths or [],
                "ha_config_check": "not_run",
                "validation_result": validation_result,
                "apply_result": apply_result,
                "conflict_state": conflict_state,
                "mode": mode,
                "errors": errors,
            }
        )
        self.save()

    @property
    def data(self) -> dict[str, object]:
        return dict(self._data)
