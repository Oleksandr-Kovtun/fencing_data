"""
relay/app.py — Public FMA21 relay (Render.com)
===============================================
Raspberry Pis (one per piste) push their live state here over an outbound
WebSocket; anyone on the internet reads it as JSON / SSE or watches the
scoreboard page.

    Pi (edge/uplink.py) ──WS /ingest/<piste>──▶ relay ──SSE / JSON──▶ viewers

Endpoints:
    GET  /                          → list of pistes (links to scoreboards)
    GET  /piste/<id>                → scoreboard for one piste
    GET  /api/state                 → all pistes: {"pistes": {"<id>": {...}}}
    GET  /api/pistes/<id>/state     → one piste, same flat schema as the Pi's /api/state
    GET  /api/pistes/<id>/stream    → SSE "state" events for one piste
    GET  /api/stream                → SSE for all pistes ("pistes" snapshot, then "piste")
    GET  /healthz                   → health check for Render
    WS   /ingest/<id>               → Pi uplink (Authorization: Bearer <RELAY_TOKEN>)

Each piste view = the Pi's state plus:
    piste_id     — the id from the URL
    edge_online  — false when that Pi is not connected right now
    last_seen    — unix time of the last message from the Pi

State lives in memory: run exactly ONE process (uvicorn, no --workers).
After a relay restart the Pis reconnect and resend their state.

Environment:
    RELAY_TOKEN  — shared secret the Pis must send (required)
    MAX_PISTES   — upper bound on piste ids kept in memory (default 32)
    EDGE_TIMEOUT — seconds without any message before a piste is shown
                   offline (default 3; the Pi pings every second)

Run locally:
    pip install -r relay/requirements.txt
    RELAY_TOKEN=dev uvicorn app:app --app-dir relay --port 8000
"""

from __future__ import annotations

import asyncio
import hmac
import json
import logging
import os
import re
import time
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Optional

from fastapi import FastAPI, HTTPException, WebSocket, WebSocketDisconnect
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, StreamingResponse

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
log = logging.getLogger("fma21.relay")

HERE            = Path(__file__).resolve().parent
SCOREBOARD_HTML = HERE.parent / "web" / "scoreboard.html"
HOME_HTML       = HERE / "home.html"

RELAY_TOKEN = os.environ.get("RELAY_TOKEN", "")
MAX_PISTES  = int(os.environ.get("MAX_PISTES", "32"))
HEARTBEAT   = 15.0                       # SSE keepalive, seconds
# A Pi pings every second. If nothing arrives for this long, the piste is
# shown offline even though TCP has not noticed (cable pulled, power cut).
# A clean disconnect is reported immediately, without waiting for this.
EDGE_TIMEOUT   = float(os.environ.get("EDGE_TIMEOUT", "3"))
SWEEP_INTERVAL = 0.5
PISTE_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,32}$")

if not RELAY_TOKEN:
    log.warning("RELAY_TOKEN is not set: every Pi uplink will be rejected")


def _sse(event: str, data: dict) -> str:
    return f"event: {event}\ndata: {json.dumps(data, ensure_ascii=False)}\n\n"


def _fanout(queues, msg: str):
    for q in queues:
        if q.full():                     # slow viewer: drop its oldest update
            q.get_nowait()
        q.put_nowait(msg)


class Piste:
    """Latest state of one piste plus its SSE subscribers."""

    def __init__(self, piste_id: str, on_publish=None):
        self.id          = piste_id
        self._on_publish = on_publish
        self.state: dict = {}
        self.edge: Optional[WebSocket] = None
        self.edge_online = False
        self.ever_online = False
        self.last_seen   = 0.0
        self.subscribers: set[asyncio.Queue] = set()

    def view(self) -> dict:
        return {
            **self.state,
            "piste_id":    self.id,
            "edge_online": self.edge_online,
            "last_seen":   self.last_seen,
        }

    def publish(self):
        """Fan the current view out to every SSE subscriber (encoded once)."""
        view = self.view()
        _fanout(self.subscribers, _sse("state", view))
        if self._on_publish is not None:
            self._on_publish(view)

    def set_online(self, online: bool):
        self.edge_online = online
        if online:
            self.ever_online = True
        self.publish()


