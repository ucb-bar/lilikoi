# Lilikoi firmware reference

`lilikoi` is the single RP2350 image that fl-agent's `LilikoiBoardBackend` talks to, through
the host tooling in [`../host`](../host/README.md). It replaces the four bring-up consoles
(`hello`, `i2c_check`, `fletcherlake_diag`, `vcore_sweep`) with one machine-readable protocol
over USB CDC. The firmware owns the parts of the board the Mac cannot reach directly: the two
reset nets, the FPGA `DONE` pin, the four regulator enables, the two CORE_SEL rail-routing
lines, the PMIC I2C bus (regulators, voltage and current monitors), and the RP2350-to-FPGA
SerialTL link.

Everything chip-specific arrives with each request. The firmware stores no configuration,
and the only limits it enforces on its own are the PCB bounds compiled into it.

Source: `lilikoi.c` (protocol, GPIO), `pmic.c`/`pmic.h` (regulators, I2C scan),
`sense.c`/`sense.h` (TLA2024 voltage and PAC1952 current monitors), `serialtl_phy.c`
(PIO SerialTL transport, shared with `fletcherlake_diag`).
A protocol-faithful fake lives at `../host/lilikoi/fakes/fake_mcu.py`.

## Build and flash

```sh
cd fletcherlake
cmake -S . -B build-lilikoi -DPICO_BOARD=fletcherlake_rp2350b -DPICO_SDK_PATH=../pico-sdk
cmake --build build-lilikoi --target lilikoi -j
picotool load build-lilikoi/lilikoi.uf2 -vx
```

The `fletcherlake_rp2350b` board definition is required: the production board is the 48-GPIO
RP2350B and the SerialTL pins include GPIO32-37. It defines no default UART, because GP0/GP1
carry the PMIC I2C bus; all console traffic is USB.

PCB voltage bounds can be overridden at configure time once the real ratings are known:

```sh
cmake -S . -B build-lilikoi -DPICO_BOARD=fletcherlake_rp2350b \
  -DLILIKOI_PCB_RAIL_MIN_MV=<mv> -DLILIKOI_PCB_RAIL_MAX_MV=<mv>
```

Defaults are 400 and 1200 mV, tagged `STANDIN(pcb-bounds)` in `pmic.h`. 400 mV is the
regulators' floor, not a measured board rating.

## Boot behaviour

1. USB stdio starts. The USB serial number is the flash unique ID, so the host can find the
   board by serial rather than by `/dev/cu.usbmodem*` name.
2. GPIO7 (`FPGA_DONE`) is an input. GPIO8 (FPGA reset), GPIO9 (chip reset request), the four
   enables (GPIO22-25) and CORE_SEL1/2 (GPIO26/27) are released to high impedance, so the
   board behaves exactly as if the MCU were absent: pull-ups and DIP switches decide. The
   chip reset is never pulsed at boot.
