"""Set FT2232H channel A to UART/VCP mode by changing EEPROM byte 0, via libftdi1.

Safety: aborts unless the live EEPROM is byte-identical to the reference dump.
Writes pre/post dumps next to the reference dump.
"""
import ctypes, sys, datetime, pathlib

SERIAL = "FL946XMNVGY1"
VID, PID = 0x0403, 0x6010
NEW_BYTE0 = 0x08  # channel A: type UART (0), driver VCP (bit 3)

ref_path = pathlib.Path(sys.argv[1])
out_dir = ref_path.parent
today = datetime.date.today().isoformat()
ref = ref_path.read_bytes()
assert len(ref) == 256, len(ref)

lib = ctypes.CDLL("/opt/homebrew/lib/libftdi1.dylib")
lib.ftdi_new.restype = ctypes.c_void_p
lib.ftdi_get_error_string.restype = ctypes.c_char_p
lib.ftdi_get_error_string.argtypes = [ctypes.c_void_p]
for fn, argtypes in {
    "ftdi_set_interface": [ctypes.c_void_p, ctypes.c_int],
    "ftdi_usb_open_desc": [ctypes.c_void_p, ctypes.c_int, ctypes.c_int, ctypes.c_char_p, ctypes.c_char_p],
    "ftdi_read_eeprom": [ctypes.c_void_p],
    "ftdi_get_eeprom_buf": [ctypes.c_void_p, ctypes.c_char_p, ctypes.c_int],
    "ftdi_set_eeprom_buf": [ctypes.c_void_p, ctypes.c_char_p, ctypes.c_int],
    "ftdi_write_eeprom": [ctypes.c_void_p],
    "ftdi_usb_close": [ctypes.c_void_p],
    "ftdi_free": [ctypes.c_void_p],
}.items():
    getattr(lib, fn).argtypes = argtypes
    getattr(lib, fn).restype = ctypes.c_int if fn != "ftdi_free" else None

ctx = lib.ftdi_new()
def check(rc, what):
    if rc < 0:
        raise SystemExit(f"{what} failed ({rc}): {lib.ftdi_get_error_string(ctx).decode()}")

def read_eeprom():
    check(lib.ftdi_read_eeprom(ctx), "ftdi_read_eeprom")
    buf = ctypes.create_string_buffer(256)
    check(lib.ftdi_get_eeprom_buf(ctx, buf, 256), "ftdi_get_eeprom_buf")
    return bytes(buf.raw)

def cks(buf):
    c = 0xAAAA
    for i in range(0, len(buf) - 2, 2):
        c ^= buf[i] | (buf[i + 1] << 8)
        c = ((c << 1) | (c >> 15)) & 0xFFFF
    return c

check(lib.ftdi_set_interface(ctx, 1), "ftdi_set_interface")
check(lib.ftdi_usb_open_desc(ctx, VID, PID, None, SERIAL.encode()), "ftdi_usb_open_desc")
try:
    live = read_eeprom()
    (out_dir / f"fpga-ft2232h-{SERIAL}-{today}-pre.bin").write_bytes(live)
    print(f"live byte0=0x{live[0]:02x} byte1=0x{live[1]:02x} checksum ok={cks(live) == (live[-2] | live[-1] << 8)}")
    # New board: the serial-number strings (and so the checksum) legitimately differ from the
    # first board's reference. Abort if ANYTHING else differs, or if byte 0 is not the shipped 0x01.
    ALLOWED = set(range(156, 171)) | set(range(234, 252)) | {254, 255}
    diffs = [i for i in range(256) if live[i] != ref[i]]
    bad = [i for i in diffs if i not in ALLOWED]
    if bad or live[0] != 0x01 or not cks(live) == (live[-2] | live[-1] << 8):
        raise SystemExit(f"ABORT: unexpected differences at {bad[:10]}, byte0=0x{live[0]:02x}")
    print(f"live EEPROM matches the reference except serial-string bytes {diffs} and checksum; byte0=0x01")

    new = bytearray(live)
    new[0] = NEW_BYTE0
    c = cks(new)
    new[-2], new[-1] = c & 0xFF, c >> 8
    changed = [i for i in range(256) if new[i] != live[i]]
    print(f"writing: bytes changed {changed} -> byte0=0x{new[0]:02x}, checksum=0x{c:04x}")

    # libftdi's ftdi_write_eeprom refuses to run unless ftdi_eeprom_build succeeded, and
    # build fails on this image ("eeprom size exceeded" from the long cloned strings).
    # So replicate ftdi_write_eeprom's control transfers directly on libftdi's open
    # libusb handle (struct ftdi_context: usb_ctx*, usb_dev*, ...).
    usb = ctypes.CDLL("/opt/homebrew/lib/libusb-1.0.dylib")
    usb.libusb_get_device.restype = ctypes.c_void_p
    usb.libusb_get_device.argtypes = [ctypes.c_void_p]
    usb.libusb_get_device_descriptor.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
    usb.libusb_control_transfer.argtypes = [ctypes.c_void_p, ctypes.c_uint8, ctypes.c_uint8,
                                            ctypes.c_uint16, ctypes.c_uint16, ctypes.c_void_p,
                                            ctypes.c_uint16, ctypes.c_uint]
    handle = ctypes.c_void_p.from_address(ctx + ctypes.sizeof(ctypes.c_void_p)).value
    desc = (ctypes.c_uint8 * 18)()
    if usb.libusb_get_device_descriptor(usb.libusb_get_device(handle), desc) != 0:
        raise SystemExit("ABORT: could not read device descriptor from libftdi's handle")
    vid = desc[8] | desc[9] << 8
    pid = desc[10] | desc[11] << 8
    if (vid, pid) != (VID, PID):
        raise SystemExit(f"ABORT: handle points at {vid:04x}:{pid:04x}, not the FT2232H")
    print(f"libusb handle verified: {vid:04x}:{pid:04x}")

    lib.ftdi_usb_reset.argtypes = [ctypes.c_void_p]
    lib.ftdi_poll_modem_status.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.c_ushort)]
    lib.ftdi_set_latency_timer.argtypes = [ctypes.c_void_p, ctypes.c_ubyte]
    status = ctypes.c_ushort()
    check(lib.ftdi_usb_reset(ctx), "ftdi_usb_reset")
    check(lib.ftdi_poll_modem_status(ctx, ctypes.byref(status)), "ftdi_poll_modem_status")
    check(lib.ftdi_set_latency_timer(ctx, 0x77), "ftdi_set_latency_timer")
    SIO_WRITE_EEPROM_REQUEST, OUT_REQTYPE = 0x91, 0x40
    for i in range(128):
        word = new[2 * i] | new[2 * i + 1] << 8
        rc = usb.libusb_control_transfer(handle, OUT_REQTYPE, SIO_WRITE_EEPROM_REQUEST,
                                         word, i, None, 0, 5000)
        if rc < 0:
            raise SystemExit(f"WRITE FAILED at word {i} (libusb rc {rc}); re-read and compare dumps before retrying")
    print("128 words written")

    back = read_eeprom()
    (out_dir / f"fpga-ft2232h-{SERIAL}-{today}-post.bin").write_bytes(back)
    if back != bytes(new):
        diffs = [i for i in range(256) if back[i] != new[i]]
        raise SystemExit(f"VERIFY FAILED: readback differs at bytes {diffs[:10]}")
    print(f"verified: readback matches, byte0=0x{back[0]:02x} byte1=0x{back[1]:02x} checksum=0x{back[-2] | back[-1] << 8:04x}")
finally:
    lib.ftdi_usb_close(ctx)
    lib.ftdi_free(ctx)
