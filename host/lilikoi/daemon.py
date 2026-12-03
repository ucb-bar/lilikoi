"""Per-board daemon.  Holds the two things that cannot survive a process boundary: the
open RP2350 serial port and the running uart_tsi child.  Every CLI call is one JSON
request over a Unix socket; the first call spawns the daemon if it is not running."""

import argparse
import asyncio
import base64
import fcntl
import hashlib
import json
import logging
import os
import re
import shutil
import sys
import tempfile
import time
from pathlib import Path
from typing import Any

from . import openocd
from .console import ConsoleReader
from .errors import LilikoiError
from .mcu import McuLink, resolve_port
from .settings import Settings
from .tsi import TsiRun, build_argv

logger = logging.getLogger("lilikoi.daemon")

ELF_MAGIC = b"\x7fELF"
MAX_SOCKET_PATH = 100
VCORE_RAILS = ("vcore0", "vcore1", "vcore2")
RESET_PULSE_MS = "50"
RAIL_SETTLE_SECONDS = 0.05


def safe_name(identifier: str) -> str:
    return re.sub(r"[^A-Za-z0-9_.-]", "_", identifier)


def paths_for(mcu_id: str, run_dir: Path) -> dict[str, Path]:
    base = run_dir / safe_name(mcu_id)
    socket_path = base.with_suffix(".sock")
    if len(str(socket_path).encode()) > MAX_SOCKET_PATH:
        # macOS caps AF_UNIX paths at 104 bytes; deep run dirs (pytest, nested app support)
        # exceed it.  Keep the socket short and deterministic; everything else stays put.
        digest = hashlib.sha256(str(socket_path).encode()).hexdigest()[:16]
        socket_path = Path(tempfile.gettempdir()) / f"lilikoi-{digest}.sock"
    return {
        "socket": socket_path,
        "lock": base.with_suffix(".lock"),
        "log": base.with_suffix(".log"),
        "tsi_log": base.with_suffix(".uart_tsi.log"),
        "console_log": base.with_suffix(".console.log"),
    }


