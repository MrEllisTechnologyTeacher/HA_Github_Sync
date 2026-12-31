"""Exercise complete sync cycles with disposable repositories and no network."""

import os
import sys
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "ha-github-sync"))
from sync import sync_engine  # noqa: E402
from sync.git_ops import GitError, GitOps  # noqa: E402
from sync.validator import Validator  # noqa: E402


class SyncCycleTests(unittest.TestCase):
    def setUp(self) -> None:
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        self.ha = root / "config"
        self.ha.mkdir()
        self.repo = root / "checkout"
        self.remote = root / "remote.git"
        self.peer = root / "peer"
        self.paths = ["automations.yaml", "scripts.yaml"]
        self.enterContext(patch.object(sync_engine, "HA_CONFIG_DIR", str(self.ha)))
        self.enterContext(patch.dict(os.environ, {
            "HOME": str(root),
            "GIT_CONFIG_GLOBAL": os.devnull,
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_ALLOW_PROTOCOL": "file",
        }))
        self.git = GitOps(
            str(self.repo), "https://example.invalid/unused", "unused",
            "main", "Test", "test@example.invalid",
        )
        self.git._run(["init", "--bare", "-b", "main", str(self.remote)], cwd=str(root))
        self.git._run(["clone", str(self.remote), str(self.peer)], cwd=str(root))
        self.publish("old")
        self.git._run(["clone", str(self.remote), str(self.repo)], cwd=str(root))
        for name in self.paths:
            (self.ha / name).write_text("value: old\n", encoding="utf-8")
        self.engine = sync_engine.SyncEngine(
            git=self.git,
            validator=Validator(str(self.ha), self.paths, []),
            status=Mock(),
            repo_dir=str(self.repo),
            mode="bidirectional",
            dry_run=False,
            validate_on_sync=True,
            include_paths=self.paths,
            exclude_paths=[],
        )

    def publish(self, value: str, remove_first: bool = False) -> None:
        """Create an upstream change independently of the sync checkout."""
        for name in self.paths:
            (self.peer / name).write_text(f"value: {value}\n", encoding="utf-8")
        if remove_first:
            (self.peer / self.paths[0]).unlink()
        for args in (["add", "-A"], ["commit", "-m", value], ["push", "origin", "main"]):
            self.git._run(args, cwd=str(self.peer))

    def cycle(self) -> None:
        out = self.engine.run_outbound()
        self.assertTrue(out[0], out[-1])
        incoming = self.engine.run_inbound()
        self.assertTrue(incoming[0], incoming[-1])

    def remote_value(self, name: str) -> str:
        return self.git._run(["show", f"main:{name}"], cwd=str(self.remote)).stdout

    def test_normal_import(self) -> None:
        self.publish("new")
        self.cycle()
        for name in self.paths:
            self.assertEqual((self.ha / name).read_text(), "value: new\n")

    def test_preview_must_not_consume_or_reverse_pending_changes(self) -> None:
        self.publish("new")
        self.engine.dry_run = True
        self.cycle()
        for name in self.paths:
            self.assertEqual((self.ha / name).read_text(), "value: old\n")
        self.engine.dry_run = False
        self.cycle()
        for name in self.paths:
            self.assertEqual(self.remote_value(name), "value: new\n")
            self.assertEqual((self.ha / name).read_text(), "value: new\n")

    def test_failed_push_retries_without_another_local_edit(self) -> None:
        name = self.paths[0]
        (self.ha / name).write_text("value: local\n", encoding="utf-8")
        with patch.object(self.git, "push", side_effect=GitError("offline")):
            self.assertFalse(self.engine.run_outbound()[0])
        self.cycle()
        self.assertEqual(self.remote_value(name), "value: local\n")

    def test_second_write_failure_rolls_back_and_can_retry(self) -> None:
        self.publish("new")
        real_copy = sync_engine.shutil.copy2

        def fail_second(src: str, dst: str) -> str:
            if Path(dst) == self.ha / self.paths[1]:
                raise OSError("simulated failed write")
            return real_copy(src, dst)

        with patch.object(sync_engine.shutil, "copy2", side_effect=fail_second):
            self.assertFalse(self.engine.run_inbound()[0])
        for name in self.paths:
            self.assertEqual((self.ha / name).read_text(), "value: old\n")
        self.cycle()
        for name in self.paths:
            self.assertEqual((self.ha / name).read_text(), "value: new\n")
            self.assertEqual(self.remote_value(name), "value: new\n")

    def test_remote_deletion_must_not_be_silently_republished(self) -> None:
        self.publish("new", remove_first=True)
        # An explicit conflict is also acceptable. Never silently resurrect a file.
        self.engine.run_inbound()
        self.engine.run_outbound()
        files = self.git._run(["ls-tree", "--name-only", "main"], cwd=str(self.remote))
        self.assertNotIn(self.paths[0], files.stdout.splitlines())
