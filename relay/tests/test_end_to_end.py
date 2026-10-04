"""
Real uvicorn relay + real edge Uplink (websocket-client) over localhost.
Run from the repo root:
    python -m unittest discover -s relay/tests -t relay
"""

import json
import socket
import threading
import time
import unittest

import httpx
import uvicorn

from tests._load import TOKEN, edge_path, load_relay

edge_path()
from config import Config                    # noqa: E402  (edge)
from fma_parser import parse_raw_frame           # noqa: E402
from state import CompetitionState           # noqa: E402
from uplink import Uplink                    # noqa: E402

FRAME = b"\x01R0G1W0w0\x0203:00.00\x02ST.012:005.0100.0102.3.02\x04"


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def wait_for(cond, timeout=5.0):
    end = time.time() + timeout
    while time.time() < end:
        try:
            if cond():
                return True
        except Exception:
            pass
        time.sleep(0.05)
    return False


class EndToEndTest(unittest.TestCase):

    @classmethod
    def setUpClass(cls):
        cls.relay = load_relay()
        cls.port = free_port()
        # Aggressive protocol pings: the uplink must answer them
        config = uvicorn.Config(cls.relay.app, host="127.0.0.1", port=cls.port,
                                log_level="warning", ws_ping_interval=0.3, ws_ping_timeout=0.3)
        cls.server = uvicorn.Server(config)
        cls.thread = threading.Thread(target=cls.server.run, daemon=True)
        cls.thread.start()
        assert wait_for(lambda: cls.server.started)
        cls.base = f"http://127.0.0.1:{cls.port}"

    @classmethod
    def tearDownClass(cls):
        cls.server.should_exit = True
        cls.thread.join(5)

    def make_uplink(self, piste="3", token=TOKEN):
        class Cfg(Config):
            PISTE_ID = piste
            RELAY_URL = f"ws://127.0.0.1:{self.port}/ingest"
            RELAY_TOKEN = token
            UPLINK_ENABLED = True
            UPLINK_PING_INTERVAL = 0.3
        state = CompetitionState()
        up = Uplink(Cfg(), state)
        self.addCleanup(up.stop)
        return state, up

    def piste(self, pid="3"):
        return httpx.get(f"{self.base}/api/pistes/{pid}/state").json()

    def test_frames_and_names_reach_viewers(self):
        state, up = self.make_uplink()
        ok, _ = up.start()
        self.assertTrue(ok)
        self.assertTrue(wait_for(lambda: self.piste()["edge_online"]))

        with httpx.stream("GET", f"{self.base}/api/pistes/3/stream", timeout=5) as r:
            lines = r.iter_lines()

            def next_state():
                for line in lines:
                    if line.startswith("data: "):
                        data = json.loads(line[6:])
                        if "piste_id" in data:
                            return data

            next_state()                                 # snapshot on connect
            state.update(parse_raw_frame(FRAME))
            s = next_state()
            self.assertEqual(s["m3_score_right"], "012")
            self.assertEqual(s["m3_red_card_left"], " 2")

            state.set_names(left_name="Kovtun", left_nat="UKR")
            self.assertEqual(next_state()["names"]["left_name"], "Kovtun")

        up.stop()
        self.assertTrue(wait_for(lambda: not self.piste()["edge_online"]))

    def test_survives_uvicorn_keepalive(self):
        """
        uvicorn pings every 0.3 s here and fails the connection when no pong
        arrives; it then waits ~10 s (close timeout) before dropping it.
        websocket-client only answers pings while reading, so this guards
        Uplink._read_incoming(). Takes ~12 s.
        """
        _, up = self.make_uplink(piste="keepalive")
        up.start()
        self.assertTrue(wait_for(lambda: self.piste("keepalive")["edge_online"]))
        time.sleep(12)
        self.assertTrue(self.piste("keepalive")["edge_online"])
        self.assertEqual(up.connects, 1)

    def test_restart_applies_new_piste_id_live(self):
        """What /admin "Save & apply" does: change settings, uplink.restart()."""
        state, up = self.make_uplink(piste="r1")
        up.start()
        self.assertTrue(wait_for(lambda: self.piste("r1")["edge_online"]))
        state.update(parse_raw_frame(FRAME))

        up._cfg.PISTE_ID = "r2"
        ok, url = up.restart()
        self.assertTrue(ok)
        self.assertTrue(url.endswith("/ingest/r2"))
        self.assertTrue(wait_for(lambda: self.piste("r2")["edge_online"]))
        self.assertTrue(wait_for(lambda: not self.piste("r1")["edge_online"]))
        self.assertEqual(self.piste("r2")["m3_score_right"], "012")   # snapshot resent

    def test_identical_frames_are_not_resent(self):
        state, up = self.make_uplink(piste="dedupe")
        up.start()
        self.assertTrue(wait_for(lambda: up.connected))
        state.update(parse_raw_frame(FRAME))
        self.assertTrue(wait_for(lambda: self.piste("dedupe").get("m3_score_right") == "012"))
        time.sleep(0.3)
        before = up.messages_sent
        for _ in range(50):
            state.update(parse_raw_frame(FRAME))
            time.sleep(0.005)
        time.sleep(0.3)
        # only pings (≈1 per 0.3 s), no state resends
        self.assertLessEqual(up.messages_sent - before, 3)

    def test_wrong_token_never_connects(self):
        _, up = self.make_uplink(piste="9", token="wrong")
        up.start()
        self.assertTrue(wait_for(lambda: "connect failed" in up.status()["last_error"]))
        self.assertFalse(up.connected)
        self.assertNotIn("9", httpx.get(f"{self.base}/api/state").json()["pistes"])


if __name__ == "__main__":
    unittest.main()
