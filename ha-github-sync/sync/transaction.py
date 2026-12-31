"""Recoverable file replacements. The journal lives outside both synced trees."""
import json
import os
import shutil
import tempfile
from pathlib import Path
from typing import Any

from .git_ops import GitOps


class Conflict(Exception):
    """A manual decision is needed before synchronization can continue."""


def checked(root: Path, name: str) -> Path:
    """Only regular files beneath a configured root may participate."""
    path = root
    for part in name.split("/"):
        if part in ("", ".", "..", ".git") or "\\" in part or "\x00" in part:
            raise Conflict(f"Invalid relative path: {name}")
        path = path / part
        if path.is_symlink():
            raise Conflict(f"Symbolic link refused: {name}")
    return path


def matches(a: Path, b: Path) -> bool:
    if not a.exists() or not b.exists():
        return not a.exists() and not b.exists()
    if not a.is_file() or not b.is_file():
        raise Conflict("File and directory types differ")
    return a.read_bytes() == b.read_bytes()


def replace_file(src: Path, dest: Path) -> None:
    """Stage beside the destination so rename works across different mounts."""
    dest.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=dest.parent, delete=False) as stream:
        tmp = Path(stream.name)
    try:
        shutil.copy2(src, tmp)
        if dest.exists():
            shutil.copymode(dest, tmp)
        os.replace(tmp, dest)
    finally:
        tmp.unlink(missing_ok=True)


class ImportTransaction:
    def __init__(self, git: GitOps, root: Path):
        self.git = git
        self.root = root
        self.journal = Path(git.repo_dir).parent / "pending-import"

    def _finish(self) -> None:
        # Atomically retire the journal before removing its contents.
        with tempfile.TemporaryDirectory(dir=self.journal.parent) as temp:
            self.journal.rename(Path(temp) / "done")

    def recover(self) -> None:
        """Retry rollback after interruption. Never overwrite newer user edits."""
        if not self.journal.exists():
            return
        info: dict[str, Any] = json.loads((self.journal / "plan.json").read_text())
        head = self.git.current_commit()
        if head not in (info["base"], info["target"]):
            raise Conflict("Unexpected revision during import recovery")
        # A lost snapshot must never be mistaken for a newly created live file.
        for name in info["paths"]:
            original = checked(self.journal / "old", name)
            staged = checked(self.journal / "new", name)
            if not staged.is_file() or original.is_file() != (name in info["existing"]):
                raise Conflict(f"Incomplete recovery data: {name}")
        for name in reversed(info["paths"]):
            live = checked(self.root, name)
            original = checked(self.journal / "old", name)
            staged = checked(self.journal / "new", name)
            if head == info["target"]:
                if not matches(live, staged):
                    raise Conflict(f"Verify interrupted import: {name}")
                continue
            if matches(live, original):
                continue
            if not matches(live, staged):
                raise Conflict(f"Concurrent edit during recovery: {name}")
            if original.exists():
                replace_file(original, live)
            else:
                live.unlink()
        self._finish()

    def apply(self, candidate: Path, paths: list[str], base: str, target: str) -> None:
        repo = Path(self.git.repo_dir)
        with tempfile.TemporaryDirectory(dir=self.journal.parent) as temp:
            plan = Path(temp) / "plan"
            plan.mkdir(mode=0o700)
            existing = []
            for name in paths:
                live = checked(self.root, name)
                if not matches(live, checked(repo, name)):
                    raise Conflict(f"Home Assistant changed during import: {name}")
                if live.exists():
                    existing.append(name)
                    replace_file(live, checked(plan / "old", name))
                    if not matches(checked(plan / "old", name), checked(repo, name)):
                        raise Conflict(f"File changed while saving original: {name}")
                replace_file(checked(candidate, name), checked(plan / "new", name))
            (plan / "plan.json").write_text(json.dumps({
                "paths": paths, "existing": existing, "base": base, "target": target,
            }))
            plan.rename(self.journal)

        try:
            for name in paths:
                live = checked(self.root, name)
                if not matches(live, checked(self.journal / "old", name)):
                    raise Conflict(f"Concurrent edit during import: {name}")
                replace_file(checked(self.journal / "new", name), live)
            for name in paths:
                if not matches(checked(self.root, name), checked(candidate, name)):
                    raise Conflict(f"Could not verify import: {name}")
            self.git.fast_forward_merge()
        except Exception:
            self.recover()
            raise
        self._finish()
