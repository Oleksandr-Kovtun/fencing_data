"""
uplink.py — Push FMA21 state from the Raspberry Pi to the remote relay
=======================================================================
Keeps one outbound WebSocket to the relay (Render):

    wss://<relay>/ingest/<PISTE_ID>     Authorization: Bearer <RELAY_TOKEN>

The connection is outbound, so it works behind any NAT / venue router
without port forwarding.

Messages (JSON, Pi → relay):
    {"type": "state", "data": {...CompetitionState.to_dict()...}}
    {"type": "ping"}                     every UPLINK_PING_INTERVAL (1 s)

Behaviour:
  - on (re)connect the full current state is sent immediately;
  - afterwards a state is sent only when it actually changed
    (frame counters / timestamps are ignored for that comparison);
  - bursts of frames are coalesced: only the latest state is sent;
  - on any error the socket is dropped and reopened with exponential
    backoff (1 s → UPLINK_MAX_BACKOFF), forever, until stop().
"""

from __future__ import annotations

import json
import queue
import select
import threading
import time
import logging
from typing import Optional

try:
    import websocket          # pip: websocket-client / apt: python3-websocket
    WEBSOCKET_OK = True
except ImportError:
    WEBSOCKET_OK = False

from config import Config
from state import CompetitionState

log = logging.getLogger("fma21.uplink")

# Keys that change on every frame without changing what viewers see
VOLATILE_KEYS = ("ts", "raw_hex", "m1_msg_counter", "m2_msg_counter", "m3_msg_counter")


def _comparable(state: dict) -> dict:
    return {k: v for k, v in state.items() if k not in VOLATILE_KEYS}


