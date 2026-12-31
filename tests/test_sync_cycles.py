"""Exercise complete sync cycles with disposable repositories and no network."""

import os
import sys
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "ha-github-sync"))
from sync import main, status, sync_engine, transaction  # noqa: E402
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

    def run_command(self, command: str = "sync") -> dict[str, object]:
        root = self.repo.parent
        with patch.object(main, "LOCK_FILE", str(root / "lock")), \
                patch.object(status, "STATUS_FILE", str(root / "status.json")), \
                patch.object(self.git, "init_or_clone", return_value=False):
            self.engine.status = status.StatusTracker()
            main._execute(self.engine, command)
            return status.StatusTracker().data

    def test_idle_sync_clears_resolved_conflict_after_restart(self) -> None:
        path = self.ha / self.paths[0]
        path.unlink()
        self.assertTrue(self.run_command()["conflict_state"])
        path.write_text("value: old\n")
        self.assertTrue(self.run_command("dry_run")["conflict_state"])
        self.assertTrue(self.run_command("import")["conflict_state"])
        result = self.run_command()
        self.assertEqual(result["apply_result"], "no_changes")
        self.assertFalse(result["conflict_state"])
        self.assertEqual(result["errors"], [])
        self.assertEqual(result["last_success"], result["last_sync"])
        self.assertIsNone(result.get("last_export"))
        self.assertIsNone(result.get("last_import"))

    def test_idle_sync_preserves_previous_transfer(self) -> None:
        (self.ha / self.paths[0]).write_text("value: local\n")
        published = self.run_command()
        self.assertEqual(published["apply_result"], "published")
        idle = self.run_command()
        self.assertEqual(idle["apply_result"], "no_changes")
        self.assertEqual(idle["last_export"], published["last_export"])
        self.assertEqual(idle["last_commit"], published["last_commit"])
        self.assertEqual(idle["changed_files"], [])

    def test_idle_outbound_does_not_hide_import_result(self) -> None:
        self.publish("new")
        self.assertEqual(self.run_command()["apply_result"], "applied")
        self.publish("removed", remove_first=True)
        self.assertEqual(self.run_command()["apply_result"], "import_failed")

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
        real_copy = transaction.replace_file

        def fail_second(src: Path, dst: Path) -> None:
            if Path(dst) == self.ha / self.paths[1]:
                raise OSError("simulated failed write")
            real_copy(src, dst)

        with patch.object(transaction, "replace_file", side_effect=fail_second):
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

    def test_preview_preserves_local_checkout_and_remote_tracking_ref(self) -> None:
        name = self.paths[0]
        before = self.git.revision(self.git.upstream)
        self.engine.dry_run = True
        (self.ha / name).write_text("value: local\n")
        self.cycle()
        self.assertEqual(self.remote_value(name), "value: old\n")
        self.assertEqual((self.repo / name).read_text(), "value: old\n")
        self.assertTrue(self.git.clean())
        (self.ha / name).write_text("value: old\n")
        self.publish("upstream")
        self.cycle()
        self.assertEqual(self.git.current_commit(), before)
        self.assertEqual(self.git.revision(self.git.upstream), before)

    def test_conflicting_changes_block_both_directions(self) -> None:
        name = self.paths[0]
        before = self.git.current_commit()
        (self.ha / name).write_text("value: local\n")
        self.publish("upstream")
        self.assertFalse(self.engine.run_outbound()[0])
        self.assertFalse(self.engine.run_inbound()[0])
        self.assertEqual(self.git.current_commit(), before)
        self.assertEqual((self.ha / name).read_text(), "value: local\n")
        self.assertEqual(self.remote_value(name), "value: upstream\n")

    def test_local_removal_needs_review(self) -> None:
        (self.ha / self.paths[0]).unlink()
        self.assertFalse(self.engine.run_outbound()[0])
        self.assertTrue(self.engine.status.record_sync.call_args.kwargs["conflict_state"])
        self.assertEqual(self.remote_value(self.paths[0]), "value: old\n")

    def test_invalid_inbound_never_advances_checkout(self) -> None:
        self.publish("[")
        before = self.git.current_commit()
        self.assertFalse(self.engine.run_inbound()[0])
        self.assertEqual(self.git.current_commit(), before)
        self.assertEqual((self.ha / self.paths[0]).read_text(), "value: old\n")
        self.publish("corrected")
        self.cycle()
        self.assertEqual((self.ha / self.paths[0]).read_text(), "value: corrected\n")

    def test_interrupted_apply_recovers_before_export(self) -> None:
        self.publish("new")
        original = transaction.replace_file

        def interrupt(src: Path, dst: Path) -> None:
            if dst == self.ha / self.paths[1]:
                raise KeyboardInterrupt
            original(src, dst)

        with patch.object(transaction, "replace_file", side_effect=interrupt):
            with self.assertRaises(KeyboardInterrupt):
                self.engine.run_inbound()
        self.assertTrue(self.engine.transaction.journal.exists())
        self.assertEqual((self.ha / self.paths[0]).read_text(), "value: new\n")
        self.assertEqual((self.ha / self.paths[1]).read_text(), "value: old\n")
        self.assertTrue(self.engine.run_outbound()[0])
        self.assertFalse(self.engine.transaction.journal.exists())
        self.assertEqual((self.ha / self.paths[0]).read_text(), "value: old\n")
        self.cycle()
        self.assertEqual((self.ha / self.paths[1]).read_text(), "value: new\n")

    def test_rollback_never_replaces_concurrent_edits(self) -> None:
        self.publish("new")
        original = transaction.replace_file
        first = self.ha / self.paths[0]

        def edit(src: Path, dst: Path) -> None:
            if dst == self.ha / self.paths[1]:
                first.write_text("value: user\n")
                raise OSError("write interrupted")
            original(src, dst)

        with patch.object(transaction, "replace_file", side_effect=edit):
            self.assertFalse(self.engine.run_inbound()[0])
        self.assertFalse(self.engine.run_outbound()[0])
        self.assertEqual(first.read_text(), "value: user\n")
        self.assertTrue(self.engine.transaction.journal.exists())

    def test_runtime_auth_replaces_old_remote_without_persisting_token(self) -> None:
        self.git._run(["remote", "set-url", "origin", "https://old@invalid.example/demo"])
        self.git._run(["remote", "set-url", "--push", "origin", "https://old@invalid.example"])
        self.git.init_or_clone()
        self.assertEqual(self.git._run(["remote", "get-url", "--push", "origin"]).stdout.strip(),
                         self.git.url)
        cfg = (self.repo / ".git/config").read_text()
        self.assertNotIn("old@", cfg)
        self.assertNotIn("x-access-token:", cfg)
        self.assertNotIn("HA_SYNC_TOKEN", cfg)

    def test_exclusions_symlinks_and_inbound_policy(self) -> None:
        for name in ["../x", ".git/config", "secrets.yaml", "nested/secrets.yaml",
                     "/absolute", ".storage/core", "packages/.storage/core"]:
            self.assertFalse(Validator("x", [], []).is_path_allowed(name))
        name = self.ha / self.paths[0]
        name.unlink()
        name.symlink_to(self.ha / self.paths[1])
        self.assertFalse(self.engine.run_outbound()[0])
        self.assertFalse(self.engine._permitted("custom_components/demo/__init__.py"))
        self.assertFalse(self.engine._permitted("custom_components/demo/config.yaml"))
        self.engine.inbound_paths = ["automations.yaml"]
        self.publish("new")
        self.assertFalse(self.engine.run_inbound()[0])
        self.assertEqual(self.remote_value(self.paths[1]), "value: new\n")

    def test_explicit_credentials_block_publication_without_logging_values(self) -> None:
        name = self.paths[0]
        fake = "example-placeholder-1234"
        (self.ha / name).write_text(f"password: {fake}\n")
        self.engine.validate_on_sync = False
        result = self.engine.run_outbound()
        self.assertFalse(result[0])
        self.assertNotIn(fake, repr(result))
        self.assertEqual(self.remote_value(name), "value: old\n")
        self.assertTrue(self.git.clean())
        (self.ha / name).write_text("password: !secret example_password\n")
        self.engine.validate_on_sync = True
        self.cycle()
        self.assertEqual(self.remote_value(name), "password: !secret example_password\n")

    def test_fresh_export_to_empty_repository(self) -> None:
        empty = self.remote.parent / "empty.git"
        self.git._run(["init", "--bare", "-b", "main", str(empty)])
        self.git.repo_dir = str(empty.parent / "empty-clone")
        self.git._run(["clone", str(empty), self.git.repo_dir], cwd=str(empty.parent))
        self.assertTrue(self.engine.run_outbound()[0])
        self.assertEqual(self.git.distance(), (0, 0))
        self.assertTrue(self.git.current_commit())

    def test_invalid_local_yaml_can_be_corrected(self) -> None:
        name = self.paths[0]
        (self.ha / name).write_text("value: [\n")
        self.assertFalse(self.engine.run_outbound()[0])
        self.assertTrue(self.git.clean())
        (self.ha / name).write_text("value: corrected\n")
        self.cycle()
        self.assertEqual(self.remote_value(name), "value: corrected\n")

    def test_status_uses_installed_version(self) -> None:
        from sync import status
        from sync.version import APP_VERSION
        file = self.remote.parent / "status.json"
        file.write_text('{"addon_version": "0.0.1"}')
        with patch.object(status, "STATUS_FILE", str(file)):
            self.assertEqual(status.StatusTracker().data["addon_version"], APP_VERSION)

    def test_failed_commit_leaves_clean_checkout_and_retries(self) -> None:
        name = self.paths[0]
        (self.ha / name).write_text("value: local\n")
        with patch.object(self.git, "commit", side_effect=GitError("simulated")):
            self.assertFalse(self.engine.run_outbound()[0])
        self.assertTrue(self.git.clean())
        self.assertEqual((self.repo / name).read_text(), "value: old\n")
        self.cycle()
        self.assertEqual(self.remote_value(name), "value: local\n")

    def test_diverged_repositories_never_force_push(self) -> None:
        name = self.paths[0]
        (self.ha / name).write_text("value: local\n")
        with patch.object(self.git, "push", side_effect=GitError("offline")):
            self.assertFalse(self.engine.run_outbound()[0])
        self.publish("another")
        self.assertFalse(self.engine.run_outbound()[0])
        self.assertFalse(self.engine.run_inbound()[0])
        self.assertEqual(self.remote_value(name), "value: another\n")
        self.assertEqual((self.ha / name).read_text(), "value: local\n")

    def test_inbound_credentials_rejected_before_apply(self) -> None:
        self.publish("foo\npassword: example-placeholder")
        before = self.git.current_commit()
        result = self.engine.run_inbound()
        self.assertFalse(result[0])
        self.assertNotIn("example-placeholder", str(result))
        self.assertEqual(self.git.current_commit(), before)
        self.assertEqual((self.ha / self.paths[0]).read_text(), "value: old\n")

    def test_ignored_local_runtime_file_not_staged(self) -> None:
        (self.repo / ".git/info/exclude").write_text("scratch.yaml\n")
        (self.ha / "scratch.yaml").write_text("state: ignored\n")
        self.paths.append("scratch.yaml")
        (self.ha / self.paths[0]).write_text("value: updated\n")
        self.cycle()
        self.assertNotIn("scratch.yaml", self.git.paths("HEAD"))
        self.assertTrue(self.git.clean())

    def test_nonpermitted_remote_edit_does_not_leak_into_next_export(self) -> None:
        self.engine.inbound_paths = ["automations.yaml"]
        self.publish("blocked")
        self.assertFalse(self.engine.run_inbound()[0])
        self.assertTrue(self.engine.status.record_sync.call_args.kwargs["conflict_state"])
        self.assertTrue(self.engine.run_outbound()[0])
        self.assertEqual(self.remote_value(self.paths[1]), "value: blocked\n")
        self.assertEqual((self.ha / self.paths[0]).read_text(), "value: old\n")

    def test_remote_rewind_does_not_republish_old_tip(self) -> None:
        before = self.git.current_commit()
        self.publish("upstream")
        self.cycle()
        self.git._run(["update-ref", "refs/heads/main", before], cwd=str(self.remote))
        for _ in range(2):
            self.assertFalse(self.engine.run_outbound()[0])
            self.assertEqual(self.remote_value(self.paths[0]), "value: old\n")

    def test_recovery_rejects_a_missing_original(self) -> None:
        self.publish("new")
        with patch.object(self.git, "fast_forward_merge", side_effect=KeyboardInterrupt):
            with self.assertRaises(KeyboardInterrupt):
                self.engine.run_inbound()
        journal = self.engine.transaction.journal
        (journal / "old" / self.paths[0]).unlink()
        self.assertFalse(self.engine.run_outbound()[0])
        self.assertTrue(journal.exists())
        for name in self.paths:
            self.assertEqual((self.ha / name).read_text(), "value: new\n")

    def test_new_file_removed_on_merge_failure(self) -> None:
        name = "scenes.yaml"
        self.paths.append(name)
        self.publish("new")
        with patch.object(self.git, "fast_forward_merge", side_effect=GitError("merge failed")):
            self.assertFalse(self.engine.run_inbound()[0])
        self.assertFalse((self.ha / name).exists())
        self.cycle()
        self.assertEqual((self.ha / name).read_text(), "value: new\n")

    def test_runtime_helper_is_scoped_to_expected_repository(self) -> None:
        def ask(repo: str) -> str:
            result = self.git._run(
                ["credential", "fill"], check=False, env_extra=self.git._auth(),
                stdin=f"protocol=https\nhost=example.invalid\npath={repo}\n\n",
            )
            return result.stdout
        self.assertIn("password=unused", ask("unused"))
        self.assertNotIn("password=unused", ask("elsewhere"))
        self.assertNotIn("unused", self.git._redact("failure: unused"))

    def test_local_validation_checks_yaml_even_when_sync_checks_disabled(self) -> None:
        self.engine.validate_on_sync = False
        self.assertEqual(self.engine.validate_local(), 2)
        (self.ha / self.paths[0]).write_text("value: [\n")
        with self.assertRaises(ValueError):
            self.engine.validate_local()
        self.assertTrue(self.git.clean())
