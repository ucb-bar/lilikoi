"""End-to-end through the real CLI, daemon, and serial link against the fake RP2350."""

import json
import sys
import time
from concurrent.futures import ThreadPoolExecutor

from lilikoi.daemon import paths_for


def test_full_job_flow(board) -> None:
    discovered = json.loads(board("discover").stdout)
    assert discovered["backend"] == "lilikoi"
    assert all(isinstance(k, str) and isinstance(v, str) for k, v in discovered.items())
    assert discovered["i2c_found"] == "8" and discovered["fpga_done"] == "0"
    assert discovered["power_vio_en"] == "1" and discovered["coresel_vcore1_src"] == "shared"

    board("power-on")
    board("program-fpga", str(board.bitstream))
    assert json.loads(board("discover").stdout)["fpga_done"] == "1"

    board("program-soc", str(board.elf))
    board("start")
    output = b""
    deadline = time.monotonic() + 5
    while b"hello from fake soc" not in output and time.monotonic() < deadline:
        output += board("read-uart").stdout
        time.sleep(0.05)
    assert b"hello from fake soc" in output
    result = json.loads(board("wait-for-completion").stdout)
    assert result == {"passed": True, "exit_code": 0, "detail": result["detail"]}
    assert "uart_tsi exited 0" in result["detail"]
    board("stop")
    board("stop")  # idempotent
    board("power-off")


def test_failing_program_reports_exit_code(board) -> None:
    failing = board.elf.with_name("test-fail.elf")
    failing.write_bytes(board.elf.read_bytes())
    board("power-on")
    board("program-soc", str(failing))
    board("start")
    result = json.loads(board("wait-for-completion").stdout)
    assert result["passed"] is False and result["exit_code"] == 1


def test_stop_kills_hanging_program(board) -> None:
    hanging = board.elf.with_name("hang.elf")
    hanging.write_bytes(board.elf.read_bytes())
    board("program-soc", str(hanging))
    board("start")
    time.sleep(0.3)
    board("stop")
    failed = board("wait-for-completion", check=False)
    assert failed.returncode == 1 and b"NO_RUN" in failed.stderr


def test_start_requires_program_and_rejects_double_start(board) -> None:
    failed = board("start", check=False)
    assert failed.returncode == 1 and b"NO_PROGRAM" in failed.stderr
    hanging = board.elf.with_name("hang2.elf")
    hanging.write_bytes(board.elf.read_bytes())
    board("program-soc", str(hanging))
    board("start")
    busy = board("start", check=False)
    assert busy.returncode == 1 and b"BUSY" in busy.stderr
    board("stop")


def test_voltage_limits_are_enforced(board) -> None:
    board("power-on")
    board("set-voltage", "1", "0.75")
    assert "mv=750" in board("mcu", "rail", "get", "1").stdout.decode()
    too_high = board("set-voltage", "1", "0.95", check=False)
    assert too_high.returncode == 1 and b"RANGE" in too_high.stderr
    odd_step = board("set-voltage", "1", "0.751", check=False)
    assert odd_step.returncode == 1 and b"UNREPRESENTABLE" in odd_step.stderr
    # Rail limits are mandatory: a slot without them cannot change voltages at all.
    unconfigured = board("--rail-limits", "650-900,-,650-900", "set-voltage", "1", "0.75", check=False)
    assert unconfigured.returncode == 1 and b"NO_RAIL_LIMITS" in unconfigured.stderr
    board("power-off")
    # power_off restored the boot setpoint before switching the regulator off; a disabled
    # regulator is off the I2C bus, so re-enable it (raw command) to read the register back.
    board("mcu", "power", "on", "vcore1")
    assert "mv=800" in board("mcu", "rail", "get", "1").stdout.decode()
    board("mcu", "power", "off", "vcore1")


def test_set_frequency_is_unsupported(board) -> None:
    failed = board("set-frequency", "1000000", check=False)
    assert failed.returncode == 1 and b"UNSUPPORTED" in failed.stderr


