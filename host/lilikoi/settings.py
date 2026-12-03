"""Per-call board settings.  fl-agent owns these in cluster.yaml and passes them with every
command, so the daemon holds no configuration of its own."""

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .errors import LilikoiError


def parse_rail_limits(text: str | None) -> list[tuple[int, int] | None]:
    """'650-900,650-900,-' -> [(650, 900), (650, 900), None]; index is the rail number."""
    if not text:
        return []
    limits: list[tuple[int, int] | None] = []
    for item in text.split(","):
        item = item.strip()
        if item in ("", "-"):
            limits.append(None)
            continue
        low, sep, high = item.partition("-")
        if not sep or not low.isdigit() or not high.isdigit():
            raise LilikoiError("BAD_RAIL_LIMITS", f"expected MIN-MAX in millivolts, got {item!r}")
        limits.append((int(low), int(high)))
    return limits


def parse_core_sel(text: str | None) -> list[str | None]:
    """'own,shared' -> ['own', 'shared'] for VCORE1, VCORE2; '-' leaves a rail untouched."""
    if not text:
        return []
    out: list[str | None] = []
    for item in text.split(","):
        item = item.strip().lower()
        if item in ("", "-"):
            out.append(None)
        elif item in ("own", "shared"):
            out.append(item)
        else:
            raise LilikoiError("BAD_CORE_SEL", f"expected own or shared per rail, got {item!r}")
    if len(out) > 2:
        raise LilikoiError("BAD_CORE_SEL", "core_sel covers VCORE1 and VCORE2 only")
    return out


def parse_boot_addr(value: Any) -> int | None:
    """'0x08000000' (or a plain int) -> 134217728; empty leaves the chip's default."""
    if value is None or value == "":
        return None
    try:
        address = value if isinstance(value, int) else int(str(value), 0)
    except ValueError:
        raise LilikoiError("BAD_BOOT_ADDR", f"expected an address like 0x08000000, got {value!r}") from None
    if not 0 <= address <= 0xFFFFFFFF:
        raise LilikoiError("BAD_BOOT_ADDR", f"boot address {address:#x} does not fit the 32-bit register write")
    return address


def parse_millivolts(value: Any) -> int | None:
    if value is None or value == "":
        return None
    try:
        millivolts = int(value)
    except (TypeError, ValueError):
        raise LilikoiError("BAD_VCORE0_MV", f"expected millivolts, got {value!r}") from None
    if millivolts <= 0:
        raise LilikoiError("BAD_VCORE0_MV", f"vcore0_mv must be positive, got {millivolts}")
    return millivolts


@dataclass
class Settings:
    mcu_baud: int = 115200
    tsi_tty: str | None = None
    tsi_baud: int = 921600
    uart_tsi: str = "uart_tsi"
    selfcheck: bool = True
    openocd: str = "openocd"
    openocd_cfg: str | None = None
    jtag_serial: str | None = None
    openocd_timeout: float = 180.0
    fpga_done_timeout: float = 5.0
    rail_limits: list[tuple[int, int] | None] = field(default_factory=list)
    core_sel: list[str | None] = field(default_factory=list)
    # Address written to the boot-address register (0x1000) before hart 0 is released; the
    # DSP25 bootrom jumps there.  None leaves the chip's default (QSPI flash, 0x20000000).
    boot_addr: int | None = None
    # VCORE0 setpoint applied by power_on, within rail_limits[0].  None leaves the rail as is.
    vcore0_mv: int | None = None
    # Chip UART0 console port (separate FTDI interface) read into the job's output during a run.
    console_tty: str | None = None
    console_baud: int = 115200

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "Settings":
        settings = cls()
        for key, value in data.items():
            if key == "rail_limits":
                settings.rail_limits = parse_rail_limits(value)
            elif key == "core_sel":
                settings.core_sel = parse_core_sel(value)
            elif key == "boot_addr":
                settings.boot_addr = parse_boot_addr(value)
            elif key == "vcore0_mv":
                settings.vcore0_mv = parse_millivolts(value)
            elif hasattr(settings, key) and value is not None:
                current = getattr(settings, key)
                if isinstance(current, bool):
                    value = str(value).lower() in ("1", "true", "yes")
                elif isinstance(current, int):
                    value = int(value)
                elif isinstance(current, float):
                    value = float(value)
                setattr(settings, key, value)
        return settings

    def require_cfg(self) -> Path:
        if not self.openocd_cfg:
            raise LilikoiError("NO_OPENOCD_CFG", "program_fpga needs --openocd-cfg")
        cfg = Path(self.openocd_cfg)
        if not cfg.is_file():
            raise LilikoiError("NO_OPENOCD_CFG", f"openocd cfg not found: {cfg}")
        return cfg

    def require_tsi_tty(self) -> str:
        if not self.tsi_tty:
            raise LilikoiError("NO_TSI_TTY", "start needs --tsi-tty (the FPGA's UART-TSI port)")
        return self.tsi_tty
