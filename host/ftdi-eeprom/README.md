# FTDI EEPROM backups and the channel-A UART fix (first Fletcher Lake board)

Dumps are byte-for-byte EEPROM images (256 bytes) of the two FT2232H bridges on the
board, kept so either chip can be restored exactly.

| File | Chip | Channel A | Channel B |
|---|---|---|---|
| `fpga-ft2232h-FL810398FE31-2026-10-16.bin` | FPGA debug FT2232H (U21), PID 0x6010, strings cloned from a Digilent Nexys Video | **245 FIFO, D2XX** (as shipped) | 245 FIFO, D2XX (JTAG via MPSSE works regardless) |
| `fpga-ft2232h-FL810398FE31-2026-10-22-pre.bin` | same chip, re-read just before the fix; identical to the 10-16 dump | 245 FIFO | 245 FIFO |
| `fpga-ft2232h-FL810398FE31-2026-10-22-post.bin` | same chip, **current contents** | **UART, VCP** (byte 0 = 0x08) | 245 FIFO (unchanged) |
| `soc-ft2232h-FTB49DVI-2026-10-16.bin` | SoC debug FT2232HL (U26), PID 0x6011, no strings | UART, VCP | UART, VCP |

## Why channel A was changed (2026-10-22)

The FPGA harness (`george/fpga/.../FletcherLake/HarnessBinders.scala`) drives UART-TSI on
FPGA pins D23/D24, which are channel A's ADBUS0/ADBUS1. As shipped, the EEPROM set that
channel to 245 FIFO mode, so bytes written to `/dev/cu.usbserial-FL810398FE310` were never
transmitted: a 32 KB write at 921600 baud stalled instead of draining in 0.36 s. The fix was
agreed with the board owner and applied with `set_channel_a_uart.py`: byte 0 went from 0x01
(FIFO, D2XX) to 0x08 (UART, VCP) and the two checksum bytes were recomputed. Nothing else
changed (three bytes differ between the pre and post dumps). After a USB replug the port
drains at full rate and UART-TSI round-trips to the FPGA were verified.

The FT2232H reads its EEPROM only at power-up, so a USB replug (or board power cycle) is
needed after any EEPROM write. Note that a replug also power-cycles the FPGA and the RP2350
on this board.

## Reprogramming or restoring

`set_channel_a_uart.py <reference-dump>` uses libftdi1 via ctypes (`brew install libftdi`):

1. reads the live EEPROM, saves it as `fpga-ft2232h-<serial>-<date>-pre.bin`, and **aborts
   unless it is byte-identical to the reference dump** you pass;
2. writes a copy with byte 0 = 0x08 and a fixed-up checksum (128 words, the same control
   transfers libftdi's `ftdi_write_eeprom` issues);
3. reads back, saves `...-post.bin`, and fails loudly if the readback differs.

To restore the original FIFO image, run the same script against the post dump with
`NEW_BYTE0` edited to `0x01` (or write the 10-16 dump directly with the same control
transfers). The FTDI checksum is: start at 0xAAAA, for each 16-bit little-endian word except
the last, XOR it in and rotate left by one; store the result in the last word.

Direct writes with `ftdi_eeprom --flash-eeprom` are not used because libftdi's EEPROM builder
rejects this image ("eeprom size exceeded": the cloned Digilent strings are long), and the
raw-write path in libftdi refuses to run until that builder has succeeded.

## Second board (FL946XMNVGY1, 2026-12-02)

The same FPGA FT2232H arrived on this board with the shipped FIFO setting (byte 0 = 0x01), so
UART-TSI wrote into the void: `uart_tsi` printed "Connection succeeded" (that check only
verifies that no stray byte arrives) and every read hung. A pure-wire loopback bitstream
(D23 -> D24) returned nothing until the fix. `set_channel_a_uart_new_board.py` is the serial-aware
variant of `set_channel_a_uart.py`: it aborts unless the live image differs from the first
board's reference dump only in the serial-string bytes and the checksum, and only byte 0 and
the checksum are changed. The pre and post dumps are `fpga-ft2232h-FL946XMNVGY1-2026-12-02-*.bin`.
Replug the board's USB afterwards.