class Board:
    def __init__(self, mcu_id: str, run_dir: Path) -> None:
        self.mcu_id = mcu_id
        self.paths = paths_for(mcu_id, run_dir)
        self._mcu: McuLink | None = None
        self._mcu_port: str | None = None
        self._mcu_lock = asyncio.Lock()
        self._op_lock = asyncio.Lock()
        self._run: TsiRun | None = None
        self._console: ConsoleReader | None = None
        self._staged_elf: Path | None = None
        self.shutdown = asyncio.Event()

    # ---- RP2350 link --------------------------------------------------------

    async def mcu(self, settings: Settings, command: str, *args: object, timeout: float = 2.0) -> dict[str, str]:
        async with self._mcu_lock:
            if self._mcu is None:
                port = await asyncio.to_thread(resolve_port, self.mcu_id)
                link = McuLink(port, settings.mcu_baud)
                await asyncio.to_thread(link.open)
                self._mcu, self._mcu_port = link, port
            try:
                return await asyncio.to_thread(self._mcu.request, command, *args, timeout=timeout)
            except LilikoiError as error:
                if error.code in ("MCU_IO", "MCU_TIMEOUT"):
                    # Reopen on the next call; the board may have re-enumerated.
                    self._mcu.close()
                    self._mcu = None
                raise

    # ---- BoardBackend operations -------------------------------------------

    async def discover(self, settings: Settings, args: dict[str, Any]) -> dict[str, str]:
        async with self._op_lock:
            info = await self.mcu(settings, "info")
            scan = await self.mcu(settings, "scan")
            done = await self.mcu(settings, "fpga", "done")
            power = await self.mcu(settings, "power", "status")
            coresel = await self.mcu(settings, "coresel", "get")
        result: dict[str, str] = {"backend": "lilikoi", "mcu_port": self._mcu_port or ""}
        result.update(info)
        result.update({f"i2c_{k}": v for k, v in scan.items()})
        result["fpga_done"] = done.get("done", "?")
        result.update({f"power_{k}": v for k, v in power.items()})
        result.update({f"coresel_{k}": v for k, v in coresel.items()})
        result["openocd"] = await openocd.version(settings.openocd)
        result["uart_tsi"] = "found" if shutil.which(settings.uart_tsi) else "missing"
        result["tsi_tty"] = settings.tsi_tty or ""
        return {k: str(v) for k, v in result.items()}

    async def power_on(self, settings: Settings, args: dict[str, Any]) -> None:
        """Must leave an already-programmed FPGA alone: resets, CORE_SEL, rail enables, checks."""
        async with self._op_lock:
            await self.mcu(settings, "ping")
            await self.mcu(settings, "reset", "fpga", "release")
            await self.mcu(settings, "reset", "chip", "release")
            # CORE_SEL decides whether VCORE1/2 come from their own regulators or from PMIC0.
            for index, source in enumerate(settings.core_sel[:2]):
                if source:
                    await self.mcu(settings, "coresel", "set", index + 1, source)
            coresel = await self.mcu(settings, "coresel", "get")
            # Only the regulators that actually feed something get enabled; an unselected
            # regulator is held off so its body-diode path cannot fight the selected one.
            wanted = ["vio", "vcore0"] + [f"vcore{n}" for n in (1, 2) if coresel.get(f"vcore{n}_src") == "own"]
            unused = [f"vcore{n}" for n in (1, 2) if f"vcore{n}" not in wanted]
            if unused:
                await self.mcu(settings, "power", "off", ",".join(unused))
            status = await self.mcu(settings, "power", "on", ",".join(wanted))
            switched_off = [rail for rail in wanted if status.get(f"{rail}_en") != "1"]
            if switched_off:
                raise LilikoiError(
                    "RAIL_SWITCHED_OFF",
                    f"enable held low by a DIP switch (SW6/SW17): {', '.join(switched_off)}",
                    status=status,
                )
            await asyncio.sleep(RAIL_SETTLE_SECONDS)
            # Snapshot first so power_off restores the rail's power-on value, not our setpoint.
            await self.mcu(settings, "rail", "snapshot")
            if settings.vcore0_mv is not None:
                limits = settings.rail_limits[0] if settings.rail_limits else None
                if limits is None:
                    raise LilikoiError("NO_RAIL_LIMITS", "vcore0_mv needs rail_limits for rail 0")
                await self.mcu(settings, "rail", "set", 0, settings.vcore0_mv, limits[0], limits[1])
                await asyncio.sleep(RAIL_SETTLE_SECONDS)
            scan = await self.mcu(settings, "scan")
            # A regulator we just switched off is in shutdown and absent from the I2C bus
            # (TPS6286x behaviour, seen on the first board), so only the enabled ones must answer.
            missing = [rail for rail in VCORE_RAILS if rail not in unused and scan.get(rail) != "1"]
            if missing:
                raise LilikoiError("PMIC_MISSING", f"regulators not responding: {', '.join(missing)}", scan=scan)
            sense = await self.mcu(settings, "sense", "all", timeout=5)
            logger.info("power_on: coresel %s; power %s; sense %s", coresel, status, sense)

    async def power_off(self, settings: Settings, args: dict[str, Any]) -> None:
        """Reset the platform: stop execution, restore rails, pulse both resets."""
        async with self._op_lock:
            await self._stop_run()
            errors: list[str] = []
            # Only regulators that are enabled are on the I2C bus; a disabled one has nothing
            # to restore (power_on re-snapshots whatever it wakes up with when re-enabled).
            status = await self.mcu(settings, "power", "status")
            for n in range(len(VCORE_RAILS)):
                if status.get(f"vcore{n}_en") != "1":
                    continue
                try:
                    await self.mcu(settings, "rail", "restore", n)
                except LilikoiError as error:
                    errors.append(f"rail {n} restore: {error.code} {error.message}")
            await self.mcu(settings, "reset", "chip", "pulse", RESET_PULSE_MS)
            await self.mcu(settings, "reset", "fpga", "pulse", RESET_PULSE_MS)
            # Chip rails off (vcore2, vcore1, vcore0, then vio).  FPGA power is not ours.
            await self.mcu(settings, "power", "off", "all")
            self._staged_elf = None
            if errors:
                raise LilikoiError("POWER_OFF_INCOMPLETE", "; ".join(errors))

    async def set_voltage(self, settings: Settings, args: dict[str, Any]) -> dict[str, str]:
        rail = int(args["rail"])
        millivolts = round(float(args["volts"]) * 1000)
        limits = settings.rail_limits[rail] if rail < len(settings.rail_limits) else None
        if limits is None:
            raise LilikoiError("NO_RAIL_LIMITS", f"no chip voltage limits configured for rail {rail}")
        async with self._op_lock:
            if rail in (1, 2):
                coresel = await self.mcu(settings, "coresel", "get")
                if coresel.get(f"vcore{rail}_src") != "own":
                    raise LilikoiError(
                        "RAIL_SHARED",
                        f"vcore{rail} is fed from PMIC0 (rail 0), so its own regulator is idle; "
                        f"set core_sel to own for this rail or change rail 0",
                        coresel=coresel,
                    )
            return await self.mcu(settings, "rail", "set", rail, millivolts, limits[0], limits[1])

    async def read_voltage(self, settings: Settings, args: dict[str, Any]) -> float:
        # Channels: 0-2 VCORE0-2 at the load, 3 VIO, 4-6 PMIC0-2 regulator outputs, 7 VIO LDO.
        async with self._op_lock:
            values = await self.mcu(settings, "sense", "v", int(args["channel"]))
        return float(values["mv"]) / 1000

    async def read_current(self, settings: Settings, args: dict[str, Any]) -> float:
        # Channels: 0-2 VCORE0-2, 3 VIO (5 mOhm shunts, PAC1952).
        async with self._op_lock:
            values = await self.mcu(settings, "sense", "i", int(args["channel"]))
        return float(values["ma"]) / 1000

    async def set_frequency(self, settings: Settings, args: dict[str, Any]) -> None:
        # STANDIN(clock-source): no frequency control path exists yet (FPGA PLL or external
        # clock generator).  Shmoo frequency axes will fail explicitly until this lands.
        raise LilikoiError("UNSUPPORTED", "set_frequency has no hardware path yet")

    async def program_fpga(self, settings: Settings, args: dict[str, Any]) -> dict[str, str]:
        bitstream = Path(args["bitstream"])
        if not bitstream.is_file():
            raise LilikoiError("NO_BITSTREAM", f"bitstream not found: {bitstream}")
        cfg = settings.require_cfg()
        async with self._op_lock:
            await self._stop_run()
            argv = openocd.build_argv(settings.openocd, cfg, bitstream, settings.jtag_serial)
            await openocd.program(argv, settings.openocd_timeout)
            deadline = time.monotonic() + settings.fpga_done_timeout
            while True:
                done = (await self.mcu(settings, "fpga", "done")).get("done")
                if done == "1":
                    break
                if time.monotonic() >= deadline:
                    raise LilikoiError("FPGA_NOT_DONE", "openocd finished but FPGA DONE never rose")
                await asyncio.sleep(0.1)
            # DONE confirms configuration, not initialization of the harness.
            await self.mcu(settings, "reset", "fpga", "pulse", 50)
            await self.mcu(settings, "reset", "chip", "release")
        return {"done": "1"}

    async def program_soc(self, settings: Settings, args: dict[str, Any]) -> None:
        """uart_tsi loads and starts in one step, so this stages the ELF for `start`."""
        elf = Path(args["elf"])
        if not elf.is_file():
            raise LilikoiError("NO_ELF", f"program not found: {elf}")
        with elf.open("rb") as handle:
            if handle.read(4) != ELF_MAGIC:
                raise LilikoiError("NOT_ELF", f"{elf} is not an ELF file")
        settings.require_tsi_tty()
        if not shutil.which(settings.uart_tsi):
            raise LilikoiError("NO_UART_TSI", f"uart_tsi not found: {settings.uart_tsi}")
        self._staged_elf = elf

    async def start(self, settings: Settings, args: dict[str, Any]) -> None:
        async with self._op_lock:
            if self._staged_elf is None:
                raise LilikoiError("NO_PROGRAM", "program_soc has not staged an ELF")
            if self._run is not None and self._run.running:
                raise LilikoiError("BUSY", "a run is already active; stop it first")
            argv = build_argv(
                settings.uart_tsi,
                settings.require_tsi_tty(),
                settings.tsi_baud,
                self._staged_elf,
                settings.selfcheck,
                settings.boot_addr,
            )
            if self._console is not None:  # left over from a finished run that was never stopped
                await asyncio.to_thread(self._console.stop)
                self._console = None
            # Open the console first so nothing the program prints is lost.
            console: ConsoleReader | None = None
            if settings.console_tty:
                console = ConsoleReader(settings.console_tty, settings.console_baud, self.paths["console_log"])
                await asyncio.to_thread(console.start)
            run = TsiRun(argv, self.paths["tsi_log"])
            try:
                await run.start()
            except BaseException:
                if console is not None:
                    await asyncio.to_thread(console.stop)
                raise
            self._run = run
            self._console = console

    async def stop(self, settings: Settings, args: dict[str, Any]) -> None:
        """Idempotent: kill the host side, then pulse chip reset so the next load is clean."""
        async with self._op_lock:
            await self._stop_run()
            await self.mcu(settings, "reset", "chip", "pulse", RESET_PULSE_MS)

    async def read_uart(self, settings: Settings, args: dict[str, Any]) -> str:
        data = self._run.take_output() if self._run is not None else b""
        if self._console is not None:
            data += self._console.take_output()
        return base64.b64encode(data).decode()

    async def wait_for_completion(self, settings: Settings, args: dict[str, Any]) -> dict[str, Any]:
        run = self._run
        if run is None:
            raise LilikoiError("NO_RUN", "nothing is running")
        code = await run.wait()
        return {
            "passed": code == 0,
            "exit_code": code,
            "detail": f"uart_tsi exited {code}; console log at {self.paths['tsi_log']}"
            + (f"; UART0 log at {self.paths['console_log']}" if self._console is not None else ""),
        }

    async def mcu_raw(self, settings: Settings, args: dict[str, Any]) -> dict[str, str]:
        """Bench passthrough: `lilikoi mcu rail get 0`."""
        words = list(args["words"])
        async with self._op_lock:
            return await self.mcu(settings, words[0], *words[1:], timeout=float(args.get("timeout", 12)))

    async def shutdown_op(self, settings: Settings, args: dict[str, Any]) -> None:
        await self._stop_run()
        self.shutdown.set()

    async def _stop_run(self) -> None:
        if self._run is not None:
            await self._run.stop()
            self._run = None
        if self._console is not None:
            await asyncio.to_thread(self._console.stop)
            self._console = None

    def close(self) -> None:
        if self._mcu is not None:
            self._mcu.close()


