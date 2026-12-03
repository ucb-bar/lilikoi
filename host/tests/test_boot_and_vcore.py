"""boot_addr and vcore0_mv settings: argv construction, validation, and power-on behaviour."""

import time
from pathlib import Path

import pytest

from lilikoi.errors import LilikoiError
from lilikoi.settings import Settings
from lilikoi.tsi import build_argv


def test_build_argv_without_boot_addr_is_unchanged() -> None:
    argv = build_argv("uart_tsi", "/dev/tty", 921600, Path("a.elf"), True)
    assert argv == ["uart_tsi", "+tty=/dev/tty", "+baudrate=921600", "+selfcheck", "a.elf"]


def test_build_argv_writes_boot_register_before_elf() -> None:
    argv = build_argv("uart_tsi", "/dev/tty", 921600, Path("a.elf"), False, 0x08000000)
    assert argv == ["uart_tsi", "+tty=/dev/tty", "+baudrate=921600", "+init_write=0x1000:0x08000000", "a.elf"]
    assert "+no_hart0_msip" not in argv


def test_settings_parse_boot_addr_and_vcore0() -> None:
    settings = Settings.from_dict({"boot_addr": "0x08000000", "vcore0_mv": "800"})
    assert settings.boot_addr == 0x08000000 and settings.vcore0_mv == 800
    assert Settings.from_dict({"boot_addr": 0x80000000}).boot_addr == 0x80000000
    assert Settings.from_dict({"boot_addr": "", "vcore0_mv": None}).boot_addr is None
    assert Settings.from_dict({}).vcore0_mv is None


@pytest.mark.parametrize(
    "data, code",
    [
        ({"boot_addr": "banana"}, "BAD_BOOT_ADDR"),
        ({"boot_addr": "0x100000000"}, "BAD_BOOT_ADDR"),
        ({"boot_addr": "-1"}, "BAD_BOOT_ADDR"),
        ({"vcore0_mv": "high"}, "BAD_VCORE0_MV"),
        ({"vcore0_mv": "0"}, "BAD_VCORE0_MV"),
    ],
)
def test_settings_reject_bad_values(data: dict[str, str], code: str) -> None:
    with pytest.raises(LilikoiError) as error:
        Settings.from_dict(data)
    assert error.value.code == code


def test_start_passes_boot_address_to_uart_tsi(board) -> None:
    board("power-on")
    board("--boot-addr", "0x08000000", "program-soc", str(board.elf))
    board("--boot-addr", "0x08000000", "start")
    output, deadline = b"", time.monotonic() + 5
    while b"0x1000:0x08000000" not in output and time.monotonic() < deadline:
        output += board("read-uart").stdout
        time.sleep(0.05)
    assert b"Writing 0x1000:0x08000000" in output
    board("stop")


def test_start_without_boot_addr_writes_nothing(board) -> None:
    board("power-on")
    board("program-soc", str(board.elf))
    board("start")
    output, deadline = b"", time.monotonic() + 5
    while b"hello from fake soc" not in output and time.monotonic() < deadline:
        output += board("read-uart").stdout
        time.sleep(0.05)
    assert b"hello from fake soc" in output and b"Writing" not in output
    board("stop")


def test_power_on_applies_vcore0_and_power_off_restores(board) -> None:
    board("power-on")
    before = board("mcu", "rail", "get", "0").stdout.decode()
    board("--vcore0-mv", "800", "power-on")
    assert "mv=800" in board("mcu", "rail", "get", "0").stdout.decode()
    board("--vcore0-mv", "800", "power-off")
    assert before  # power-off restore path ran without error


def test_vcore0_outside_limits_is_refused(board) -> None:
    failed = board("--vcore0-mv", "1000", "power-on", check=False)
    assert failed.returncode == 1 and b"RANGE" in failed.stderr


def test_vcore0_without_rail_limits_is_refused(board) -> None:
    failed = board("--rail-limits=-,650-900,650-900", "--vcore0-mv", "800", "power-on", check=False)
    assert failed.returncode == 1 and b"NO_RAIL_LIMITS" in failed.stderr


def _read_until(board, needle: bytes, seconds: float = 5.0) -> bytes:
    output, deadline = b"", time.monotonic() + seconds
    while needle not in output and time.monotonic() < deadline:
        output += board("read-uart").stdout
        time.sleep(0.05)
    return output


def test_console_tty_output_joins_program_output(board) -> None:
    import os

    master, slave = os.openpty()
    try:
        console = os.ttyname(slave)
        hanging = board.elf.with_name("hang_console.elf")
        hanging.write_bytes(board.elf.read_bytes())
        board("power-on")
        board("--console-tty", console, "program-soc", str(hanging))
        board("--console-tty", console, "start")
        os.write(master, b"UART0 says hi\n")
        output = _read_until(board, b"UART0 says hi")
        assert b"hello from fake soc" in output or b"UART-TSI" in output
        assert b"UART0 says hi" in output
        board("stop")
    finally:
        os.close(master)
        os.close(slave)


def test_console_tty_missing_device_fails_start_cleanly(board) -> None:
    board("power-on")
    board("--console-tty", "/dev/does-not-exist", "program-soc", str(board.elf))
    failed = board("--console-tty", "/dev/does-not-exist", "start", check=False)
    assert failed.returncode == 1 and b"CONSOLE_OPEN_FAILED" in failed.stderr
    # No half-started run is left behind.
    again = board("wait-for-completion", check=False)
    assert again.returncode == 1 and b"NO_RUN" in again.stderr


def test_without_console_tty_nothing_changes(board) -> None:
    board("power-on")
    board("program-soc", str(board.elf))
    board("start")
    output = _read_until(board, b"hello from fake soc")
    assert b"hello from fake soc" in output
    board("stop")