class Uplink:

    def __init__(self, cfg: Config, state: CompetitionState):
        self._cfg   = cfg
        self._state = state
        self._stop  = threading.Event()
        self._thread: Optional[threading.Thread] = None

        self.connected      = False
        self.last_error     = ""
        self.messages_sent  = 0
        self.connects       = 0
        self.last_send_ts   = 0.0
        self._last_rx       = 0.0

    @property
    def url(self) -> str:
        base = self._cfg.RELAY_URL.rstrip("/")
        return f"{base}/{self._cfg.PISTE_ID}" if base else ""

    def enabled(self) -> tuple[bool, str]:
        if not self._cfg.UPLINK_ENABLED:
            return False, "disabled by FMA21_UPLINK_ENABLED"
        if not self._cfg.RELAY_URL:
            return False, "FMA21_RELAY_URL is not set (local-only mode)"
        if not self._cfg.RELAY_TOKEN:
            return False, "FMA21_RELAY_TOKEN is not set"
        if not WEBSOCKET_OK:
            return False, "websocket-client is not installed (sudo apt install python3-websocket)"
        return True, ""

    def start(self) -> tuple[bool, str]:
        ok, why = self.enabled()
        if not ok:
            self.last_error = why
            log.warning("Uplink not started: %s", why)
            return False, why
        if self._thread and self._thread.is_alive() and not self._stop.is_set():
            return False, "already running"
        # Fresh stop event + settings snapshot per thread: a previous thread
        # still stuck in a 30 s connect can neither touch the new status
        # nor send anything with the old URL/token after a restart.
        stop = threading.Event()
        self._stop = stop
        self._thread = threading.Thread(
            target=self._run,
            args=(stop, self.url, self._cfg.RELAY_TOKEN),
            name="fma21-uplink",
            daemon=True,
        )
        self._thread.start()
        log.info("Uplink started → %s", self.url)
        return True, self.url

    def stop(self, timeout: float = 5.0):
        self._stop.set()
        if self._thread:
            self._thread.join(timeout)
        self.connected = False

    def restart(self) -> tuple[bool, str]:
        """Apply changed settings (called after saving them in /admin)."""
        self.stop(timeout=2.0)
        self.last_error = ""
        return self.start()

    def status(self) -> dict:
        ok, why = self.enabled()
        return {
            "enabled":       ok,
            "url":           self.url,
            "piste":         self._cfg.PISTE_ID,
            "connected":     self.connected,
            "last_error":    why or self.last_error,
            "messages_sent": self.messages_sent,
            "connects":      self.connects,
            "last_send_ts":  self.last_send_ts,
        }

    # ── Background thread ────────────────────────────────────────

    def _run(self, stop: threading.Event, url: str, token: str):
        events = self._state.add_listener()
        backoff = 1.0
        current = lambda: stop is self._stop      # noqa: E731
        try:
            while not stop.is_set():
                try:
                    ws = websocket.create_connection(
                        url,
                        header=[f"Authorization: Bearer {token}"],
                        timeout=30,     # covers a free Render instance waking up
                    )
                except Exception as e:
                    if current():
                        self._fail(f"connect failed: {e}")
                    stop.wait(backoff)
                    backoff = min(backoff * 2, self._cfg.UPLINK_MAX_BACKOFF)
                    continue

                if stop.is_set():                # restarted while connecting
                    ws.close()
                    break
                self.connected  = True
                self.last_error = ""
                self.connects  += 1
                backoff = 1.0
                log.info("Uplink connected to %s", url)
                try:
                    self._pump(ws, events, stop)
                except Exception as e:
                    if not stop.is_set():
                        self._fail(f"connection lost: {e}")
                finally:
                    if current():
                        self.connected = False
                    try:
                        ws.close()
                    except Exception:
                        pass
                stop.wait(backoff)
        finally:
            self._state.remove_listener(events)
            log.info("Uplink stopped (%s)", url)

    def _pump(self, ws, events: queue.Queue, stop: threading.Event):
        """Send the snapshot, then forward changes until an error or stop."""
        # Anything queued while offline is stale: the snapshot supersedes it
        self._drain(events)
        last_sent = self._send_state(ws, None)
        interval  = self._cfg.UPLINK_PING_INTERVAL
        last_ping = 0.0
        self._last_rx = time.time()

        while not stop.is_set():
            try:
                events.get(timeout=0.2)
                changed = True
            except queue.Empty:
                changed = False

            # The relay answers our pings and uvicorn sends protocol pings;
            # silence means a half-open TCP connection (e.g. venue router
            # dropped it) that send() alone would not notice for minutes.
            self._read_incoming(ws)
            now = time.time()
            if now - self._last_rx > max(self._cfg.UPLINK_DEAD_AFTER, 3 * interval):
                raise ConnectionError(f"no response from relay for {now - self._last_rx:.0f} s")
            if now - last_ping >= interval:
                self._send(ws, {"type": "ping"})
                last_ping = now

            if changed:
                # Coalesce a burst of frames into one message. Any event type
                # may mean a change; the comparison skips ones that don't.
                self._drain(events)
                last_sent = self._send_state(ws, last_sent)

    def _read_incoming(self, ws):
        """
        Consume whatever the relay sent without blocking. Reading is also what
        makes websocket-client answer the server's protocol pings; without it
        uvicorn would drop the connection after its ping timeout.
        """
        sock = ws.sock
        while True:
            # SSL may hold decrypted bytes that select() cannot see
            if not (hasattr(sock, "pending") and sock.pending()):
                readable, _, _ = select.select([sock], [], [], 0)
                if not readable:
                    return
            opcode, _ = ws.recv_data(control_frame=True)
            self._last_rx = time.time()
            if opcode == websocket.ABNF.OPCODE_CLOSE:
                raise ConnectionError("relay closed the connection")

    def _send_state(self, ws, last_sent: Optional[dict]) -> dict:
        state = self._state.to_dict()
        current = _comparable(state)
        if current != last_sent:
            self._send(ws, {"type": "state", "data": state})
        return current

    def _send(self, ws, msg: dict):
        ws.send(json.dumps(msg, ensure_ascii=False, separators=(",", ":")))
        self.messages_sent += 1
        self.last_send_ts = time.time()

    @staticmethod
    def _drain(q: queue.Queue):
        while True:
            try:
                q.get_nowait()
            except queue.Empty:
                return

    def _fail(self, msg: str):
        # Avoid flooding the journal while the relay is down for a long time
        level = logging.WARNING if msg != self.last_error else logging.DEBUG
        log.log(level, "Uplink %s", msg)
        self.last_error = msg