def _natural(item) -> tuple:
    """Sort piste ids 1, 2, 10, A, B (not 1, 10, 2)."""
    pid = item[0]
    return (0, int(pid), "") if pid.isdigit() else (1, 0, pid)


class Hub:
    def __init__(self, max_pistes: int):
        self.max_pistes = max_pistes
        self.pistes: dict[str, Piste] = {}
        self.subscribers: set[asyncio.Queue] = set()   # /api/stream (all pistes)

    def _piste_changed(self, view: dict):
        if self.subscribers:
            _fanout(self.subscribers, _sse("piste", view))

    def snapshot(self) -> dict:
        """All pistes that have ever connected since the relay started."""
        return {pid: p.view() for pid, p in sorted(self.pistes.items(), key=_natural)
                if p.ever_online}

    def get(self, piste_id: str, create: bool = False) -> Optional[Piste]:
        if not PISTE_ID_RE.match(piste_id):
            return None
        p = self.pistes.get(piste_id)
        if p is None and create and len(self.pistes) < self.max_pistes:
            p = self.pistes[piste_id] = Piste(piste_id, self._piste_changed)
        return p


hub = Hub(MAX_PISTES)


async def _close_quietly(ws: WebSocket):
    try:
        await asyncio.wait_for(ws.close(code=1001), 2.0)
    except Exception:
        pass


def sweep_stale(now: Optional[float] = None) -> list:
    """
    Mark pistes whose Pi went silent as offline and drop their socket.
    A pulled cable or power cut sends no TCP FIN, so without this the relay
    would keep showing the last score as live until the WebSocket ping
    timeout (~1 min) fires. With 1 s heartbeats from the Pi and the default
    EDGE_TIMEOUT of 3 s, viewers see "offline" 3–3.5 s after the last
    message. Returns the ids marked offline.
    """
    now = time.time() if now is None else now
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:            # called outside the event loop (tests)
        loop = None
    dropped = []
    for p in hub.pistes.values():
        if p.edge is not None and now - p.last_seen > EDGE_TIMEOUT:
            log.warning("Piste %s: no data for %.0f s, marking offline", p.id, now - p.last_seen)
            ws, p.edge = p.edge, None
            p.set_online(False)
            if loop is not None:
                loop.create_task(_close_quietly(ws))
            dropped.append(p.id)
    return dropped


async def _watchdog():
    while True:
        await asyncio.sleep(SWEEP_INTERVAL)
        try:
            sweep_stale()
        except Exception:
            log.exception("Watchdog sweep failed")


@asynccontextmanager
async def lifespan(_app: FastAPI):
    task = asyncio.create_task(_watchdog())
    try:
        yield
    finally:
        task.cancel()


app = FastAPI(title="FMA21 relay", docs_url=None, redoc_url=None, lifespan=lifespan)

# Public read-only API: allow any site (e.g. a titling station page) to fetch it
app.add_middleware(CORSMiddleware, allow_origins=["*"], allow_methods=["GET"])


# ════════════════════════════════════════════════════════════════
# Pages
# ════════════════════════════════════════════════════════════════

@app.get("/", include_in_schema=False)
def home():
    return FileResponse(HOME_HTML, headers={"Cache-Control": "no-cache"})


@app.get("/piste/{piste_id}", include_in_schema=False)
def scoreboard(piste_id: str):
    if not PISTE_ID_RE.match(piste_id):
        raise HTTPException(404, "Unknown piste")
    return FileResponse(SCOREBOARD_HTML, headers={"Cache-Control": "no-cache"})


@app.get("/healthz", include_in_schema=False)
def healthz():
    return {"ok": True, "pistes_online": sum(p.edge_online for p in hub.pistes.values())}


# ════════════════════════════════════════════════════════════════
# Public API
# ════════════════════════════════════════════════════════════════

@app.get("/api/state")
def api_state_all():
    """All pistes that have ever connected since the relay started."""
    return {"ts": time.time(), "pistes": hub.snapshot()}


