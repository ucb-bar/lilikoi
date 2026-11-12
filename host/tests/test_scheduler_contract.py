"""Drive the daemon through fl-agent's own LilikoiBoardBackend when the scheduler is importable
(run from the scheduler checkout: `pixi run pytest packages/lilikoi/host/tests`)."""

from pathlib import Path

import pytest

fl_agent = pytest.importorskip("fl_agent.hardware.lilikoi")

from conftest import CFG, FAKES  # noqa: E402  (tests/ is not a package)


@pytest.mark.asyncio
async def test_backend_against_fake_board(fake_mcu: str, fake_env, tmp_path: Path, monkeypatch) -> None:
    for key, value in fake_env.items():
        monkeypatch.setenv(key, value)
    elf = tmp_path / "hello.elf"
    elf.write_bytes(b"\x7fELF" + b"\0" * 60)
    bitstream = tmp_path / "top.bit"
    bitstream.write_bytes(b"\xff" * 32)
    backend = fl_agent.LilikoiBoardBackend(
        {
            "mcu": fake_mcu,
            "run_dir": str(tmp_path / "run"),
            "tsi_tty": "/dev/null",
            "uart_tsi": str(FAKES / "fake_uart_tsi.py"),
            "openocd": str(FAKES / "fake_openocd.py"),
            "openocd_cfg": str(CFG),
            "rail_limits": "650-900,650-900,650-900",
            "core_sel": "own,own",
        },
        timeout=30,
    )
    try:
        assert (await backend.discover())["backend"] == "lilikoi"
        await backend.power_on()
        await backend.program_fpga(bitstream)
        await backend.program_soc(elf)
        await backend.set_voltage(1, 0.75)
        await backend.start()
        result = await backend.wait_for_completion()
        assert result.passed and result.exit_code == 0
        assert b"hello from fake soc" in await backend.read_uart()
        assert await backend.read_voltage(1) == 0.75
        assert await backend.read_current(1) == 0.5
        await backend.stop()
        await backend.power_off()
    finally:
        await backend.shutdown()
