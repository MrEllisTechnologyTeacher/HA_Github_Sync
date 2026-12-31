"""Cover real filesystem notifications and offline verification of signed requests."""
import json
import sys
import time
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock, patch

import jwt
from cryptography.hazmat.primitives.asymmetric import rsa
from watchdog.events import FileModifiedEvent, FileMovedEvent

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "ha-github-sync"))
from sync import commands, events  # noqa: E402
from sync.validator import Validator  # noqa: E402


class WatchTests(unittest.TestCase):
    def setUp(self):
        tmp = self.enterContext(TemporaryDirectory())
        self.engine = Mock(root=Path(tmp) / "ha", repo=Path(tmp) / "repo", mode="bidirectional")
        self.engine.root.mkdir()
        self.engine.repo.mkdir()
        self.engine.validator = Validator(str(self.engine.root), ["scripts.yaml", "packages"],
                                          ["packages/retired"])
        self.live = self.engine.root / "scripts.yaml"
        self.changes = events.Changes(self.engine)

    def test_actual_watcher_and_atomic_replacement(self):
        with events.observing(self.engine, True, "") as changes:
            self.assertIsNotNone(changes)
            temp = self.engine.root / "temporary"
            temp.write_text("hello: true")
            temp.replace(self.live)
            deadline = time.monotonic() + 5
            while time.monotonic() < deadline and changes.first is None:
                time.sleep(.05)
            self.assertIn("scripts.yaml", changes.paths)
            self.assertFalse(changes.ready())

    def test_watch_filters_then_batches(self):
        for name in ["secrets.yaml", ".storage/test", "packages/retired/a", "other.yaml"]:
            self.changes.on_any_event(FileModifiedEvent(str(self.engine.root / name)))
        self.assertIsNone(self.changes.first)
        self.live.write_text("hello: true")
        with patch.object(events.time, "monotonic", side_effect=[0, 26, 30, 55, 56]):
            self.changes.on_any_event(FileMovedEvent(str(self.live) + ".tmp", str(self.live)))
            self.changes.on_any_event(FileModifiedEvent(str(self.live)))
            self.assertFalse(self.changes.ready())
            self.assertFalse(self.changes.ready())
            self.assertTrue(self.changes.ready())
            self.assertFalse(self.changes.ready())

    def test_import_echo_and_deletions(self):
        self.live.write_text("hello: true")
        (self.engine.repo / self.live.name).write_text("hello: true")
        with patch.object(events.time, "monotonic", side_effect=[0, 31, 50, 81]):
            self.changes.on_any_event(FileModifiedEvent(str(self.live)))
            self.assertFalse(self.changes.ready())
            self.live.unlink()
            self.changes.on_any_event(FileMovedEvent(str(self.live), str(self.live) + ".tmp"))
            self.assertTrue(self.changes.ready())

    def test_notification_and_timer_both_run(self):
        reader, execute = Mock(), Mock()
        reader.poll.return_value = None
        with patch.object(commands.time, "monotonic", side_effect=[0, 0, 1, 41, 86401, 86402]):
            commands.schedule(reader, 86400, execute, lambda: execute.call_count == 3,
                              lambda: True)
        self.assertEqual(execute.call_count, 3)
        reader.poll.assert_not_called()


class SignedPushTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.key = rsa.generate_private_key(public_exponent=65537, key_size=2048)

    def setUp(self):
        self.hook = events.PushVerifier("https://github.com/example/Config.git", "main", "123")
        self.hook.keys = Mock()
        self.hook.keys.get_signing_key_from_jwt.return_value.key = self.key.public_key()
        ref = "refs/heads/main"
        now = int(time.time())
        self.claims = dict(iss=events.ISSUER, sub="repo:example/Config:ref:" + ref,
                           aud="ha-github-sync-123", ref=ref, repository="example/Config",
                           repository_id="123", jti="unique", sha="a"*40, iat=now,
                           exp=now+300, nbf=now-5, event_name="push",
                           workflow_ref="example/Config/" + events.WORKFLOW + "@" + ref)

    def sign(self, **kwargs):
        return jwt.encode({**self.claims, **kwargs}, self.key, algorithm="RS256",
                          headers={"kid": "offline"})

    def test_valid_and_replay(self):
        proof = self.sign()
        self.assertEqual(self.hook.verify(proof), "a"*40)
        self.assertIsNone(self.hook.verify(proof))

    def test_bad_signature_or_missing_claim(self):
        proof = self.sign()
        self.hook.keys.get_signing_key_from_jwt.return_value.key = rsa.generate_private_key(
            public_exponent=65537, key_size=2048).public_key()
        self.assertIsNone(self.hook.verify(proof))
        self.hook.keys.get_signing_key_from_jwt.return_value.key = self.key.public_key()
        del self.claims["exp"]
        self.assertIsNone(self.hook.verify(self.sign()))

    def test_wrong_identity_and_expiration(self):
        for name, value in dict(ref="refs/heads/test", event_name="pull_request", exp=1,
                                aud="another-app", iss="other", repository_id="999",
                                repository="example/fork", workflow_ref="other", iat=1).items():
            with self.subTest(name=name):
                self.assertIsNone(self.hook.verify(self.sign(**{name: value})))

    def test_relay_cannot_inject_command(self):
        push = Mock()
        reader = commands.CommandReader(None, push)
        reader._consume(b'{"proof":{"command":"import"}}\n{"proof":"bad","command":"sync"}\n')
        push.assert_not_called()
        self.assertFalse(reader.pending)
        proof = self.sign(padding="X"*2900)
        packet = json.dumps({"proof": proof}).encode()
        reader._consume(packet[:4096])
        reader._consume(packet[4096:])
        push.assert_called_once_with(proof)

    def test_same_sha_skipped_and_different_sha_triggers(self):
        engine = Mock()
        changes = events.Changes(engine, self.hook)
        engine.git.current_commit.return_value = "a"*40
        changes.push(self.sign())
        changes.due = 0
        self.assertFalse(changes.ready())
        changes.push(self.sign(sha="b"*40, jti="second"))
        changes.due = 0
        self.assertTrue(changes.ready())
        self.assertFalse(changes.ready())


class ExampleTests(unittest.TestCase):
    def test_notification_examples_parse(self):
        import subprocess
        import yaml
        base = Path(__file__).resolve().parents[1]
        workflow = base / "ha-config-template" / events.WORKFLOW
        job = yaml.safe_load(workflow.read_text())["jobs"]["notify"]
        subprocess.run(["bash", "-n"], input=job["steps"][0]["run"], text=True, check=True)
        relay = yaml.safe_load((base / "ha-github-sync/examples/signed-push.yaml").read_text())
        self.assertEqual(list(relay["actions"][0]["data"]["input"]), ["proof"])
