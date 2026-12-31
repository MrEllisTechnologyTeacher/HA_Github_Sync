"""Receive small, fixed requests via the Supervisor app_stdin action."""
import json
import logging
import os
import select
import time
from collections import deque
from collections.abc import Callable
from typing import Optional

logger = logging.getLogger("ha_github_sync.commands")
COMMANDS = frozenset({"dry_run", "validate", "status", "sync", "export", "import"})
MAX_BYTES = 1024
PROOF_BYTES = 8192


def parse_command(data: bytes) -> Optional[str]:
    """Reject unknown fields. Never echo input or interpret commands as code."""
    try:
        payload = json.loads(data)
    except (ValueError, UnicodeError, RecursionError):
        return None
    if not isinstance(payload, dict) or set(payload) != {"command"}:
        return None
    name = payload["command"]
    return name if isinstance(name, str) and name in COMMANDS else None


class CommandReader:
    """Poll in the scheduler thread so automatic and manual operations serialize."""

    def __init__(self, fd: Optional[int], push: Optional[Callable[[str], None]] = None):
        self.push = push
        self.limit = PROOF_BYTES if push else MAX_BYTES
        self.fd = fd
        self.buffer = b""
        self.discard = False
        self.pending: deque[str] = deque()

    def _accept(self, line: bytes) -> None:
        if not line.strip():
            return
        if len(line) <= MAX_BYTES:
            name = parse_command(line)
            if name:
                self.pending.append(name)
                return
        if self.push and len(line) <= PROOF_BYTES:
            try:
                data = json.loads(line)
            except (ValueError, UnicodeError, RecursionError):
                data = None
            if (isinstance(data, dict) and set(data) == {"proof"}
                    and isinstance(data["proof"], str)):
                self.push(data["proof"])
                return
        logger.warning("Rejected invalid command")

    def _consume(self, chunk: bytes) -> None:
        self.buffer += chunk
        while b"\n" in self.buffer:
            line, self.buffer = self.buffer.split(b"\n", 1)
            if not self.discard:
                self._accept(line)
            self.discard = False
        if len(self.buffer) > self.limit:
            self.buffer = b""
            self.discard = True
            logger.warning("Rejected oversized command")
        if not self.discard and self.buffer.rstrip().endswith(b"}"):
            # Also accept a single complete object without a trailing newline.
            self._accept(self.buffer)
            self.buffer = b""

    def poll(self, timeout: float) -> Optional[str]:
        if self.pending:
            return self.pending.popleft()
        if self.fd is None:
            time.sleep(timeout)
            return None
        try:
            if not select.select([self.fd], [], [], timeout)[0]:
                return None
            chunk = os.read(self.fd, 4096)
        except (OSError, ValueError):
            logger.warning("Command input unavailable, scheduled sync remains active")
            chunk = b""
        if not chunk:
            self.fd = None
            return None
        self._consume(chunk)
        return self.pending.popleft() if self.pending else None


def schedule(reader: CommandReader, interval: int, execute: Callable[[str], None],
             stopping: Callable[[], bool],
             ready: Optional[Callable[[], bool]] = None) -> None:
    """Keep the original cadence. Manual requests do not reset the timer."""
    deadline = time.monotonic()
    while not stopping():
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            execute("sync")
            deadline = time.monotonic() + interval
            continue
        if ready and ready():
            execute("sync")
            continue
        request = reader.poll(min(remaining, 0.5))
        if request and not stopping():
            execute(request)