@app.get("/api/pistes/{piste_id}/state")
def api_piste_state(piste_id: str):
    if not PISTE_ID_RE.match(piste_id):
        raise HTTPException(404, "Unknown piste")
    p = hub.get(piste_id)
    if p is None:
        # Valid id, Pi not connected yet: answer without allocating anything
        return {"piste_id": piste_id, "edge_online": False, "last_seen": 0.0}
    return p.view()


@app.get("/api/pistes/{piste_id}/stream")
async def api_piste_stream(piste_id: str):
    """
    SSE stream for one piste. Events:
        state     — full piste view (sent on connect and on every change)
        heartbeat — every 15 s
    The scoreboard may be opened before its Pi connects; it then shows
    "Piste offline" until the Pi comes online.
    """
    p = hub.get(piste_id, create=True)
    if p is None:
        raise HTTPException(404, "Unknown piste")

    q: asyncio.Queue = asyncio.Queue(maxsize=16)
    p.subscribers.add(q)

    async def gen():
        try:
            yield _sse("state", p.view())
            while True:
                try:
                    yield await asyncio.wait_for(q.get(), HEARTBEAT)
                except asyncio.TimeoutError:
                    yield _sse("heartbeat", {"ts": time.time()})
        finally:
            p.subscribers.discard(q)

    return StreamingResponse(
        gen(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


@app.get("/api/stream")
async def api_stream_all():
    """
    SSE stream for all pistes (used by the "/" overview page). Events:
        pistes    — {"<id>": view, ...} snapshot on connect
        piste     — one piste view whenever it changes (incl. online/offline)
        heartbeat — every 15 s
    """
    q: asyncio.Queue = asyncio.Queue(maxsize=64)
    hub.subscribers.add(q)

    async def gen():
        try:
            yield _sse("pistes", hub.snapshot())
            while True:
                try:
                    yield await asyncio.wait_for(q.get(), HEARTBEAT)
                except asyncio.TimeoutError:
                    yield _sse("heartbeat", {"ts": time.time()})
        finally:
            hub.subscribers.discard(q)

    return StreamingResponse(
        gen(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


# ════════════════════════════════════════════════════════════════
# Pi uplink
# ════════════════════════════════════════════════════════════════

def _authorized(header: Optional[str]) -> bool:
    if not RELAY_TOKEN or not header or not header.startswith("Bearer "):
        return False
    return hmac.compare_digest(header[7:].encode(), RELAY_TOKEN.encode())


@app.websocket("/ingest/{piste_id}")
async def ingest(ws: WebSocket, piste_id: str):
    if not _authorized(ws.headers.get("authorization")):
        log.warning("Rejected uplink for piste %r: bad token", piste_id)
        await ws.close(code=1008)
        return
    p = hub.get(piste_id, create=True)
    if p is None:
        log.warning("Rejected uplink: invalid piste id %r or MAX_PISTES reached", piste_id)
        await ws.close(code=1008)
        return

    await ws.accept()

    # One Pi per piste: a new connection replaces a stale one
    old, p.edge = p.edge, ws
    if old is not None:
        log.warning("Piste %s: new uplink replaces the previous one", piste_id)
        try:
            await old.close(code=4000)
        except Exception:
            pass

    p.last_seen = time.time()
    p.set_online(True)
    log.info("Piste %s online", piste_id)

    try:
        while True:
            msg = json.loads(await ws.receive_text())
            p.last_seen = time.time()
            kind = msg.get("type")
            if kind == "state" and isinstance(msg.get("data"), dict):
                p.state = msg["data"]
                p.publish()
            elif kind == "ping":
                await ws.send_text('{"type":"pong"}')
    except WebSocketDisconnect:
        pass
    except (ValueError, AttributeError) as e:
        log.warning("Piste %s: bad message (%s), dropping uplink", piste_id, e)
        await ws.close(code=1003)
    finally:
        if p.edge is ws:
            p.edge = None
            p.set_online(False)
            log.info("Piste %s offline", piste_id)
