"""
config.py — FMA21 Server configuration
=======================================
Edit this file to match your hardware setup.
On Raspberry Pi, the USB-RS485 adapter usually appears as
/dev/ttyACM0 or /dev/ttyUSB0.

To find the exact device name:
    ls /dev/tty*
    dmesg | grep tty   (run after plugging in the adapter)

Site-specific settings (piste id, relay URL, token, serial port) are not
kept in git. They come from the settings file written by the /admin page
(see settings.py; /var/lib/fma21/fma21.env under systemd), falling back
to environment variables of the same name, then to the defaults below.
"""

import os

import settings

_FILE = settings.load()


def _get(name: str, default: str) -> str:
    if name in _FILE:
        return _FILE[name]
    return os.environ.get(name, default)


def _get_bool(name: str, default: bool) -> bool:
    val = _get(name, "")
    if val == "":
        return default
    return val.strip().lower() in ("1", "true", "yes", "on")


class Config:
    # ── Serial Port (RS485 / USB-RS485 adapter) ──────────────────
    # Raspberry Pi: "/dev/ttyACM0" or "/dev/ttyUSB0"
    # More robust on Debian: the stable symlink that survives replugs, e.g.
    #   "/dev/serial/by-id/usb-FTDI_FT232R_USB_UART_A10K1234-if00-port0"
    #   (see: ls -l /dev/serial/by-id/)
    # Windows (for testing): "COM3"
    SERIAL_PORT  : str   = _get("FMA21_SERIAL_PORT", "/dev/ttyACM0")

    # Port parameters for FMA21 (refer to Uhlmann documentation)
    BAUDRATE     : int   = 9600
    BYTESIZE     : int   = 8        # 8 data bits
    PARITY       : str   = "N"      # N = None, E = Even, O = Odd
    STOPBITS     : float = 1.0      # 1 stop bit
    TIMEOUT      : float = 1.0      # read timeout in seconds

    # Open the port automatically on server startup
    AUTO_CONNECT : bool  = True

    # Seconds between reopen attempts after the adapter disappears
    # (or while it is not plugged in yet at startup)
    RECONNECT_DELAY : float = 2.0

    # ── Web Server ────────────────────────────────────────────────
    HTTP_PORT    : int   = int(os.environ.get("FMA21_HTTP_PORT", "5000"))
    DEBUG        : bool  = False    # set True only during development

    # ── Protocol ─────────────────────────────────────────────────
    # MTS600V2 control bytes
    STX          : int   = 0x01    # Start of block
    SEP          : int   = 0x02    # Field separator
    ETX          : int   = 0x04    # End of block

    # Maximum buffer size (protection against garbage bytes)
    MAX_BUF_SIZE : int   = 512

    # ── Uplink to the remote relay (Render) ──────────────────────
    # Piste identifier shown in the relay URL: /piste/<PISTE_ID>
    # Letters, digits, "-" and "_" only (e.g. "1", "2", "A", "final").
    PISTE_ID       : str   = _get("FMA21_PISTE_ID", "1")

    # The four values below can be changed at runtime from /admin.
    # Relay ingest endpoint WITHOUT the piste id, e.g.
    #   wss://fma21-relay.onrender.com/ingest
    # Empty → uplink disabled (local-only mode).
    RELAY_URL      : str   = _get("FMA21_RELAY_URL", "")

    # Shared secret, must match RELAY_TOKEN on the relay
    RELAY_TOKEN    : str   = _get("FMA21_RELAY_TOKEN", "")

    UPLINK_ENABLED : bool  = _get_bool("FMA21_UPLINK_ENABLED", True)

    # Heartbeat to the relay. The relay shows the piste offline after
    # EDGE_TIMEOUT (3 s) without any message, so a pulled cable or power
    # cut is visible to viewers within ~3 s. ~15 bytes per ping.
    # Also keeps a free Render instance from spinning down.
    UPLINK_PING_INTERVAL : float = 1.0

    # Reconnect when the relay has not answered for this long
    # (half-open TCP after the venue network dropped the connection)
    UPLINK_DEAD_AFTER    : float = 10.0

    # Max backoff between reconnect attempts. A sleeping free Render
    # instance needs ~30-60 s to wake up, so attempts keep going.
    UPLINK_MAX_BACKOFF   : float = 30.0
