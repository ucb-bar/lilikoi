"""Connect to a board's daemon, spawning it on first use.

`request` is the blocking client behind the CLI; `request_async` is the same wire protocol for
asyncio callers such as fl-agent's LilikoiBoardBackend, which keeps one agent process talking
to the daemon without spawning a CLI per operation."""

import asyncio
import json
import os
import socket
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

from .daemon import paths_for
from .errors import LilikoiError

SPAWN_TIMEOUT = 8.0
SPAWN_POLL = 0.05


def _connect(path: Path) -> socket.socket | None:
    client = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        client.connect(str(path))
    except (FileNotFoundError, ConnectionRefusedError):
        client.close()
        return None
    return client


def _spawn(mcu_id: str, run_dir: Path) -> None:
    run_dir.mkdir(parents=True, exist_ok=True)
    log = paths_for(mcu_id, run_dir)["log"].open("ab")
    # The daemon must import exactly the lilikoi this client came from, independent of how the
    # interpreter finds packages (editable installs rely on .pth files that macOS can hide).
    package_root = str(Path(__file__).resolve().parents[1])
    env = dict(os.environ)
    env["PYTHONPATH"] = os.pathsep.join(filter(None, [package_root, env.get("PYTHONPATH")]))
    # Fully detached: fl-agent kills the CLI's process group on timeout, and the daemon
    # (with its uart_tsi child) must survive that.
    subprocess.Popen(
        [sys.executable, "-m", "lilikoi.daemon", "--mcu", mcu_id, "--run-dir", str(run_dir)],
        stdin=subprocess.DEVNULL,
        stdout=log,
        stderr=log,
        env=env,
        start_new_session=True,
        close_fds=True,
    )
    log.close()


def _encode(op: str, args: dict[str, Any], settings: dict[str, Any]) -> bytes:
    return (json.dumps({"op": op, "args": args, "settings": settings}) + "\n").encode()


def _decode(raw: bytes) -> Any:
    if not raw:
        raise LilikoiError("DAEMON_CLOSED", "daemon closed the connection without replying")
    reply = json.loads(raw)
    if not reply.get("ok"):
        raise LilikoiError(reply.get("code", "ERROR"), reply.get("message", ""), **(reply.get("details") or {}))
    return reply.get("result")


def _unavailable(mcu_id: str, run_dir: Path) -> LilikoiError:
    return LilikoiError("DAEMON_UNAVAILABLE", f"daemon did not start; see {paths_for(mcu_id, run_dir)['log']}")


def request(mcu_id: str, run_dir: Path, op: str, args: dict[str, Any], settings: dict[str, Any]) -> Any:
    path = paths_for(mcu_id, run_dir)["socket"]
    client = _connect(path)
    if client is None:
        _spawn(mcu_id, run_dir)
        deadline = time.monotonic() + SPAWN_TIMEOUT
        while client is None and time.monotonic() < deadline:
            time.sleep(SPAWN_POLL)
            client = _connect(path)
        if client is None:
            raise _unavailable(mcu_id, run_dir)
    with client:
        client.sendall(_encode(op, args, settings))
        chunks = []
        while True:
            chunk = client.recv(65536)
            if not chunk:
                break
            chunks.append(chunk)
    return _decode(b"".join(chunks))


async def _open(path: Path) -> tuple[asyncio.StreamReader, asyncio.StreamWriter] | None:
    try:
        return await asyncio.open_unix_connection(str(path))
    except (FileNotFoundError, ConnectionRefusedError):
        return None


async def request_async(
    mcu_id: str, run_dir: Path, op: str, args: dict[str, Any], settings: dict[str, Any]
) -> Any:
    """Same as `request`, for asyncio callers.  Cancelling the awaiting task closes the socket;
    the daemon finishes the operation on its own (a cancelled wait_for_completion does not stop
    the run; call stop for that)."""
    path = paths_for(mcu_id, run_dir)["socket"]
    stream = await _open(path)
    if stream is None:
        _spawn(mcu_id, run_dir)
        deadline = time.monotonic() + SPAWN_TIMEOUT
        while stream is None and time.monotonic() < deadline:
            await asyncio.sleep(SPAWN_POLL)
            stream = await _open(path)
        if stream is None:
            raise _unavailable(mcu_id, run_dir)
    reader, writer = stream
    try:
        writer.write(_encode(op, args, settings))
        await writer.drain()
        raw = await reader.read()
    finally:
        writer.close()
        try:
            await writer.wait_closed()
        except OSError:
            pass
    return _decode(raw)
