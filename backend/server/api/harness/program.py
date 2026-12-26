"""One activation of a harness program: a child process speaking the runner protocol.

The program reads JSON lines on stdin, and writes its events on stdout as
lines that start with ``\\x1eLSA ``. Its other output is its own logging.
See ``deployment-runtime/PROTOCOL.md``, "The channel".
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import signal
from collections import deque
from typing import TYPE_CHECKING, Any

import meteorjson
import structlog

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Sequence

logger = structlog.stdlib.get_logger(__name__)

MARKER = b"\x1eLSA "
# An event line longer than this is the program misbehaving (PROTOCOL.md, "Limits").
LINE_LIMIT = 8 * 1024 * 1024
STDERR_TAIL_CHARS = 4000

# Exit codes the runtime documents (PROTOCOL.md, "Error codes and exit codes").
EXIT_LOCKED = 3


class Program:
    """A running activation. ``events()`` yields its protocol events until it exits."""

    def __init__(
        self,
        proc: asyncio.subprocess.Process,
        stdin: asyncio.StreamWriter,
        stdout: asyncio.StreamReader,
        stderr: asyncio.StreamReader,
    ) -> None:
        self.proc = proc
        self.parked = False
        # Sent `park`, and neither exited nor refused yet.
        self.parking = False
        # Set when a `park` is settled: the program exited, or refused it.
        self.park_settled = asyncio.Event()
        self._stdin = stdin
        self._stdout = stdout
        self._stderr_lines: deque[str] = deque(maxlen=50)
        self._stderr_task = asyncio.create_task(self._read_stderr(stderr))

    @classmethod
    async def start(
        cls,
        argv: Sequence[str],
        *,
        cwd: str,
        env: dict[str, str],
    ) -> Program:
        proc = await asyncio.create_subprocess_exec(
            *argv,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            cwd=cwd,
            env=env,
            # Its own process group, so a hard kill takes the SDK's processes too,
            # and the runtime can find what a crashed activation left running.
            start_new_session=True,
            limit=LINE_LIMIT,
        )
        if proc.stdin is None or proc.stdout is None or proc.stderr is None:
            raise RuntimeError("The harness program was started without pipes.")
        return cls(proc, proc.stdin, proc.stdout, proc.stderr)

    @property
    def stderr_tail(self) -> str:
        return "".join(self._stderr_lines)[-STDERR_TAIL_CHARS:]

    async def send(self, frame: dict[str, Any]) -> None:
        if self._stdin.is_closing():
            return
        self._stdin.write(json.dumps(frame, separators=(",", ":")).encode() + b"\n")
        # A program that has exited is the pump's to report.
        with contextlib.suppress(ConnectionError):
            await self._stdin.drain()

    async def events(self) -> AsyncIterator[dict[str, Any]]:
        while True:
            try:
                line = await self._stdout.readline()
            except ValueError:
                # Longer than LINE_LIMIT. readline has dropped what it buffered.
                logger.warning("Dropping an oversized line from the harness program")
                continue
            if not line:
                return
            if not line.startswith(MARKER):
                logger.info(
                    "harness program: %s",
                    line.decode(errors="replace").rstrip(),
                )
                continue
            try:
                event = meteorjson.loads(line[len(MARKER) :])
            except meteorjson.JSONDecodeError:
                logger.warning("Dropping a harness event that isn't JSON")
                continue
            if event.get("type") == "parked":
                self.parked = True
            yield event

    async def wait(self) -> int:
        code = await self.proc.wait()
        await asyncio.wait({self._stderr_task}, timeout=1)
        return code

    def shutdown(self, deadline_secs: float) -> None:
        """Ask the program to exit within ``deadline_secs``, without waiting.

        The runtime keeps running when its stdin closes, so the frame is what
        ends it; closing stdin after it flushes the frame.
        """
        if self._stdin.is_closing():
            return
        frame = {"type": "shutdown", "deadline_ms": int(deadline_secs * 1000)}
        self._stdin.write(json.dumps(frame, separators=(",", ":")).encode() + b"\n")
        self._stdin.close()

    def kill(self) -> None:
        """SIGKILL the program's process group."""
        with contextlib.suppress(ProcessLookupError, PermissionError):
            os.killpg(self.proc.pid, signal.SIGKILL)

    async def _read_stderr(self, stderr: asyncio.StreamReader) -> None:
        while line := await stderr.readline():
            text = line.decode(errors="replace")
            self._stderr_lines.append(text)
            logger.info("harness program stderr: %s", text.rstrip())
