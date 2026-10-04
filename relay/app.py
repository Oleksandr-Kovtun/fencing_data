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
PISTE_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,32}$")

if not RELAY_TOKEN:
    log.warning("RELAY_TOKEN is not set: every Pi uplink will be rejected")


def _sse(event: str, data: dict) -> str:
    return f"event: {event}\ndata: {json.dumps(data, ensure_ascii=False)}\n\n"


class Piste:
    """Latest state of one piste plus its SSE subscribers."""

    def __init__(self, piste_id: str):
        self.id          = piste_id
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
        msg = _sse("state", self.view())
        for q in self.subscribers:
            if q.full():                 # slow viewer: drop its oldest update
                q.get_nowait()
            q.put_nowait(msg)

    def set_online(self, online: bool):
        self.edge_online = online
        if online:
            self.ever_online = True
        self.publish()


class Hub:
    def __init__(self, max_pistes: int):
        self.max_pistes = max_pistes
        self.pistes: dict[str, Piste] = {}

    def get(self, piste_id: str, create: bool = False) -> Optional[Piste]:
        if not PISTE_ID_RE.match(piste_id):
            return None
        p = self.pistes.get(piste_id)
        if p is None and create and len(self.pistes) < self.max_pistes:
            p = self.pistes[piste_id] = Piste(piste_id)
        return p


hub = Hub(MAX_PISTES)

app = FastAPI(title="FMA21 relay", docs_url=None, redoc_url=None)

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

def _natural(item) -> tuple:
    """Sort piste ids 1, 2, 10, A, B (not 1, 10, 2)."""
    pid = item[0]
    return (0, int(pid), "") if pid.isdigit() else (1, 0, pid)


@app.get("/api/state")
def api_state_all():
    """All pistes that have ever connected since the relay started."""
    return {
        "ts": time.time(),
        "pistes": {pid: p.view() for pid, p in sorted(hub.pistes.items(), key=_natural)
                   if p.ever_online},
    }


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