def test_sense_readback_follows_power_and_core_sel(board) -> None:
    # Before power_on nothing is held low, so the fake's regulators run at their 800 mV defaults.
    assert float(board("read-voltage", "4").stdout) == 0.8          # PMIC0 output
    board("power-on")                                              # core_sel own,own from the fixture
    assert float(board("read-voltage", "1").stdout) == 0.8          # VCORE1 at the load, own regulator
    assert float(board("read-current", "1").stdout) == 0.5
    board("set-voltage", "1", "0.75")
    assert float(board("read-voltage", "1").stdout) == 0.75
    assert float(board("read-voltage", "0").stdout) == 0.8          # rail 0 untouched
    board("power-off")                                             # restores setpoints and drops the enables
    assert float(board("read-voltage", "1").stdout) == 0.0
    assert float(board("read-current", "1").stdout) == 0.0
    status = board("mcu", "power", "status").stdout.decode()
    assert "held_low=vio,vcore0,vcore1,vcore2" in status
    bad = board("read-voltage", "8", check=False)
    assert bad.returncode == 1 and b"BAD_CHANNEL" in bad.stderr


def test_shared_core_sel_disables_unused_regulators_and_refuses_rail_writes(board) -> None:
    board("--core-sel", "shared,shared", "power-on")
    status = board("mcu", "power", "status").stdout.decode()
    assert "vcore1_en=0" in status and "vcore2_en=0" in status and "vcore0_en=1" in status
    # VCORE1 at the load follows PMIC0 now.
    assert float(board("read-voltage", "1").stdout) == 0.8
    shared = board("--core-sel", "shared,shared", "set-voltage", "1", "0.75", check=False)
    assert shared.returncode == 1 and b"RAIL_SHARED" in shared.stderr
    board("--core-sel", "shared,shared", "set-voltage", "0", "0.7")  # fake vcore0 steps 1.25 mV: max 718 mV
    assert float(board("read-voltage", "1").stdout) == 0.7
    # The switched-off regulators have left the I2C bus; power_on must not report them
    # missing and power_off must not try to restore them (both failed on the first board).
    scan = board("mcu", "scan").stdout.decode()
    assert "vcore1=0" in scan and "vcore2=0" in scan and "vcore0=1" in scan
    board("power-off")
    # Everything off: a second power_off (the agent's recovery path) must still succeed.
    board("power-off")


def test_power_on_detects_dip_switch_holding_an_enable_low(fake_env, tmp_path) -> None:
    import subprocess
    env = dict(fake_env)
    env["FAKE_MCU_SWITCH_OFF"] = "vcore1"
    process = subprocess.Popen([sys.executable, "-m", "lilikoi.fakes.fake_mcu"], stdout=subprocess.PIPE,
                               stderr=subprocess.DEVNULL, env=env, text=True)
    port = process.stdout.readline().strip()
    base = [sys.executable, "-m", "lilikoi", "--mcu", port, "--run-dir", str(tmp_path / "run")]
    try:
        failed = subprocess.run([*base, "--core-sel", "own,own", "power-on"], capture_output=True, env=env, timeout=30)
        assert failed.returncode == 1 and b"RAIL_SWITCHED_OFF" in failed.stderr and b"vcore1" in failed.stderr
        # With VCORE1 fed from PMIC0 its own regulator is not needed, so the switch does not matter.
        ok = subprocess.run([*base, "--core-sel", "shared,own", "power-on"], capture_output=True, env=env, timeout=30)
        assert ok.returncode == 0, ok.stderr
    finally:
        subprocess.run([*base, "shutdown"], capture_output=True, env=env, timeout=30)
        process.terminate()
        process.wait(timeout=5)


def test_bad_inputs(board) -> None:
    missing = board("program-soc", str(board.elf.with_name("nope.elf")), check=False)
    assert missing.returncode == 1 and b"NO_ELF" in missing.stderr
    not_elf = board.elf.with_name("text.elf")
    not_elf.write_text("hello")
    assert b"NOT_ELF" in board("program-soc", str(not_elf), check=False).stderr
    bad = board.bitstream.with_name("bad.bit")
    bad.write_bytes(b"\0")
    failed = board("program-fpga", str(bad), check=False)
    assert failed.returncode == 1 and b"OPENOCD_FAILED" in failed.stderr


def test_concurrent_first_calls_share_one_daemon(board, fake_mcu) -> None:
    with ThreadPoolExecutor(4) as pool:
        results = list(pool.map(lambda _: board("discover"), range(4)))
    uids = {json.loads(r.stdout)["uid"] for r in results}
    assert uids == {"FAKE0001"}
    paths = paths_for(fake_mcu, board.run_dir)
    assert paths["socket"].exists()
    # Several CLIs may race to spawn; the lock lets exactly one daemon serve.
    log = paths["log"].read_text()
    assert log.count("serving ") == 1, log


def test_mcu_passthrough(board) -> None:
    out = board("mcu", "info").stdout.decode()
    assert "proto=1" in out and "rails=3" in out
