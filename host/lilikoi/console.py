"""Read the chip's UART0 console (a separate FTDI port) while a program runs.

uart_tsi proxies only HTIF traffic, so a program that prints through UART0 is invisible to
it.  This reader opens the port before the run starts, buffers and logs everything the chip
sends, and is drained by `read_uart` alongside uart_tsi's own output."""

import threading
from pathlib import Path

import serial

from .errors import LilikoiError


class ConsoleReader:
    def __init__(self, port: str, baud: int, log_path: Path) -> None:
        self.port = port
        self.baud = baud
        self.log_path = log_path
        self._serial: serial.Serial | None = None
        self._thread: threading.Thread | None = None
        self._stop = threading.Event()
        self._lock = threading.Lock()
        self._buffer = bytearray()
        self.error: str | None = None

    def start(self) -> None:
        try:
            self._serial = serial.Serial(self.port, self.baud, timeout=0.1)
        except (serial.SerialException, OSError, ValueError) as error:
            raise LilikoiError("CONSOLE_OPEN_FAILED", str(error), port=self.port) from error
        self._serial.reset_input_buffer()  # drop whatever the previous run left in the FIFO
        self.log_path.parent.mkdir(parents=True, exist_ok=True)
        self._thread = threading.Thread(target=self._pump, name="lilikoi-console", daemon=True)
        self._thread.start()

    def _pump(self) -> None:
        assert self._serial is not None
        with self.log_path.open("ab") as log:
            while not self._stop.is_set():
                try:
                    chunk = self._serial.read(4096)
                except (serial.SerialException, OSError) as error:
                    self.error = str(error)
                    return
                if chunk:
                    with self._lock:
                        self._buffer.extend(chunk)
                    log.write(chunk)
                    log.flush()

    def take_output(self) -> bytes:
        with self._lock:
            data = bytes(self._buffer)
            self._buffer.clear()
        return data

    def stop(self) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=2)
        if self._serial is not None:
            self._serial.close()
            self._serial = None
