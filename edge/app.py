"""
app.py — FMA21 edge server (Raspberry Pi)
==========================================
Raspberry Pi + Uhlmann FMA21 via USB-RS485 adapter.

Reads the FMA21, serves the scoreboard on the local network, and pushes
the live state to the remote relay (Render) through uplink.py so it can be
viewed from anywhere.

Layout (repository root):
    edge/                   ← this server, runs on the Pi
    │   ├── app.py
    │   ├── config.py       ← settings; uplink settings via /etc/fma21.env
    │   ├── fma_parser.py   ← MTS600V2 protocol parser
    │   ├── serial_reader.py← background RS485 reader thread
    │   ├── state.py        ← competition state + athlete names
    │   ├── uplink.py       ← WebSocket push to the relay
    │   └── templates/admin.html
    ├── relay/              ← public server on Render
    └── web/scoreboard.html ← scoreboard page shared by edge and relay

Endpoints (local network only):
    GET  /                  → scoreboard (hall display / OBS)
    GET  /admin             → admin panel (port config, names, raw log)
    GET  /api/state         → current state as JSON
    GET  /api/stream        → SSE stream of state updates (EventSource)
    GET  /api/names         → athlete names
    POST /api/names         → set athlete names (also pushed to the relay)
    GET  /api/ports         → list of available RS485/USB ports
    POST /api/serial/open   → open serial port
    POST /api/serial/close  → close serial port
    GET  /api/serial/status → connection status
    GET  /api/uplink/status → relay connection status
    GET  /api/settings      → piste id, relay URL, serial port (token masked)
    POST /api/settings      → save them to fma21.env and apply immediately

Running on Raspberry Pi (Debian):
    sudo apt install python3-flask python3-serial python3-websocket
    python3 app.py

    Or via systemd (recommended):
    sudo systemctl start fma21
"""

from flask import Flask, render_template, request, jsonify, Response, send_file
import os
import json
import time
import logging

import settings
from config import Config
from state import competition_state
from serial_reader import SerialReader
from uplink import Uplink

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

# ── Uplink to the relay (singleton) ──────────────────────────────
uplink = Uplink(cfg, competition_state)

SCOREBOARD_HTML = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                               os.pardir, "web", "scoreboard.html")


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
    return send_file(SCOREBOARD_HTML, max_age=0)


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

    Example response (abridged; flat titling-station schema):
    {
      "ts": 1716550000.123, "connected": true, "port": "/dev/ttyACM0",
      "m1_lights_red": "0", "m1_lights_green": "1",
      "m1_lights_white_right": "0", "m1_lights_white_left": "0",
      "m2_timer_status": "R", "m2_timer_mm": " 2", "m2_timer_ss": "45",
      "m3_score_right": "001", "m3_score_left": "003",
      "m3_yellow_card_left": " 1", "m3_red_card_left": " 0", ...
      "m3_period": "1",
      "piste": "3", "timer_running": true, "timer_display": "2:45",
      "names": {"left_name": "LEFT", "left_nat": "", "right_name": "RIGHT", "right_nat": ""}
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
# Athlete names (kept in competition_state, so they reach the relay too)
# ════════════════════════════════════════════════════════════════

@app.route("/api/names", methods=["GET"])
def api_names_get():
    """Return current athlete names."""
    return jsonify(competition_state.get_names())


@app.route("/api/names", methods=["POST"])
def api_names_set():
    """
    Set athlete names; scoreboards (local and remote) update live.
    Body (JSON):
        {"left_name": "Joppich", "left_nat": "GER", "right_name": "Ganeev", "right_nat": "RUS"}
    """
    body = request.get_json(force=True) or {}
    names = competition_state.set_names(**body)
    log.info("Names updated: %s", names)
    return jsonify({"ok": True, **names})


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


@app.route("/api/uplink/status")
def api_uplink_status():
    """Return the relay (Render) connection status."""
    return jsonify(uplink.status())


# ════════════════════════════════════════════════════════════════
# API — settings (fma21.env)
# ════════════════════════════════════════════════════════════════

def _effective_settings() -> dict:
    return {
        "FMA21_PISTE_ID":       cfg.PISTE_ID,
        "FMA21_RELAY_URL":      cfg.RELAY_URL,
        "FMA21_RELAY_TOKEN":    cfg.RELAY_TOKEN,
        "FMA21_SERIAL_PORT":    cfg.SERIAL_PORT,
        "FMA21_UPLINK_ENABLED": "1" if cfg.UPLINK_ENABLED else "0",
    }


def _settings_view() -> dict:
    """Settings for the admin page. The token itself never leaves the Pi."""
    token = cfg.RELAY_TOKEN
    return {
        "piste_id":       cfg.PISTE_ID,
        "relay_url":      cfg.RELAY_URL,
        "token_set":      bool(token),
        "token_hint":     token[-4:] if len(token) >= 12 else "",
        "serial_port":    cfg.SERIAL_PORT,
        "uplink_enabled": cfg.UPLINK_ENABLED,
        "file":           settings.settings_path(),
        "writable":       settings.writable(),
    }


@app.route("/api/settings", methods=["GET"])
def api_settings_get():
    return jsonify(_settings_view())


@app.route("/api/settings", methods=["POST"])
def api_settings_set():
    """
    Save settings to fma21.env and apply them without a service restart.
    Body (JSON):
        {"piste_id": "2", "relay_url": "https://fma21-relay.onrender.com",
         "relay_token": "...",            # empty/missing = keep current
         "serial_port": "/dev/ttyACM0", "uplink_enabled": true}
    The serial port is used for auto-connect at the next start; switch the
    running port with /api/serial/open.
    """
    body = request.get_json(force=True, silent=True) or {}
    before = _effective_settings()
    values, errors = settings.validate(body, before)
    if errors:
        return jsonify({"ok": False, "errors": errors}), 400

    try:
        path = settings.save(values)
    except OSError as e:
        log.error("Cannot save settings: %s", e)
        return jsonify({"ok": False, "errors": {
            "_": f"Cannot write {settings.settings_path()}: {e.strerror or e}"}}), 500

    cfg.PISTE_ID       = values["FMA21_PISTE_ID"]
    cfg.RELAY_URL      = values["FMA21_RELAY_URL"]
    cfg.RELAY_TOKEN    = values["FMA21_RELAY_TOKEN"]
    cfg.SERIAL_PORT    = values["FMA21_SERIAL_PORT"]
    cfg.UPLINK_ENABLED = values["FMA21_UPLINK_ENABLED"] == "1"
    log.info("Settings saved to %s (piste=%s, relay=%s)", path, cfg.PISTE_ID, cfg.RELAY_URL or "-")

    uplink_keys = ("FMA21_PISTE_ID", "FMA21_RELAY_URL", "FMA21_RELAY_TOKEN", "FMA21_UPLINK_ENABLED")
    if any(before[k] != values[k] for k in uplink_keys):
        uplink.restart()

    return jsonify({"ok": True, "settings": _settings_view(), "uplink": uplink.status()})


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

    # Push live state to the remote relay (no-op if not configured)
    uplink.start()

    # threaded=True is required for SSE with multiple clients
    app.run(host="0.0.0.0", port=cfg.HTTP_PORT, debug=cfg.DEBUG, threaded=True)