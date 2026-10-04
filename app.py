"""
app.py — FMA21 Fencing Scoreboard Server
=========================================
Raspberry Pi 3 + Uhlmann FMA21 via USB-RS485 adapter.

Project layout:
    fma21_server/
    ├── app.py                  ← this file
    ├── config.py               ← settings (port, baudrate, etc.)
    ├── parser.py               ← MTS600V2 protocol parser
    ├── serial_reader.py        ← background RS485 reader thread
    ├── state.py                ← global competition state
    ├── templates/
    │   ├── index.html          ← scoreboard (real-time, SSE)
    │   └── admin.html          ← admin panel
    └── static/

Endpoints:
    GET  /                  → scoreboard (hall display / OBS)
    GET  /admin             → admin panel (port config, raw log)
    GET  /api/state         → current state as JSON (for titling station)
    GET  /api/stream        → SSE stream of state updates (EventSource)
    GET  /api/ports         → list of available RS485/USB ports
    POST /api/serial/open   → open serial port
    POST /api/serial/close  → close serial port
    GET  /api/serial/status → connection status

Running on Raspberry Pi:
    sudo apt install python3-flask python3-serial
    python3 app.py

    Or via systemd (recommended):
    sudo systemctl start fma21
"""

from flask import Flask, render_template, request, jsonify, Response
import json
import time
import logging

from config import Config
from state import competition_state
from serial_reader import SerialReader
from parser import parse_raw_frame

# ── Logging ──────────────────────────────────────────────────────
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    datefmt="%H:%M:%S",
)
log = logging.getLogger("fma21")

# ── Flask ────────────────────────────────────────────────────────
app = Flask(__name__)
cfg = Config()

# ── Serial Reader (singleton) ────────────────────────────────────
reader = SerialReader(cfg, competition_state)


# ════════════════════════════════════════════════════════════════
# Pages
# ════════════════════════════════════════════════════════════════

@app.route("/")
def scoreboard():
    """
    Scoreboard — main display page for:
      - large hall screens
      - OBS Browser Source (URL: http://raspberry:5000/)
      - any browser on the local network
    Updates in real time via SSE (no page reload needed).
    """
    return render_template("index.html")


@app.route("/admin")
def admin():
    """Admin panel: serial port configuration and raw byte log."""
    return render_template("admin.html",
                           config=cfg,
                           serial_status=reader.status())


# ════════════════════════════════════════════════════════════════
# API — competition state (JSON for titling station)
# ════════════════════════════════════════════════════════════════

@app.route("/api/state")
def api_state():
    """
    Current competition state as JSON.

    Example response:
    {
      "ts": 1716550000.123,
      "connected": true,
      "timer": {
        "display": "02:45",
        "minutes": "02",
        "seconds": "45",
        "running": true
      },
      "score": {
        "left":  "003",
        "right": "001"
      },
      "cards": {
        "left":  {"yellow": 1, "red": 0},
        "right": {"yellow": 0, "red": 0}
      },
      "lamps": {
        "red":         {"on": false, "value": "0"},
        "green":       {"on": true,  "value": "1"},
        "white":       {"on": false, "value": "0"},
        "small_white": {"on": false, "value": "0"}
      },
      "priority": "L",
      "period":   "1",
      "raw_hex":  "01 14 52 31 ..."
    }

    The titling station can poll this endpoint every 100-500 ms
    or subscribe to the SSE stream at /api/stream.
    """
    return jsonify(competition_state.to_dict())


@app.route("/api/stream")
def api_stream():
    """
    Server-Sent Events — live stream of state changes.
    The browser / titling station subscribes once and receives
    updates immediately after each new frame from the FMA21.

    Usage (JS):
        const es = new EventSource('/api/stream');
        es.addEventListener('state', e => {
            const state = JSON.parse(e.data);
            updateUI(state);
        });

    Event types:
        state     — new parsed competition state
        serial    — serial connection status change
        device_error — serial read or parse error
                    (not "error": that name collides with EventSource's
                     own connection-error event and triggers onerror)
        heartbeat — sent every 10 s to keep the connection alive
    """
    q = competition_state.add_listener()

    def generate():
        try:
            # Send current state immediately on connect
            yield _sse("state", competition_state.to_dict())
            yield _sse("serial", reader.status())
            while True:
                try:
                    event, data = q.get(timeout=10)
                    yield _sse(event, data)
                except Exception:
                    yield _sse("heartbeat", {"ts": time.time()})
        except GeneratorExit:
            pass
        finally:
            competition_state.remove_listener(q)

    return Response(
        generate(),
        mimetype="text/event-stream",
        headers={
            "Cache-Control":     "no-cache",
            "X-Accel-Buffering": "no",   # disable nginx response buffering
        },
    )


