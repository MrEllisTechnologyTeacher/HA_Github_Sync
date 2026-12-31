"""Use a real pipe for Supervisor input and fakes for scheduler time and Git."""
import os
import sys
import unittest
from contextlib import nullcontext
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock, call, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "ha-github-sync"))
from sync import commands, main  # noqa: E402


class InputTests(unittest.TestCase):
    def test_fragmented_and_batched_input(self) -> None:
        read, write = os.pipe()
        self.addCleanup(os.close, read)
        reader = commands.CommandReader(read)
        os.write(write, b'{"comm')
        self.assertIsNone(reader.poll(0))
        os.write(write, b'and":"validate"}\n{"command":"sync"}\n{"command":"status"}')
        os.close(write)
        self.assertEqual([reader.poll(0) for _ in range(3)], ["validate", "sync", "status"])
        self.assertIsNone(reader.poll(0))
        self.assertIsNone(reader.fd)

    def test_rejects_unknown_fields_and_untrusted_input(self) -> None:
        for line in [b"import", b"[]", b'{"command":{}}', b'{"command":"restart"}',
                     b'{"command":"import","branch":"other"}', b'{"command":null}',
                     b'{"command":"sync","dry_run":false}', b"\xff"]:
            self.assertIsNone(commands.parse_command(line))
        reader = commands.CommandReader(None)
        with self.assertLogs(commands.logger, "WARNING") as records:
            reader._consume(b"x" * 2048)
            reader._consume(b'{"command":"sync"}\n{"command":"private-example"}\n')
        self.assertNotIn("private-example", str(records.output))
        self.assertFalse(reader.pending)

    def test_manual_commands_do_not_postpone_schedule(self) -> None:
        reader, execute = Mock(), Mock()
        reader.poll.return_value = "status"
        with patch.object(commands.time, "monotonic", side_effect=[0, 0, 2, 10, 62, 63]):
            commands.schedule(reader, 60, execute, lambda: execute.call_count == 3)
        self.assertEqual(execute.call_args_list, [call("sync"), call("status"), call("sync")])


class CommandTests(unittest.TestCase):
    def setUp(self) -> None:
        root = self.enterContext(TemporaryDirectory())
        self.enterContext(patch.object(main, "LOCK_FILE", str(Path(root) / "lock")))
        self.engine = Mock(mode="bidirectional", dry_run=False)
        self.engine.git.preview.return_value = nullcontext()
        self.engine.run_outbound.return_value = (True, None, [], [])
        self.engine.run_inbound.return_value = (True, [], [])
        self.engine.status.data = {}

    def test_import_never_exports(self) -> None:
        main._execute(self.engine, "import")
        self.engine.run_outbound.assert_not_called()
        self.engine.run_inbound.assert_called_once()

    def test_export_never_imports(self) -> None:
        main._execute(self.engine, "export")
        self.engine.run_outbound.assert_called_once()
        self.engine.run_inbound.assert_not_called()

    def test_export_mode_blocks_manual_import(self) -> None:
        self.engine.mode = "export"
        main._execute(self.engine, "import")
        self.engine.git.init_or_clone.assert_not_called()
        main._execute(self.engine, "sync")
        self.engine.run_inbound.assert_not_called()

    def test_dry_run_is_sticky_if_configured_and_temporary_otherwise(self) -> None:
        flags = []
        self.engine.run_inbound.side_effect = lambda: (
            flags.append(self.engine.dry_run) is None, [], []
        )
        main._execute(self.engine, "dry_run")
        main._execute(self.engine, "sync")
        self.engine.dry_run = True
        main._execute(self.engine, "import")
        self.assertEqual(flags, [True, False, True])
        self.assertTrue(self.engine.dry_run)

    def test_status_and_validation_are_local(self) -> None:
        self.engine.validate_local.return_value = 2
        main._execute(self.engine, "status")
        main._execute(self.engine, "validate")
        self.engine.git.init_or_clone.assert_not_called()
        self.engine.validate_local.assert_called_once()

    def test_failed_export_stops_cycle_and_releases_lock(self) -> None:
        self.engine.run_outbound.return_value = (False, None, [], ["test failure"])
        main._execute(self.engine, "sync")
        self.engine.run_inbound.assert_not_called()
        self.assertIsNone(main._lock)

    def test_busy_lock_prevents_overlap(self) -> None:
        self.assertTrue(main._acquire_lock())
        self.addCleanup(main._release_lock)
        main._execute(self.engine, "sync")
        self.engine.git.init_or_clone.assert_not_called()
