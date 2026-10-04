"""
serial_reader.py — Background RS485 reader for FMA21
======================================================
Opens the USB-RS485 port and continuously reads bytes in a background
thread, assembles complete STX…ETX frames, and passes them to the parser.

If the adapter disappears (USB unplugged, cable glitch, EIO), the thread
closes the port and keeps trying to reopen it every RECONNECT_DELAY
seconds until close() is called explicitly.
"""

from __future__ import annotations

import threading
import time
import logging
from typing import Optional

try:
    import serial
    import serial.tools.list_ports
    PYSERIAL_OK = True
except ImportError:
    PYSERIAL_OK = False

from fma_parser import parse_raw_frame
from state import CompetitionState
from config import Config

log = logging.getLogger("fma21.serial")

STX = Config.STX
ETX = Config.ETX


class SerialReader:
    """
    Manages opening/closing the serial port and the background reader thread.
    Public methods:
        open(...)    → (ok: bool, msg: str)
        close()      → (ok: bool, msg: str)
        status()     → dict
        list_ports() → dict
    """

    def __init__(self, cfg: Config, state: CompetitionState):
        self._cfg    = cfg
        self._state  = state
        self._lock   = threading.Lock()   # guards _port / _thread / _stop
        self._ctl    = threading.Lock()   # serializes open() / close()
        self._port: Optional["serial.Serial"] = None
        self._thread: Optional[threading.Thread] = None
        self._stop   = threading.Event()  # replaced for every new thread

        # Current connection parameters (used by status() and reconnects)
        self._port_name = ""
        self._baudrate  = 0
        self._bytesize  = 8
        self._parity    = "N"
        self._stopbits  = 1.0
        self._timeout   = 1.0

        # Counters for monitoring
        self.frames_received = 0
        self.parse_errors    = 0
        self.reconnects      = 0
        self.last_frame_ts   = 0.0

    # ── Public API ───────────────────────────────────────────────

    def open(self, port: str, baudrate: int = 9600, bytesize: int = 8,
             parity: str = "N", stopbits: float = 1.0,
             timeout: float = 1.0, retry: bool = False) -> tuple[bool, str]:
        """
        Open the serial port and start the background reader thread.
        retry=False: fail immediately if the port cannot be opened (admin panel).
        retry=True:  start the thread anyway and keep trying (server startup,
                     when the adapter may not be plugged in yet).
        """
        if not PYSERIAL_OK:
            return False, "pyserial is not installed. Run: sudo apt install python3-serial"

        with self._ctl:
            if self.is_active():
                return False, f"Port {self._port_name} is already open. Close it first."

            self._port_name = port
            self._baudrate  = baudrate
            self._bytesize  = bytesize
            self._parity    = parity
            self._stopbits  = stopbits
            self._timeout   = timeout

            try:
                ser = self._open_serial()
            except (OSError, ValueError) as e:  # SerialException is an OSError
                if not retry:
                    return False, f"Failed to open {port}: {e}"
                log.warning("Cannot open %s yet (%s), will keep retrying", port, e)
                ser = None

            stop = threading.Event()
            thread = threading.Thread(
                target=self._run,
                args=(stop, ser),
                name="fma21-reader",
                daemon=True,
            )
            with self._lock:
                self._stop   = stop
                self._thread = thread
            thread.start()

        if ser is None:
            self._state.set_connected(False, port, reconnecting=True)
            return True, f"{port} not available, retrying every {self._cfg.RECONNECT_DELAY:g} s"
        return True, f"Connected: {port} @ {baudrate} baud"

    def close(self) -> tuple[bool, str]:
        """Stop the reader thread (and any reconnect attempts) and close the port."""
        with self._ctl:
            with self._lock:
                thread = self._thread
                port   = self._port
                if thread is None or not thread.is_alive():
                    return False, "Port is not open"
                self._stop.set()
                self._thread = None

            # Wake up a read() blocked for up to `timeout` seconds
            if port is not None:
                try:
                    port.cancel_read()
                except Exception:
                    pass

            thread.join(timeout=self._timeout + 2)
            if thread.is_alive():
                log.warning("Reader thread did not stop in time")

        self._state.set_connected(False, self._port_name)
        log.info("Closed %s", self._port_name)
        return True, f"Port {self._port_name} closed"

    def is_active(self) -> bool:
        """True while a reader thread is running (connected or reconnecting)."""
        with self._lock:
            return self._thread is not None and self._thread.is_alive()

    def is_open(self) -> bool:
        """True while the port is actually open and being read."""
        with self._lock:
            return self._port is not None and self._port.is_open

    def status(self) -> dict:
        connected = self.is_open()
        return {
            "connected":       connected,
            "reconnecting":    self.is_active() and not connected,
            "port":            self._port_name,
            "baudrate":        self._baudrate,
            "bytesize":        self._bytesize,
            "parity":          self._parity,
            "stopbits":        self._stopbits,
            "frames_received": self.frames_received,
            "parse_errors":    self.parse_errors,
            "reconnects":      self.reconnects,
            "last_frame_ts":   self.last_frame_ts,
            "pyserial":        PYSERIAL_OK,
        }

    def list_ports(self) -> dict:
        """Return a list of available serial ports on the system."""
        if not PYSERIAL_OK:
            return {"error": "pyserial is not installed", "ports": []}
        ports = []
        for p in serial.tools.list_ports.comports():
            ports.append({
                "device":      p.device,
                "description": p.description or p.device,
                "hwid":        p.hwid or "",
                # Flag likely RS485/USB-serial candidates
                "likely_rs485": any(x in (p.description or "").upper()
                                    for x in ("USB", "RS485", "RS-485", "UART", "CH340",
                                              "CP210", "FTDI", "PL230", "ACM")),
            })
        # Put likely candidates first
        ports.sort(key=lambda x: (not x["likely_rs485"], x["device"]))
        return {"ports": ports, "count": len(ports)}

    # ── Background thread ────────────────────────────────────────

    def _open_serial(self) -> "serial.Serial":
        return serial.Serial(
            port=self._port_name,
            baudrate=self._baudrate,
            bytesize=self._bytesize,
            parity=self._parity,
            stopbits=self._stopbits,
            timeout=self._timeout,
        )

    def _run(self, stop: threading.Event, ser: Optional["serial.Serial"]):
        """
        Thread body: (re)open the port, read until an error, repeat.
        `stop` belongs to this thread only, so a thread left over from a
        previous open() can never pick up a newer port.
        """
        log.info("Reader thread started")
        failed_attempts = 0

        while not stop.is_set():
            if ser is None:
                try:
                    ser = self._open_serial()
                except (OSError, ValueError) as e:
                    failed_attempts += 1
                    # Log the first failure loudly, then quietly every ~minute
                    lvl = logging.WARNING if failed_attempts % 30 == 1 else logging.DEBUG
                    log.log(lvl, "Reconnect to %s failed (%d): %s",
                            self._port_name, failed_attempts, e)
                    stop.wait(self._cfg.RECONNECT_DELAY)
                    continue
                self.reconnects += 1

            with self._lock:
                if stop.is_set():          # close() raced with the reopen
                    ser.close()
                    break
                self._port = ser
            failed_attempts = 0
            self._state.set_connected(True, self._port_name)
            log.info("Opened %s @ %d %d%s%s", self._port_name, self._baudrate,
                     self._bytesize, self._parity, self._stopbits)

            try:
                self._read_loop(ser, stop)
            except Exception as e:
                if not stop.is_set():
                    log.error("Serial error on %s: %s — reconnecting", self._port_name, e)
                    self._state.broadcast("device_error", {"message": str(e)})
            finally:
                with self._lock:
                    if self._port is ser:
                        self._port = None
                try:
                    ser.close()
                except Exception:
                    pass
                ser = None

            if not stop.is_set():
                self._state.set_connected(False, self._port_name, reconnecting=True)
                stop.wait(self._cfg.RECONNECT_DELAY)

        # close() may arrive before the first iteration: the port handed
        # over by open() must not leak
        if ser is not None:
            try:
                ser.close()
            except Exception:
                pass
        log.info("Reader thread stopped")

    def _read_loop(self, ser: "serial.Serial", stop: threading.Event):
        """
        Continuous byte-reading loop for RS485.
        Algorithm:
          1. Accumulate incoming bytes in a buffer.
          2. Find STX (0x01) — start of frame.
          3. Find ETX (0x04) — end of frame.
          4. Pass the complete frame to the parser.
        Any serial/OS error propagates to _run(), which reopens the port.
        """
        buf: list[int] = []

        while not stop.is_set():
            # Read available bytes (at least 1 to avoid busy-looping)
            waiting = ser.in_waiting
            chunk = ser.read(waiting if waiting > 0 else 1)

            if not chunk:
                time.sleep(0.005)
                continue

            buf.extend(chunk)

            # Guard against buffer overflow from garbage data
            if len(buf) > self._cfg.MAX_BUF_SIZE:
                log.warning("Buffer overflow (%d bytes), flushing", len(buf))
                buf.clear()
                continue

            # Extract all complete frames from the buffer
            self._extract_frames(buf)

    def _extract_frames(self, buf: list[int]):
        """
        Mutates buf in place: extracts and processes all complete STX…ETX frames.
        Leaves any incomplete tail in buf for the next read cycle.
        """
        while True:
            # Locate STX
            try:
                start = buf.index(STX)
            except ValueError:
                buf.clear()  # no STX found — entire buffer is garbage
                return

            # Discard garbage bytes before STX
            if start > 0:
                log.debug("Discarding %d garbage bytes before STX", start)
                del buf[:start]

            # Locate ETX after STX
            try:
                end = buf.index(ETX, 1)
            except ValueError:
                return  # frame not yet complete — wait for more data

            # Complete frame found
            frame_bytes = bytes(buf[: end + 1])
            del buf[: end + 1]

            self._process_frame(frame_bytes)

    def _process_frame(self, frame: bytes):
        """Parse a frame and push the result into the competition state."""
        try:
            parsed = parse_raw_frame(frame)
            self.frames_received += 1
            self.last_frame_ts = time.time()
            self._state.update(parsed)
            log.debug("Frame #%d parsed OK (%d bytes)", self.frames_received, len(frame))
        except Exception as e:
            self.parse_errors += 1
            log.warning("Parse error (frame #%d): %s — hex: %s",
                        self.frames_received, e,
                        " ".join(f"{b:02x}" for b in frame[:32]))
            self._state.broadcast("device_error", {"message": f"Parse error: {e}"})
