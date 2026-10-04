"""
Run from the repo root:
    python -m unittest discover -s relay/tests -t relay
(needs: pip install -r relay/requirements.txt httpx)
"""

import asyncio
import unittest

from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from tests._load import TOKEN, load_relay

AUTH = {"Authorization": f"Bearer {TOKEN}"}
STATE = {"m3_score_left": "005", "m3_score_right": "012", "connected": True,
         "names": {"left_name": "A", "left_nat": "UKR", "right_name": "B", "right_nat": "FRA"}}


class RelayTest(unittest.TestCase):

    def setUp(self):
        self.relay  = load_relay(max_pistes=4)
        self.client = TestClient(self.relay.app)

    def test_rejects_missing_or_wrong_token(self):
        for headers in ({}, {"Authorization": "Bearer nope"}):
            with self.assertRaises(WebSocketDisconnect):
                with self.client.websocket_connect("/ingest/1", headers=headers) as ws:
                    ws.receive_text()
        self.assertEqual(self.client.get("/api/state").json()["pistes"], {})

    def test_state_flows_and_offline_on_disconnect(self):
        with self.client.websocket_connect("/ingest/1", headers=AUTH) as ws:
            ws.send_json({"type": "state", "data": STATE})
            ws.send_json({"type": "ping"})
            self.assertEqual(ws.receive_json(), {"type": "pong"})

            s = self.client.get("/api/pistes/1/state").json()
            self.assertEqual(s["m3_score_right"], "012")
            self.assertEqual(s["names"]["left_nat"], "UKR")
            self.assertTrue(s["edge_online"])
            self.assertEqual(s["piste_id"], "1")
            self.assertIn("1", self.client.get("/api/state").json()["pistes"])

        s = self.client.get("/api/pistes/1/state").json()
        self.assertFalse(s["edge_online"])
        self.assertEqual(s["m3_score_right"], "012")   # last known score kept

    def test_multiple_pistes_listed_in_natural_order(self):
        for pid in ("10", "2", "A"):
            with self.client.websocket_connect(f"/ingest/{pid}", headers=AUTH) as ws:
                ws.send_json({"type": "state", "data": {"m3_score_left": pid}})
                ws.send_json({"type": "ping"}); ws.receive_json()
        pistes = self.client.get("/api/state").json()["pistes"]
        self.assertEqual(list(pistes), ["2", "10", "A"])
        self.assertEqual(pistes["10"]["m3_score_left"], "10")

    def test_new_uplink_replaces_old(self):
        with self.client.websocket_connect("/ingest/1", headers=AUTH) as old:
            with self.client.websocket_connect("/ingest/1", headers=AUTH) as new:
                with self.assertRaises(WebSocketDisconnect):
                    old.receive_text()
                new.send_json({"type": "ping"}); new.receive_json()
                self.assertTrue(self.client.get("/api/pistes/1/state").json()["edge_online"])

    def test_unknown_and_invalid_pistes(self):
        s = self.client.get("/api/pistes/7/state").json()
        self.assertEqual(s, {"piste_id": "7", "edge_online": False, "last_seen": 0.0})
        self.assertEqual(self.client.get("/api/state").json()["pistes"], {})
        self.assertEqual(self.client.get("/api/pistes/bad..id/state").status_code, 404)
        self.assertEqual(self.client.get("/piste/<x>").status_code, 404)

    def test_pages_and_cors(self):
        r = self.client.get("/piste/3")
        self.assertEqual(r.status_code, 200)
        self.assertIn("API_STREAM", r.text)
        self.assertIn("FMA21 Pistes", self.client.get("/").text)
        r = self.client.get("/api/state", headers={"Origin": "https://example.org"})
        self.assertEqual(r.headers["access-control-allow-origin"], "*")
        self.assertTrue(self.client.get("/healthz").json()["ok"])

    def test_silent_pi_marked_offline_by_watchdog(self):
        """Cable pulled: no disconnect arrives, only silence."""
        with self.client.websocket_connect("/ingest/01", headers=AUTH) as ws:
            ws.send_json({"type": "state", "data": STATE})
            ws.send_json({"type": "ping"}); ws.receive_json()
            p = self.relay.hub.get("01")
            self.assertTrue(p.edge_online)

            timeout = self.relay.EDGE_TIMEOUT
            self.assertEqual(timeout, 3.0)

            # Recent heartbeat: nothing happens
            self.assertEqual(self.relay.sweep_stale(now=p.last_seen + timeout - 0.5), [])

            # Silence longer than EDGE_TIMEOUT
            q = asyncio.Queue(maxsize=16)
            p.subscribers.add(q)
            dropped = self.relay.sweep_stale(now=p.last_seen + timeout + 0.1)
            self.assertEqual(dropped, ["01"])
            self.assertFalse(self.client.get("/api/pistes/01/state").json()["edge_online"])
            self.assertIn('"edge_online": false', q.get_nowait())   # viewers told at once

    def test_slow_subscriber_keeps_latest(self):
        p = self.relay.hub.get("1", create=True)
        q = asyncio.Queue(maxsize=16)
        p.subscribers.add(q)
        for i in range(40):
            p.state = {"m3_score_left": str(i)}
            p.publish()
        self.assertEqual(q.qsize(), 16)
        last = None
        while not q.empty():
            last = q.get_nowait()
        self.assertIn('"m3_score_left": "39"', last)


if __name__ == "__main__":
    unittest.main()
