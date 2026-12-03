# Lilikoi host tooling

The Mac-side half of Lilikoi. fl-agent's `LilikoiBoardBackend` runs one command per hardware
operation; this package turns each of those into the right mix of three tools:

| Tool | Role |
|---|---|
| `lilikoi` firmware on the RP2350 ([`../fletcherlake/LILIKOI.md`](../fletcherlake/LILIKOI.md)) | resets, FPGA `DONE`, VCORE regulators, I2C presence, SerialTL diagnostics |
| `uart_tsi` (`uart_tsi/`, ported to macOS) | loads the ELF over the FPGA's UART-TSI port, starts hart 0, proxies the console, exits with the program's `tohost` code |
| OpenOCD + `openocd/fletcherlake.cfg` | programs the FPGA from a bitstream built elsewhere |

```
fl-agent ──argv──> lilikoi CLI ──unix socket──> per-board daemon ──┬── USB CDC ──> RP2350 firmware
          (one process per op)                  (spawned on first   ├── spawns uart_tsi ──> UART-TSI tty
                                                 use, holds ports)  └── spawns openocd  ──> JTAG
```

The daemon exists because `BoardBackend` separates `program_soc`, `start`, `read_uart` and
`wait_for_completion`, while `uart_tsi` does all four in one process. The daemon owns that
child (and the RP2350 serial port) across CLI calls; the CLI holds no state. Configuration is
never stored on the Mac or the MCU: every call carries it from `cluster.yaml` via
`device_mapping` placeholders (see [Connecting to the scheduler](#connecting-to-the-scheduler)).

Contents: [Operation map](#operation-map) · [How a job flows](#how-a-job-flows) ·
[The daemon](#the-daemon) · [CLI reference](#cli-reference) · [Error codes](#error-codes) ·
[Connecting to the scheduler](#connecting-to-the-scheduler) · [Install](#install-on-a-mac-mini) ·
[Bench use](#bench-use) · [Tests](#tests) · [Standins](#standins) ·
[Scheduler-side notes](#scheduler-side-notes) · [Troubleshooting](#troubleshooting)

## Operation map

| `BoardBackend` op | What happens |
|---|---|
| `discover` | firmware `info`/`scan`/`fpga done` + tool versions → JSON string map |
| `power_on` | release both resets, apply `--core-sel`, enable only the regulators that feed a rail (hold the others off), fail if a DIP switch holds an enable low, snapshot rails, require all three VCORE regulators to ACK, log an ADC sweep |
| `power_off` | stop any run, restore rail setpoints, pulse chip then FPGA reset, disable VCORE2, VCORE1, VCORE0, VIO, forget the staged ELF |
| `set_voltage rail volts` | `rail set` with the slot's `--rail-limits`; refused with `RAIL_SHARED` if that rail is fed from PMIC0; firmware also enforces PCB bounds |
| `read_voltage ch` | TLA2024 reading in volts; channels 0-2 VCORE0-2 at the load, 3 VIO, 4-6 regulator outputs, 7 VIO LDO |
| `read_current ch` | PAC1952 reading in amps; channels 0-2 VCORE0-2, 3 VIO |
| `set_frequency` | **unsupported** until a clock path exists |
| `program_fpga bitstream` | `openocd -f cfg [-c "adapter serial …"] -c "init; pld load 0 {bit}; shutdown"`, then wait for `DONE` on GPIO7, pulse FPGA reset for 50 ms, then release chip reset |
| `program_soc elf` | validates and stages the ELF (uart_tsi loads at `start`) |
| `start` | spawns `uart_tsi +tty=… +baudrate=921600 +selfcheck elf` |
| `stop` | kills uart_tsi, pulses chip reset (idempotent) |
| `read_uart` | drains buffered uart_tsi stdout as raw bytes |
| `wait_for_completion` | waits for uart_tsi; `{"passed": rc==0, "exit_code": rc, "detail": …}` |

## How a job flows

fl-agent's executor calls the ops in this order for a plain run. Each line is one CLI
process; the daemon does the work.

| Step | fl-agent calls | Daemon does | Hardware state afterwards |
|---|---|---|---|
| 0 | `discover` (at agent start and on health checks) | opens the RP2350 port by serial, `info`, `scan`, `fpga done`, probes `openocd --version` and `uart_tsi` on PATH | unchanged |
| 1 | `power_on` | `ping`, both resets released, `coresel set` per `--core-sel`, `power off` for regulators no rail uses, `power on` for the rest, `RAIL_SWITCHED_OFF` if an enable still reads low, 50 ms settle, `rail snapshot`, `scan` (`PMIC_MISSING` unless `vcore0..2` ACK), `sense all` into the log | rails up on the configured regulators, baseline recorded |
| 2 | `program_fpga <bit>` (skipped if the agent's cache says the bitstream is already loaded and `force_reflash` is false) | kills any run, runs OpenOCD (default 180 s budget), polls `fpga done` until `1` (default 5 s) or `FPGA_NOT_DONE`, then `reset fpga pulse 50` and `reset chip release` | FPGA configured, `DONE` high |
| 3 | `set_voltage r v` (per shmoo point, if any) | `rail set r round(v×1000) min max` | setpoint changed, or unchanged on any error |
| 4 | `program_soc <elf>` | checks the file exists and starts with `\x7fELF`, checks `--tsi-tty` and the `uart_tsi` binary are present, remembers the path | unchanged |
| 5 | `start` | spawns `uart_tsi` in its own session; stdout+stderr are pumped into a buffer and `<mcu>.uart_tsi.log` | ELF loading over UART-TSI, then hart 0 running |
| 6 | `read_uart` (polled every 20 ms) | returns and clears the buffer, base64 over the socket, raw bytes on stdout | — |
| 7 | `wait_for_completion` | blocks until `uart_tsi` exits; its exit status is the program's `tohost` code | program finished |
| 8 | `stop` | SIGTERM then SIGKILL the `uart_tsi` process group, `reset chip pulse 50` | chip reset, FPGA still configured |
| 9 | `power_off` | `stop` + `rail restore all` + `reset chip pulse 50` + `reset fpga pulse 50` + `power off all`; forgets the staged ELF | setpoints back at the step-1 baseline, both resets pulsed, chip rails and VIO disabled; FPGA power untouched |

A shmoo repeats steps 3-8 per point. `program_fpga` deliberately does not run `power_on`'s
checks and `power_on` deliberately does not touch the FPGA, so the agent can keep a programmed
bitstream across jobs.

## The daemon

`lilikoi.daemon` is one process per RP2350, identified by `--mcu`. It is an asyncio Unix
socket server; each connection is one JSON request line and one JSON reply line.

```json
{"op": "set_voltage", "args": {"rail": 1, "volts": 0.75},
 "settings": {"rail_limits": "650-900,650-900,650-900", "tsi_tty": "/dev/cu.usbserial-X"}}
{"ok": true, "result": {"rail": "1", "name": "vcore1", "mv": "750", "...": "..."}}
{"ok": false, "code": "RANGE", "message": "rail=0 name=vcore1 ...", "details": {"command": "rail"}}
```

### Lifecycle

- **Spawn.** The CLI tries to connect to the board's socket. If that fails it starts
  `python -m lilikoi.daemon --mcu … --run-dir …` fully detached (`start_new_session`, stdio to
  the daemon log) and retries the connection for up to 8 s, then fails `DAEMON_UNAVAILABLE`.
- **Single instance.** The daemon takes a non-blocking `flock` on `<mcu>.lock` before serving.
  A loser exits 0 immediately, so concurrent first calls from fl-agent produce exactly one
  daemon. The socket is created mode 0600 and an old socket file is replaced.
- **Surviving fl-agent timeouts.** When a CLI call exceeds `firmware_timeout_seconds`, fl-agent
  kills the CLI's process group. The daemon is in a different session, so it, the serial port
  and a running `uart_tsi` all survive. The next `stop` or `power_off` cleans up.
- **Shutdown.** `lilikoi shutdown` stops any run, closes the serial port, removes the socket
  and exits. Nothing restarts it except the next CLI call. There is no idle timeout.
- **Crash.** An unhandled exception inside an op is returned as `INTERNAL` and logged with a
  traceback; the daemon keeps serving. If the daemon process dies, the next CLI call spawns a
  fresh one, which has no staged ELF and no run.

### State

The daemon holds exactly three pieces of state, all lost on shutdown:

| State | Set by | Cleared by |
|---|---|---|
| open serial link to the RP2350 | first op that needs the MCU | `MCU_IO`/`MCU_TIMEOUT` (reopened lazily next call, so a re-enumerated board recovers), `shutdown` |
| staged ELF path | `program_soc` | `power_off`, daemon restart |
| current `uart_tsi` run (process, output buffer, exit code) | `start` | `stop`, `power_off`, `program_fpga`, `shutdown`; a finished run stays readable until then |

`start` refuses with `NO_PROGRAM` if nothing is staged and `BUSY` if a run is still alive.
`wait_for_completion` refuses with `NO_RUN` if there is no run; after `stop` that is the
expected answer. `read_uart` with no run returns zero bytes.

### Concurrency

Every op except `read_uart` holds a per-board lock, so hardware actions serialise even when
fl-agent's `read_uart` polling overlaps a `wait_for_completion` that is blocking. Serial
requests to the MCU additionally hold a link lock and run in a worker thread; each request
has a 2 s reply timeout (12 s for the `mcu` passthrough) and discards replies whose token does
not match.

### Files

Under `--run-dir` (default `~/.lilikoi/run`, env `LILIKOI_RUN_DIR`), per MCU:

| File | Purpose |
|---|---|
| `<mcu>.sock` | the daemon's Unix socket. If the full path would exceed macOS's 104-byte AF_UNIX limit it moves to `$TMPDIR/lilikoi-<hash>.sock`; everything else stays put |
| `<mcu>.lock` | flock single-instance lock |
| `<mcu>.log` | daemon log: spawn, `serving`, every op failure with traceback |
| `<mcu>.uart_tsi.log` | everything `uart_tsi` printed, appended across runs; `wait_for_completion` names it in `detail` |

`<mcu>` is the `--mcu` value with anything outside `[A-Za-z0-9_.-]` replaced by `_`.

## CLI reference

```
lilikoi [global flags] <subcommand> [args]
```

Global flags are the per-call settings. fl-agent supplies them from `device_mapping`
placeholders; on the bench you type them. Flags not given fall back to the defaults shown.

| Flag | Default | Used by |
|---|---|---|
| `--mcu ID` (env `LILIKOI_MCU`) | required | all; RP2350 USB serial number or `/dev/cu.*` path |
| `--run-dir DIR` (env `LILIKOI_RUN_DIR`) | `~/.lilikoi/run` | all; selects the daemon instance |
| `--tsi-tty DEV` | none | `discover` (reported), `program-soc`, `start` |
| `--tsi-baud N` | `921600` | `start`; must match the bitstream's UART-TSI baud |
| `--uart-tsi PATH` | `uart_tsi` on PATH | `discover`, `program-soc`, `start` |
| `--no-selfcheck` | selfcheck on | `start`; drops `+selfcheck` (readback after load) |
| `--openocd PATH` | `openocd` on PATH | `discover`, `program-fpga` |
| `--openocd-cfg PATH` | none | `program-fpga` (required); resolved to an absolute path |
| `--jtag-serial ID` | none | `program-fpga`; adds `adapter serial ID` for Macs with several cables |
| `--openocd-timeout S` | `180` | `program-fpga` |
| `--fpga-done-timeout S` | `5` | `program-fpga`; wait for `DONE` after OpenOCD exits |
| `--rail-limits SPEC` | none | `set-voltage` (required); `MIN-MAX[,MIN-MAX…]` in mV, `-` for a rail that may not be changed |
| `--core-sel SPEC` | none (hardware default = `shared,shared`) | `power-on`; which regulator feeds VCORE1,VCORE2: `own` or `shared` each, `-` to leave one alone. `shared` means PMIC0, the 20 A regulator at 0x45 |
| `--mcu-baud N` | `115200` | ignored by USB CDC; present for completeness |

Subcommands and what they print on success:

| Subcommand | stdout |
|---|---|
| `discover` | one JSON object, string values only |
| `power-on`, `power-off`, `set-voltage RAIL VOLTS`, `set-frequency HZ`, `program-fpga BIT`, `program-soc ELF`, `start`, `stop` | nothing |
| `read-voltage CH`, `read-current CH` | one number (volts or amps) |
| `read-uart` | raw bytes, may be empty |
| `wait-for-completion` | `{"passed": bool, "exit_code": int, "detail": str}` |
| `mcu WORD…` | the firmware's reply as `key=value` pairs; e.g. `lilikoi --mcu X mcu rail get 0` |
| `shutdown` | nothing; stops this board's daemon |

Exit status is 0 on success and 1 on any error, with `CODE: message [details-json]` on stderr.
That is exactly the contract `fl_agent.hardware.lilikoi.LilikoiBoardBackend` parses.

`discover` output keys: `backend` (`lilikoi`), `mcu_port`, the firmware `info` keys
(`fw proto board uid sertl rails vsense isense pcb_min_mv pcb_max_mv`), `i2c_<device>`
presence flags and `i2c_found`/`i2c_expected`, `fpga_done`, `power_<rail>_en` levels and
`power_held_low`, `coresel_sel1/2`, `coresel_vcore1_src`/`coresel_vcore2_src`, `openocd`
(version line or `missing`), `uart_tsi` (`found` or `missing`), `tsi_tty`.

## Error codes

Host-side codes. Firmware codes (`RANGE`, `UNREPRESENTABLE`, `PCB_BOUND`, `FAULT`,
`READBACK`, `I2C`, `NO_SNAPSHOT`, `BAD_RAIL`, `BAD_CHANNEL`, `TIMEOUT`, `BAD_REQUEST`) pass
through unchanged with `{"command": …}` in details; see the
[firmware reference](../fletcherlake/LILIKOI.md#error-codes).

| Code | Raised by | Meaning |
|---|---|---|
| `DAEMON_UNAVAILABLE` | CLI | daemon did not come up within 8 s; read `<mcu>.log` |
| `DAEMON_CLOSED` | CLI | daemon dropped the connection without a reply |
| `UNKNOWN_OPERATION`, `INTERNAL` | daemon | bad request, or an unexpected exception (traceback in the log) |
| `MCU_NOT_FOUND`, `MCU_AMBIGUOUS` | port lookup | no, or more than one, USB serial device with that serial number |
| `MCU_OPEN_FAILED`, `MCU_IO`, `MCU_TIMEOUT`, `MCU_CLOSED` | serial link | open failed, read/write error, no matching reply in time. The link is reopened on the next call |
| `PMIC_MISSING` | `power_on` | one or more of `vcore0..2` did not ACK; `details.scan` has the full presence map |
| `RAIL_SWITCHED_OFF` | `power_on` | a regulator the configuration needs has its enable held low by DIP switch SW6 or SW17; `details.status` names it |
| `BAD_CORE_SEL` | any | `--core-sel` was not `own`/`shared`/`-` per rail |
| `RAIL_SHARED` | `set_voltage` | rail 1 or 2 is fed from PMIC0, so its own regulator is idle; either set `core_sel` to `own` for it or drive rail 0 |
| `POWER_OFF_INCOMPLETE` | `power_off` | resets were pulsed but `rail restore all` failed; message says why |
| `NO_RAIL_LIMITS`, `BAD_RAIL_LIMITS` | `set_voltage` | the slot gave no (or malformed) limits for that rail. Limits are mandatory |
| `UNSUPPORTED` | `set_frequency` | no hardware path yet (standin) |
| `NO_BITSTREAM`, `BAD_PATH`, `NO_OPENOCD_CFG` | `program_fpga` | missing file, braces/newlines in the path, or no `--openocd-cfg` |
| `OPENOCD_START_FAILED`, `OPENOCD_TIMED_OUT`, `OPENOCD_FAILED` | `program_fpga` | exec failed, exceeded `--openocd-timeout`, or non-zero exit (last 4000 chars of output in details) |
| `FPGA_NOT_DONE` | `program_fpga` | OpenOCD succeeded but GPIO7 never went high |
| `NO_ELF`, `NOT_ELF`, `NO_TSI_TTY`, `NO_UART_TSI` | `program_soc` | file missing, no ELF magic, no `--tsi-tty`, `uart_tsi` not found |
| `NO_PROGRAM`, `BUSY` | `start` | nothing staged, or a run is still alive |
| `NO_RUN` | `wait_for_completion` | no run exists (normal after `stop`) |

## Connecting to the scheduler

lilikoi is vendored into `fletcherlake-scheduler` as the git submodule `packages/lilikoi`, and
fl-agent's `LilikoiBoardBackend` (`packages/fl-agent/fl_agent/hardware/lilikoi.py`) is a client
of the daemon in this package: it imports `lilikoi.client.request_async` and talks to the
per-board daemon over its unix socket from inside the agent process. No argv templates and no
separate install of `lilikoi` are involved; the scheduler's pixi environment carries the
package. A board slot is `backend: lilikoi` plus a `device_mapping` of the board identity and
tool paths (`examples/cluster-board.yaml`, and `examples/cluster-lilikoi.yaml` in the scheduler
repo). `tests/test_scheduler_contract.py` drives the real backend class against the fake board
when run from the scheduler checkout (`pixi run pytest packages/lilikoi/host/tests`).

`device_mapping` keys: `mcu` (RP2350 serial, required), `run_dir`, and any CLI setting by its
flag name (`tsi_tty`, `uart_tsi`, `openocd`, `openocd_cfg`, `jtag_serial`, `rail_limits`,
`core_sel`, `tsi_baud`, `openocd_timeout`, `fpga_done_timeout`, `selfcheck`, `boot_addr`,
`vcore0_mv`, `console_tty`, `console_baud`). The backend
rejects unknown keys at agent start.

1. **Build the tools on the Mac.** Flash the firmware ([below](#install-on-a-mac-mini)), build
   `uart_tsi` inside the submodule (`make -C /opt/fl/packages/lilikoi/host/uart_tsi RISCV=…`)
   and `brew install open-ocd`. `openocd/fletcherlake.cfg` is used in place from the submodule.
2. **Fill the slot.** Copy the board from `examples/cluster-board.yaml` into the overrides file
   and replace the `STANDIN` values: `mcu` (from `lilikoi discover` or `picotool info`),
   `tsi_tty`, `jtag_serial` (omit it if there is one cable), `uart_tsi` and `openocd_cfg`
   paths, `run_dir`, and `rail_limits` approved for the installed chip. Set `socs[].name` and
   `fpgas[].model` to whatever job files will request in `resource_constraints`.
3. **Bench run without launchd.** See [running the agent on the bench](#running-the-scheduler-agent-on-the-bench).
4. **Production.** Follow the scheduler's `docs/deployment-guide.md` section 10 and
   `docs/macos-operations.md#lilikoi-backend`: `pixi run fl cluster setup init overrides.yaml
   --scheduler …`, then `fl cluster setup confirm /opt/fl`. Swapping chips later is
   `setup reconfigure --config`, which drains the agent, validates the new file and restarts it.

Keep these consistent between the two sides:

- `firmware_timeout_seconds` on the slot must exceed the job's `run_timeout`, because
  `wait_for_completion` is one blocking request that the agent bounds with that deadline.
- Under launchd the agent runs as root. `run_dir`, the checkout providing `lilikoi`, and the
  `uart_tsi` binary must all be readable by root; the example uses
  `/Library/Application Support/fl/lilikoi` for `run_dir` for that reason.
- One agent per RP2350. The daemon is single-instance per MCU, but two agents pointing at the
  same serial would fight over the port.
- `boot_addr` (e.g. `0x08000000`) makes `start` pass `+init_write=0x1000:<addr>` to `uart_tsi`, which
  sets the boot-address register just before hart 0 is released. The DSP25 boots from QSPI flash
  (`0x20000000`) by default, so a scratchpad or DRAM program needs it. `vcore0_mv` is applied by
  `power-on` after the rail snapshot, within `rail_limits[0]`; the RP2350 firmware comes up at 400 mV,
  which is too low for the chip to run.
- `console_tty` (e.g. `/dev/cu.usbserial-FTB49DVI1`, the SoC FTDI) makes `start` open the chip's UART0
  before launching `uart_tsi` and merge everything it prints into `read-uart` and the job log
  (also logged to `<mcu>.console.log` in the run dir). `console_baud` defaults to 115200, which is UART0
  on the 50 MHz boot clock. `uart_tsi` itself only proxies HTIF, so a program that prints through UART0
  needs this; pass/fail still comes from the `tohost` exit code (`TERMINAL_DEVICE_HTIF` build).
- `core_sel` lives in `device_mapping`. `shared,shared` is the board default and the designer's
  intent (every VCORE from the 20 A regulator); with it `power_on` leaves PMIC1/2 disabled and
  `set_voltage` on rails 1 and 2 fails with `RAIL_SHARED`, since those are physically rail 0.
  Current chips use a single VCORE, so this is the normal configuration; `own` is for a future
  multi-VCORE part. Note the selector FETs did not conduct in either position on the first
  board (see the firmware reference).
- Only `set_frequency` lacks a hardware path today; frequency shmoo fails at that step.

## Install on a Mac Mini

```sh
brew install open-ocd riscv-isa-sim        # openocd 0.12, libfesvr
cd host/uart_tsi && make RISCV=/usr/local   # builds ./uart_tsi
cd .. && python3 -m pip install .           # bench use: the `lilikoi` command (needs pyserial)
```

For the scheduler agent no separate install is needed: the scheduler's pixi environment
includes this package from its `packages/lilikoi` submodule.

`RISCV` must point at the prefix that holds `include/fesvr` and `lib/libfesvr.a`. If that
library was built for a different CPU than the Mac (an Intel-prefix Homebrew under Rosetta
installs an x86_64 `libfesvr.a` under `/usr/local`), the Makefile adds the matching `-arch`
flag and the resulting `uart_tsi` runs under Rosetta. A native arm64 `riscv-isa-sim` under
`/opt/homebrew` avoids that; pass `RISCV=/opt/homebrew` in that case.

Flash the firmware with the RP2350B board definition:

```sh
cd ../fletcherlake
cmake -S . -B build-lilikoi -DPICO_BOARD=fletcherlake_rp2350b -DPICO_SDK_PATH=../pico-sdk
cmake --build build-lilikoi --target lilikoi -j
picotool load build-lilikoi/lilikoi.uf2 -vx
```

`--mcu` takes the RP2350's USB serial number (its flash unique ID, shown by `picotool info`
and by `lilikoi discover`), so `/dev/cu.usbmodem*` renumbering is harmless.

### OpenOCD cfg

`openocd/fletcherlake.cfg` is static and must not call `init` or `pld load`; the daemon appends
those on the command line so the trusted cfg is never rewritten per job. It declares the
board's own FT2232H as the adapter (channel B, verified 2026-10-16), the Kintex-7 XC7K160T tap
(IDCODE `0x0364c093`) and `pld device virtex2 xc7.tap 1`. With several boards attached, pass
`--jtag-serial <FT2232H serial>` so the daemon adds `adapter serial` on the command line.

## Bench use

```sh
lilikoi --mcu E6614C311B7A2B32 discover
lilikoi --mcu E6614C311B7A2B32 mcu rail get 0
lilikoi --mcu E6614C311B7A2B32 --rail-limits 650-900,650-900,650-900 set-voltage 1 0.75
lilikoi --mcu E6614C311B7A2B32 --openocd-cfg openocd/fletcherlake.cfg program-fpga top.bit
lilikoi --mcu E6614C311B7A2B32 --tsi-tty /dev/cu.usbserial-X --uart-tsi uart_tsi/uart_tsi program-soc hello.riscv
lilikoi --mcu E6614C311B7A2B32 --tsi-tty /dev/cu.usbserial-X --uart-tsi uart_tsi/uart_tsi start
lilikoi --mcu E6614C311B7A2B32 wait-for-completion
lilikoi --mcu E6614C311B7A2B32 shutdown          # stop that board's daemon
```

`uart_tsi` can also be run by hand to check the FPGA link without the daemon:

```sh
uart_tsi/uart_tsi +tty=/dev/cu.usbserial-X +baudrate=921600 +selfcheck hello.riscv
```

### Running the scheduler agent on the bench

`examples/cluster-bench.yaml` and `examples/job-bench.yaml` are the files used for the first
end-to-end run of fl-agent against the first board (2026-10-23, then through the subprocess
backend); paths are absolute for that Mac, so adjust them. Run everything from the scheduler
checkout's pixi environment, which includes `lilikoi` through the submodule
(`git submodule update --init`, `pixi install`). Expect fl-agent's **startup recovery to run
`stop` and `power_off` on every board before any job**, so the chip rails go off as soon as the
agent starts.

```sh
cd fletcherlake-scheduler
pixi run python - <<'PY'
import yaml
from pathlib import Path
from fl_common.models import ClusterConfig
from fl_agent.configuration import write_config, confirm_config
root = Path("/tmp/fl-bench")
cfg = ClusterConfig.model_validate(yaml.safe_load(Path("packages/lilikoi/host/examples/cluster-bench.yaml").read_text()))
write_config(root, cfg); confirm_config(root)
PY
pixi run fl-agent --state-root /tmp/fl-bench --runtime-root /tmp/fl-bench/run &
export FL_AGENT_SOCKET=/tmp/fl-bench/run/agent.sock
pixi run fl cluster status            # board should be IDLE
pixi run fl job submit packages/lilikoi/host/examples/job-bench.yaml
pixi run fl job status <job-id>
```

With no binary the job runs power_on → program_fpga → start and fails at `start` with
`NO_PROGRAM`; that is the expected result until DDR calibrates, and the agent's cleanup
(`stop`, `power_off`) must leave the board IDLE. Afterwards `lilikoi … mcu power on all`
releases the enables again.

macOS note: on the first bench Mac the checkouts live in an iCloud-synced folder, and iCloud
keeps re-applying the `hidden` flag to `site-packages/*.pth` files, which Python then skips,
breaking editable installs with `ModuleNotFoundError`. `chflags nohidden
<env>/lib/python3.*/site-packages/*.pth` fixes it for a moment; keeping checkouts outside
iCloud-synced folders fixes it for good. The daemon is immune: `lilikoi.client` puts its own
package root on the daemon's `PYTHONPATH` when it spawns it.

## Tests

```sh
python3 -m venv .venv && .venv/bin/pip install -e '.[test]'
.venv/bin/pytest
```

Tests run the real CLI → daemon → pyserial path against `lilikoi/fakes/fake_mcu.py`, a
protocol-faithful RP2350 on a pty, with fake `uart_tsi` and `openocd` executables
(`fake_uart_tsi.py` maps ELF names to behaviour: `fail` exits 1, `hang` never exits,
`exitN` exits N; `fake_openocd.py` raises the fake `DONE` pin). The scheduler-contract test
runs only when `fl_agent` is importable. To run it, install the scheduler into the same venv:

```sh
.venv/bin/pip install -e ../../fletcherlake-scheduler pytest-asyncio
```

On Python 3.14/macOS, pip's editable `.pth` may be written with the `hidden` file flag,
which `site` then skips; `chflags nohidden .venv/lib/python3.14/site-packages/*.pth` fixes it.

## Standins

`grep -rn 'STANDIN(' ..` lists every site. By topic:

| Tag | Where | What it blocks | What fills it |
|---|---|---|---|
| ~~`power-enable`~~ | resolved 2026-10-16 from the schematic | — | GPIO22-25 drive the enables open-drain; firmware `power`, daemon `power_on`/`power_off` |
| ~~`sense-parts`~~ | resolved 2026-10-16 from the schematic | — | TLA2024 at 0x48/0x49, PAC1952T-2 at 0x10/0x1f, 5 mΩ shunts; verified against the regulator setpoints on hardware |
| `clock-source` | `daemon.py` | `set_frequency`, so frequency shmoo | the clock path: FPGA PLL reprogramming, external generator, or a firmware command |
| `pcb-bounds` | `pmic.h` | nothing functionally; the 400-1200 mV defaults are a guess | VCORE trace/load ratings, set with `-DLILIKOI_PCB_RAIL_*_MV` |
| ~~`jtag-adapter`~~ | resolved 2026-10-16 | — | the board's FT2232H (`0403:6010`, product "nonDigilent FletcherLake") carries JTAG on channel B; the cfg now reflects it and finds IDCODE `0x0364c093` at 10 MHz |
| `uart-tsi-port` | `examples/cluster-board.yaml` | `start` on real hardware | **resolved 2026-10-22**: D23/D24 are FT2232H channel A (`/dev/cu.usbserial-FL810398FE310`); its EEPROM was switched from 245 FIFO to UART mode and UART-TSI round-trips to the FPGA were verified (`ftdi-eeprom/README.md`). The second board will need the same one-byte change if it ships with the same EEPROM image |
| ~~`mcu-serial`, `jtag-serial`~~ | resolved 2026-10-16 for the first board | — | `CED352E2D2D85AFF` (RP2350) and `FL810398FE31` (FT2232H); each further board needs its own pair |
| `chip`, `chip-limits` | `examples/cluster-board.yaml` | correct job matching and safe voltages | the installed chip's name as jobs request it, and its approved mV range per rail |

## Scheduler-side notes

- `wait_for_completion` is one blocking request, so the slot's `firmware_timeout_seconds`
  must exceed the longest expected job. On timeout fl-agent drops the socket; the daemon and
  uart_tsi survive, and `stop` cleans them up.
- `read_uart` is polled every 20 ms by the executor; each poll is one socket round trip to
  the daemon, which hands back whatever `uart_tsi` printed since the last call.
- Shmoo voltages arrive as floats; they are rounded to whole mV and must land on a
  regulator step (5 mV on VCORE1/2; 1.25/2.5/5 mV on VCORE0 depending on its range).
- `power_on` is strict: a board with the PMIC unpopulated fails every job at step 1 with
  `PMIC_MISSING`, and one whose DIP switch holds a needed enable low fails with
  `RAIL_SWITCHED_OFF`. That is intended for production; for such a bench board use `mcu`
  passthrough commands instead.
- `power_off` disables the chip's VCORE rails and VIO. The FPGA's own rails are not under
  firmware control, so a cached bitstream survives between jobs.

## Troubleshooting

| Symptom | Look at |
|---|---|
| `DAEMON_UNAVAILABLE` | `<run-dir>/<mcu>.log`: usually an import error in the Python environment the CLI used, or `run_dir` not writable |
| `MCU_NOT_FOUND` | `lilikoi --mcu /dev/cu.usbmodemXXXX discover` to bypass serial lookup; `picotool info` for the real serial; check the board is not in BOOTSEL mode |
| `MCU_TIMEOUT` on every call | wrong firmware on the RP2350 (a legacy console image prints prompts, not tokens); reflash `lilikoi.uf2` |
| `PMIC_MISSING` | `lilikoi … mcu scan` for the per-device map; check the PMIC bus is powered |
| `RAIL_SWITCHED_OFF` | open the named position on SW6 (VIO, VCORE0) or SW17 (VCORE1, VCORE2); `mcu power status` shows the live net levels |
| `RAIL_SHARED` on `set_voltage` | the slot's `core_sel` says that rail rides on PMIC0; change it to `own` for that rail or shmoo rail 0 |
| `read_voltage 1` or `2` returns ~0 or negative while rail 0 reads fine | the CORE_SEL P-FET mux is not conducting; see the firmware reference's note on rail enables and CORE_SEL |
| `OPENOCD_FAILED` | `details.output` holds the tail of OpenOCD's log; most often adapter not found (wrong cfg interface or missing `--jtag-serial`) or IDCODE mismatch |
| `FPGA_NOT_DONE` | bitstream for another part, or `DONE` not wired to GPIO7 on this board revision; compare `mcu fpga done` with the FPGA's DONE test point |
| `wait_for_completion` returns `exit_code` 1 within a second of `start` | `<mcu>.uart_tsi.log`: uart_tsi exits 1 when it cannot open `--tsi-tty`, the ELF fails to load, or `+selfcheck` readback mismatches, which is indistinguishable from a program that returned 1. The log says which; run `uart_tsi` by hand to confirm |
| job passes on the fake but `start` hangs on hardware | UART-TSI baud mismatch between the bitstream and `--tsi-baud`, or the FPGA is held in reset (`mcu reset fpga release`) |