def _sse(event: str, data: dict) -> str:
    return f"event: {event}\ndata: {json.dumps(data, ensure_ascii=False)}\n\n"



# ════════════════════════════════════════════════════════════════
# In-memory athlete names store
# ════════════════════════════════════════════════════════════════

_athlete_names = {
    "left_name":  "LEFT",
    "left_nat":   "",
    "right_name": "RIGHT",
    "right_nat":  "",
}


@app.route("/api/names", methods=["GET"])
def api_names_get():
    """Return current athlete names."""
    return jsonify(_athlete_names)


@app.route("/api/names", methods=["POST"])
def api_names_set():
    """
    Set athlete names and broadcast to all SSE clients (scoreboard updates live).
    Body (JSON):
        {"left_name": "Joppich", "left_nat": "GER", "right_name": "Ganeev", "right_nat": "RUS"}
    """
    body = request.get_json(force=True) or {}
    if "left_name"  in body: _athlete_names["left_name"]  = body["left_name"]
    if "left_nat"   in body: _athlete_names["left_nat"]   = body["left_nat"]
    if "right_name" in body: _athlete_names["right_name"] = body["right_name"]
    if "right_nat"  in body: _athlete_names["right_nat"]  = body["right_nat"]
    competition_state.broadcast("names", dict(_athlete_names))
    log.info("Names updated: %s", _athlete_names)
    return jsonify({"ok": True, **_athlete_names})

# ════════════════════════════════════════════════════════════════
# API — serial port control
# ════════════════════════════════════════════════════════════════

@app.route("/api/ports")
def api_ports():
    """List available USB/RS485 ports on the Raspberry Pi."""
    return jsonify(reader.list_ports())


@app.route("/api/serial/open", methods=["POST"])
def api_serial_open():
    """
    Open the RS485 port.
    Request body (JSON, all fields optional — defaults from config.py):
    {
        "port":     "/dev/ttyACM0",
        "baudrate": 9600,
        "bytesize": 8,
        "parity":   "N",
        "stopbits": 1,
        "timeout":  1.0
    }
    """
    body = request.get_json(force=True) or {}

    # Use values from request body, fall back to config defaults
    port     = body.get("port",     cfg.SERIAL_PORT)
    baudrate = int(body.get("baudrate", cfg.BAUDRATE))
    bytesize = int(body.get("bytesize", cfg.BYTESIZE))
    parity   = body.get("parity",   cfg.PARITY).upper()
    stopbits = float(body.get("stopbits", cfg.STOPBITS))
    timeout  = float(body.get("timeout",  cfg.TIMEOUT))

    ok, msg = reader.open(port, baudrate, bytesize, parity, stopbits, timeout)
    status = reader.status()
    competition_state.broadcast("serial", status)

    if ok:
        log.info("Serial opened: %s @ %d baud", port, baudrate)
        return jsonify({"ok": True, "message": msg, **status})
    else:
        log.error("Serial open failed: %s", msg)
        return jsonify({"ok": False, "message": msg}), 500


@app.route("/api/serial/close", methods=["POST"])
def api_serial_close():
    """Close the RS485 port."""
    ok, msg = reader.close()
    status = reader.status()
    competition_state.broadcast("serial", status)
    return jsonify({"ok": ok, "message": msg, **status})


@app.route("/api/serial/status")
def api_serial_status():
    """Return connection status and port configuration."""
    return jsonify(reader.status())


# ════════════════════════════════════════════════════════════════
# Entry point
# ════════════════════════════════════════════════════════════════

if __name__ == "__main__":
    log.info("FMA21 Server starting on http://0.0.0.0:%d", cfg.HTTP_PORT)
    log.info("Scoreboard : http://raspberry.local:%d/", cfg.HTTP_PORT)
    log.info("Admin      : http://raspberry.local:%d/admin", cfg.HTTP_PORT)
    log.info("JSON API   : http://raspberry.local:%d/api/state", cfg.HTTP_PORT)

    # Auto-connect to the serial port if configured.
    # retry=True: the adapter may not be enumerated yet when systemd starts us.
    if cfg.SERIAL_PORT and cfg.AUTO_CONNECT:
        ok, msg = reader.open(
            cfg.SERIAL_PORT, cfg.BAUDRATE, cfg.BYTESIZE,
            cfg.PARITY, cfg.STOPBITS, cfg.TIMEOUT, retry=True,
        )
        log.info("Auto-connect %s: %s", cfg.SERIAL_PORT, msg)

    # threaded=True is required for SSE with multiple clients
    app.run(host="0.0.0.0", port=cfg.HTTP_PORT, debug=cfg.DEBUG, threaded=True)