OPERATIONS = {
    "discover": Board.discover,
    "power_on": Board.power_on,
    "power_off": Board.power_off,
    "set_voltage": Board.set_voltage,
    "read_voltage": Board.read_voltage,
    "read_current": Board.read_current,
    "set_frequency": Board.set_frequency,
    "program_fpga": Board.program_fpga,
    "program_soc": Board.program_soc,
    "start": Board.start,
    "stop": Board.stop,
    "read_uart": Board.read_uart,
    "wait_for_completion": Board.wait_for_completion,
    "mcu": Board.mcu_raw,
    "shutdown": Board.shutdown_op,
}


async def serve(board: Board) -> None:
    async def handle(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            line = await reader.readline()
            if not line:
                return
            request = json.loads(line)
            operation = OPERATIONS.get(request.get("op"))
            if operation is None:
                raise LilikoiError("UNKNOWN_OPERATION", f"unknown operation {request.get('op')!r}")
            settings = Settings.from_dict(request.get("settings") or {})
            result = await operation(board, settings, request.get("args") or {})
            reply: dict[str, Any] = {"ok": True, "result": result}
        except LilikoiError as error:
            reply = error.as_dict()
        except Exception as error:  # noqa: BLE001 -- every failure must reach the CLI as JSON
            logger.exception("operation failed")
            reply = {"ok": False, "code": "INTERNAL", "message": f"{type(error).__name__}: {error}"}
        try:
            writer.write((json.dumps(reply) + "\n").encode())
            await writer.drain()
        finally:
            writer.close()

    socket_path = board.paths["socket"]
    if socket_path.exists():
        socket_path.unlink()
    server = await asyncio.start_unix_server(handle, path=str(socket_path))
    os.chmod(socket_path, 0o600)
    logger.info("serving %s", socket_path)
    async with server:
        await board.shutdown.wait()
    board.close()
    if socket_path.exists():
        socket_path.unlink()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Lilikoi per-board daemon")
    parser.add_argument("--mcu", required=True, help="RP2350 USB serial number or device path")
    parser.add_argument("--run-dir", required=True, type=Path)
    options = parser.parse_args(argv)
    options.run_dir.mkdir(parents=True, exist_ok=True)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s", stream=sys.stderr)

    paths = paths_for(options.mcu, options.run_dir)
    lock = os.open(paths["lock"], os.O_RDWR | os.O_CREAT, 0o600)
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        logger.info("another daemon already owns %s", options.mcu)
        return 0
    try:
        asyncio.run(serve(Board(options.mcu, options.run_dir)))
    finally:
        os.close(lock)
    return 0


if __name__ == "__main__":
    sys.exit(main())
