"""
config.py — FMA21 Server configuration
=======================================
Edit this file to match your hardware setup.
On Raspberry Pi, the USB-RS485 adapter usually appears as
/dev/ttyACM0 or /dev/ttyUSB0.

To find the exact device name:
    ls /dev/tty*
    dmesg | grep tty   (run after plugging in the adapter)
"""


class Config:
    # ── Serial Port (RS485 / USB-RS485 adapter) ──────────────────
    # Raspberry Pi: "/dev/ttyACM0" or "/dev/ttyUSB0"
    # More robust on Debian: the stable symlink that survives replugs, e.g.
    #   "/dev/serial/by-id/usb-FTDI_FT232R_USB_UART_A10K1234-if00-port0"
    #   (see: ls -l /dev/serial/by-id/)
    # Windows (for testing): "COM3"
    SERIAL_PORT  : str   = "/dev/ttyACM0"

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
    HTTP_PORT    : int   = 5000
    DEBUG        : bool  = False    # set True only during development

    # ── Protocol ─────────────────────────────────────────────────
    # MTS600V2 control bytes
    STX          : int   = 0x01    # Start of block
    SEP          : int   = 0x02    # Field separator
    ETX          : int   = 0x04    # End of block

    # Maximum buffer size (protection against garbage bytes)
    MAX_BUF_SIZE : int   = 512