3. I2C0 is initialised at 100 kHz and the three VCORE setpoints are snapshotted
   (see [Snapshot and restore](#snapshot-and-restore)).
4. The SerialTL PIO transport is initialised; failure is reported as `sertl=failed` in `info`
   but does not stop the firmware.
5. One banner line is printed. Nothing else is ever sent unsolicited.

```
* lilikoi 0.2.0 proto=1 uid=CED352E2D2D85AFF ready
```

## Wire protocol

One request per line, no echo, no prompt. Lines end in `\n`; `\r` is ignored.

```
request    <token> <command> [arg ...]\n
reply      <token> OK [key=value ...]\n
           <token> ERR <CODE> <message>\n
async      * <text>\n                     (banner only)
```

- The **token** is chosen by the host, must match `[A-Za-z0-9_-]+`, and is echoed on the reply.
  The host uses it to discard stale replies after a timeout. A malformed token or an
  overlong line is answered with token `?`.
- Limits: 159 characters per line, 8 arguments per command. Fields are split on spaces and tabs.
- `OK` carries zero or more `key=value` pairs. Values never contain spaces. Numbers are
  decimal unless the key ends in `code` or `status`, which are `0x..` hex.
- `ERR` codes are single uppercase words; the message is free text to the end of the line.
- Commands are processed one at a time in order. There is no queue depth beyond the USB
  buffer, so the host waits for each reply before sending the next request.

Protocol version is `proto=1` in `info`. Additive changes (new keys, new commands) keep the
version; a change to an existing key or command bumps it.

## Commands

| Command | Reply keys | Notes |
|---|---|---|
| `ping` | none | Liveness check. |
| `info` | `fw proto board uid sertl rails vsense isense pcb_min_mv pcb_max_mv` | `sertl` is `ready` or `failed`; `vsense`/`isense` are the channel counts. |
| `scan` | `isense0 isense1 vcore0 vcore1 vcore2 vsense_pmic vsense_vcore vio_dac found expected` | Each device key is `1` if it ACKed. Presence only; no registers are read. |
| `rail count` | `count` | Always `3`. |
| `rail snapshot` | `snapshotted expected` | Re-reads every rail's setpoint as the new restore baseline. |
| `rail get <n>` | rail state (below) | Reads VSET and STATUS. |
| `rail set <n> <mv> <min_mv> <max_mv>` | rail state | Writes a setpoint; see [Voltage writes](#voltage-writes). |
| `rail restore <n>` | rail state | Writes the snapshotted setpoint back. |
| `rail restore all` | `restored expected` | `ERR I2C` with the same keys if any rail failed. |
| `fpga done` | `done` | Level on GPIO7. |
| `reset fpga\|chip assert` | `fpga_reset chip_reset done` | Drives the net. |
| `reset fpga\|chip release` | same | Back to high impedance. |
| `reset fpga\|chip pulse [ms]` | same | Assert, hold 1..10000 ms (default 10), release. Blocks for the duration. |
| `sertl status` | `ready clk out_valid out_ready in_valid in_ready rx_phits tx_phits` | Pin levels and PIO counters. |
| `sertl clear` | `cleared` | Zeroes the counters. |
| `sertl rx [n]` | `phits count` | Drains up to `n` (1..32, default 16) received 4-bit phits as hex nibbles. Never transmits. |
| `sense v <ch>` | `ch name mv raw` | One TLA2024 single-shot conversion, 1 mV per LSB. Channels in [Sense channels](#sense-channels). |
| `sense i <ch>` | `ch name ma vsense_uv vbus_mv raw_vsense raw_vbus` | PAC1952 refresh then read; current from the 5 mΩ shunt. |
| `sense all` | `<name>_mv` ×8, `<name>_ma` ×4 | Every channel in one reply; a failed channel reads `err`. Takes about 10 ms. |
| `power status` | `vio_en vcore0_en vcore1_en vcore2_en held_low` | Enable net levels as the regulators see them (`1` = enabled) and which ones this firmware is holding low (`none` or a comma list). |
| `power on [list]` | same | Releases the listed enables (default `all`) in the order vio, vcore0, vcore1, vcore2, 5 ms apart. |
| `power off [list]` | same | Drives the listed enables low in the reverse order. |
| `coresel get` | `sel1 sel2 vcore1_src vcore2_src held_low` | `src` is `shared` (rail fed from PMIC0, the 20 A regulator) or `own`. |
| `coresel set <1\|2> <own\|shared>` | same | `own` drives CORE_SELn low; `shared` releases it to its pull-up. |

Rail state keys: `rail name mv code step_uv status snapshot_mv`. `name` is `vcore0..2`,
`mv` is the setpoint decoded from `code`, `step_uv` is the regulator's current resolution,
`status` is the raw status register, and `snapshot_mv` is the restore baseline (`0` if no
snapshot exists). On an `ERR` from `rail set` other than `FAULT`, the state keys are zero.

Rail numbers match the scheduler's integer `rail` argument: `set_voltage(1, 0.75)` becomes
`rail set 1 750 <min> <max>`.

## Error codes

| Code | Origin | Meaning |
|---|---|---|
| `BAD_REQUEST` | parser | Malformed token, missing command, bad argument, line too long. The message gives the usage. |
| `UNKNOWN` | parser | Unrecognised command word. |
| `BAD_CHANNEL` | `sense` | Voltage channel outside `0..7` or current channel outside `0..3`. |
| `TIMEOUT` | `sense v` | The ADC never reported its conversion complete (4 ms). |
| `BAD_RAIL` | `rail` | Rail index outside `0..2`. |
| `NO_SNAPSHOT` | `rail set/restore` | No baseline for this rail (its I2C read failed at boot and `rail snapshot` has not succeeded since). |
| `PCB_BOUND` | `rail set` | The host's `min_mv..max_mv` is inverted or extends outside the compiled PCB bounds. |
| `RANGE` | `rail set` | `mv` is outside `min_mv..max_mv`. |
| `UNREPRESENTABLE` | `rail set` | `mv` is not exactly `400 mV + code × step` for a code in `0..255`. |
| `I2C` | any PMIC access | A transfer did not ACK or timed out (10 ms). |
| `READBACK` | `rail set/restore` | The register read back differently from what was written. |
| `FAULT` | `rail set` | The regulator's status showed a severe flag 20 ms after the write. |

## Voltage writes

`rail set` is the only command that changes board state beyond the resets. Its sequence:

1. Reject if the rail has no snapshot.
2. Reject with `PCB_BOUND` unless `LILIKOI_PCB_RAIL_MIN_MV ≤ min_mv ≤ max_mv ≤ LILIKOI_PCB_RAIL_MAX_MV`.
   This is the whole of the firmware's chip-independence: the host's limits must fit the
   board, but the firmware does not know or care which chip they describe.
3. Reject with `RANGE` unless `min_mv ≤ mv ≤ max_mv`.
4. Convert to a register code; reject with `UNREPRESENTABLE` if it does not land on a step.
5. Read STATUS once to clear latched flags.
6. Write the setpoint register, read it back. Mismatch restores the snapshot and returns `READBACK`.
7. Wait 20 ms, read STATUS. A severe flag restores the snapshot and returns `FAULT`.

Invariant for the host: after any `ERR` from `rail set` that follows the write, the rail is
back at its snapshot value. Only `OK` leaves the new setpoint in place.

### Regulators

| Rail | Address | Part | Setpoint reg | Status reg | Step | Severe mask |
|---|---|---|---|---|---|---|
| `vcore0` | `0x45` | TPS6287B | `0x00` VSET | `0x04` | 1.25, 2.5 or 5 mV by CONTROL2 bits [3:2] (read at snapshot) | `0x3c` |
| `vcore1` | `0x47` | TPS628681A | `0x01` VOUT1 | `0x05` | 5 mV | `0x19` |
| `vcore2` | `0x40` | TPS628681A | `0x01` VOUT1 | `0x05` | 5 mV | `0x19` |

Setpoint in mV is `400 + code × step`. The firmware changes setpoints only; it does not touch
`CORE_SEL1`/`CORE_SEL2`, so the rail routing switches decide which test point a change reaches.

### Snapshot and restore

A snapshot is the setpoint register value recorded per rail, taken at boot and again on every
`rail snapshot`. `rail restore` writes it back. The host's `power_on` issues `rail snapshot`,
so a later `power_off` restores whatever the rails held when the job's power-on ran, not
necessarily the factory default. A set followed by `rail snapshot` makes that set the new
baseline; the host never does this inside a job.

## Rail enables and CORE_SEL

Every enable net (`VIO_EN`, `VCORE0_EN`, `VCORE1_EN`, `VCORE2_EN`) is the regulator's EN pin,
a 10 kΩ pull-up to 3.3 V, and one position of a DIP switch (SW6 for VIO and VCORE0, SW17 for
VCORE1 and VCORE2) that shorts the net to ground. The firmware therefore drives these
open-drain: low to disable, high impedance to enable. It never drives high, because a closed
switch would short the GPIO. `power status` reports the net level, so a rail whose switch is
closed shows `_en=0` even after `power on`; the host turns that into `RAIL_SWITCHED_OFF`.

VCORE0 always comes from PMIC0 (0x45, 20 A). VCORE1 and VCORE2 each pass through a pair of
P-channel FETs selected by `CORE_SEL1` (GPIO26) and `CORE_SEL2` (GPIO27): with the line high
(its pull-up default) the rail is fed from PMIC0; driven low, from its own regulator (0x47 or
0x40). A write to 0x47 or 0x40 therefore changes nothing at the chip while that rail is
`shared`; the host refuses such writes with `RAIL_SHARED`. The host also disables the
regulator that is not selected so the two cannot fight through the FET body diodes.

Observed on the first board (2026-10-16): with every enable high and CORE_SEL at its default,
PMIC0/1/2 sat at their register defaults (400, ~405, ~450 mV), VCORE0 read 400 mV at the load,
and VCORE1/VCORE2 read as floating (slightly negative). Switching either rail to `own` with
`coresel set` changed the CORE_SEL level but not the load voltage: PMIC1 and PMIC2 kept their
~405/~450 mV outputs while VCORE1/VCORE2 stayed floating. At these rail voltages a P-FET whose
gate is pulled to 0 V has |Vgs| below its threshold, so the mux does not conduct in either
position until the selected regulator is raised well above 1 V. This is a board-level question
for the designer; `sense v 1` and `sense v 2` show what the chip actually receives.

## Sense channels

Voltage (`sense v`), 1 mV resolution, TLA2024 ADCs:

| ch | name | measures | ADC |
|---|---|---|---|
| 0 | `vcore0` | VCORE0 at the SODIMM | 0x49 AIN2 |
| 1 | `vcore1` | VCORE1 at the SODIMM | 0x49 AIN1 |
| 2 | `vcore2` | VCORE2 at the SODIMM | 0x49 AIN0 |
| 3 | `vio` | VIO at the SODIMM | 0x49 AIN3 |
| 4 | `pmic0` | PMIC0 regulator output | 0x48 AIN1 |
| 5 | `pmic1` | PMIC1 regulator output | 0x48 AIN2 |
| 6 | `pmic2` | PMIC2 regulator output | 0x48 AIN3 |
| 7 | `vio_ldo` | VIO LDO output, before its shunt | 0x48 AIN0 |

Current (`sense i`), PAC1952T-2 monitors (32 V bus range, 100 mV shunt range), 5 mΩ shunts:

| ch | name | monitor | channel |
|---|---|---|---|
| 0 | `vcore0` | 0x10 | 1 |
| 1 | `vcore1` | 0x1f | 2 |
| 2 | `vcore2` | 0x1f | 1 |
| 3 | `vio` | 0x10 | 2 |

`vbus_mv` on a current channel is the same node the voltage ADC sees, which gives a cheap
cross-check between the two parts.

## GPIO map

| GPIO | Function | Direction and polarity |
|---|---|---|
| 0, 1 | I2C0 SDA/SCL (`SDA_PMIC`/`SCL_PMIC`), 100 kHz | — |
| 7 | `FPGA_DONE` | input |
| 8 | FPGA reset | drive **high** to assert, high-Z to release |
| 9 | Chip reset request | drive **low** to press the reset button, high-Z to release |
| 10 | `BOOT_SEL` (shared with SW7 position 1) | not driven yet |
| 12-18, 32-37 | 4-bit SerialTL to the FPGA | see the pin table in [`../README.md`](../README.md#rp2350-to-fpga-serialtl-assignment) |
| 22, 23, 24, 25 | `VIO_EN`, `VCORE0_EN`, `VCORE1_EN`, `VCORE2_EN` | open-drain: low disables, high-Z enables |
| 26, 27 | `CORE_SEL1`, `CORE_SEL2` | open-drain: low = own regulator, high-Z = shared PMIC0 |

GPIO9 only simulates the reset button. Which polarity reaches the chip is set in hardware by
SW7 `RESET_DIR`, so the firmware has no polarity parameter and does not need to know which
chip is installed.

## Other devices on the PMIC bus

`scan` probes these addresses.

| Key | Address | Part | Driven by |
|---|---|---|---|
| `vcore0`, `vcore1`, `vcore2` | `0x45`, `0x47`, `0x40` | TPS6287B, TPS628681A ×2 | `rail` |
| `isense0`, `isense1` | `0x10`, `0x1f` | PAC1952T-2 | `sense i` |
| `vsense_pmic`, `vsense_vcore` | `0x48`, `0x49` | TLA2024 | `sense v` |
| `vio_dac` | `0x54` | TPL0102 digipot setting the VIO LDO | presence only; did not ACK on the first board |

## Talking to it by hand

Through the host CLI, which finds the port by serial number and handles tokens:

```sh
lilikoi --mcu E6614C311B7A2B32 mcu info
lilikoi --mcu E6614C311B7A2B32 mcu rail get 1
lilikoi --mcu E6614C311B7A2B32 mcu reset fpga pulse 50
```

Or directly with a terminal (any token works; `115200` is ignored by USB CDC):

```
$ screen /dev/cu.usbmodem1101 115200
a info
a OK fw=0.1.0 proto=1 board=fletcherlake_rp2350b uid=E6614C311B7A2B32 sertl=ready rails=3 pcb_min_mv=400 pcb_max_mv=1200
b rail set 1 750 650 900
b OK rail=1 name=vcore1 mv=750 code=0x46 step_uv=5000 status=0x00 snapshot_mv=800
c rail set 1 950 650 900
c ERR RANGE rail=0 name=vcore1 mv=0 code=0x00 step_uv=0 status=0x00 snapshot_mv=0
d rail restore 1
d OK rail=1 name=vcore1 mv=800 code=0x50 step_uv=5000 status=0x00 snapshot_mv=800
```

## What is not here yet

| Tag | Blocks | Needed |
|---|---|---|
| `STANDIN(pcb-bounds)` | nothing functionally, but the default bounds are a guess | VCORE trace and load ratings |

Not implemented but wired: `BOOT_SEL` on GPIO10 and the VIO set-point digipot at 0x54.

`set_frequency` has no firmware component at all: the clock path (FPGA PLL or an external
generator) is the host daemon's `STANDIN(clock-source)`.
