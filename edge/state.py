"""
state.py — Global competition state
=====================================
Stores the latest parsed state from the FMA21.
Short frames (timer running) only update m1+m2;
full frames update m1+m2+m3.
The to_dict() output follows the titling station JSON schema.
Thread-safe.
"""

import time
import queue
import threading
import logging

log = logging.getLogger("fma21.state")

DEFAULT_NAMES = {
    "left_name":  "LEFT",
    "left_nat":   "",
    "right_name": "RIGHT",
    "right_nat":  "",
}


class CompetitionState:

    def __init__(self):
        self._lock = threading.Lock()
        self._listeners: list[queue.Queue] = []

        self.ts        : float = 0.0
        self.connected : bool  = False
        self.reconnecting : bool = False
        self.port      : str   = ""

        # m1 — lamps
        self.m1_msg_counter        : int = 0
        self.m1_lights_red         : str = "0"
        self.m1_lights_green       : str = "0"
        self.m1_lights_white_right : str = "0"
        self.m1_lights_white_left  : str = "0"

        # m2 — timer
        self.m2_msg_counter           : int = 0
        self.m2_timer_status          : str = "S"
        self.m2_timer_mmssdc_raw_str  : str = "--:--.--"
        self.m2_timer_mm              : str = "--"
        self.m2_timer_ss              : str = "--"
        self.m2_timer_dc              : str = "--"

        # m3 — score / cards
        self.m3_msg_counter       : int = 0
        self.m3_score_right       : str = "0"
        self.m3_score_left        : str = "0"
        self.m3_yellow_card_right : str = " 0"
        self.m3_red_card_right    : str = " 0"
        self.m3_black_card_right  : str = "0"
        self.m3_yellow_card_left  : str = " 0"
        self.m3_red_card_left     : str = " 0"
        self.m3_black_card_left   : str = "0"
        self.m3_priority          : str = "0"
        self.m3_period            : str = "0"
        self.m3_video_requests    : str = "  "

        # Internal convenience (for scoreboard display)
        self._piste         : str  = ""
        self._timer_running : bool = False
        self._timer_mm_int  : int  = 0
        self._timer_ss_int  : int  = 0
        self._timer_dc_str  : str  = ""
        self._timer_display : str  = "--:--"

        self.raw_hex: str = ""

        # Athlete names (set from the admin panel, not by the FMA21)
        self.names: dict = dict(DEFAULT_NAMES)

    def update(self, parsed: dict):
        """
        Merge a parsed frame into state.
        Short frames only update m1 (lamps) and m2 (timer).
        Full frames additionally update m3 (score/cards/period).
        """
        with self._lock:
            self.ts      = time.time()
            self.raw_hex = parsed.get("raw_hex", "")

            # M1: lamps — always update when present
            if parsed.get("m1_lights_red") is not None:
                self.m1_lights_red         = parsed["m1_lights_red"]
                self.m1_lights_green       = parsed["m1_lights_green"]
                self.m1_lights_white_right = parsed["m1_lights_white_right"]
                self.m1_lights_white_left  = parsed["m1_lights_white_left"]
                self.m1_msg_counter       += 1

            # M2: timer — always update when present
            if parsed.get("m2_timer_status") is not None:
                self.m2_timer_status         = parsed["m2_timer_status"]
                self.m2_timer_mmssdc_raw_str = parsed["m2_timer_mmssdc_raw_str"]
                self.m2_timer_mm             = parsed["m2_timer_mm"]
                self.m2_timer_ss             = parsed["m2_timer_ss"]
                self.m2_timer_dc             = parsed["m2_timer_dc"]
                self.m2_msg_counter         += 1
                # Convenience
                self._timer_running = parsed.get("_timer_running", False)
                self._timer_display = parsed.get("_timer_display", "--:--")
                self._timer_mm_int  = parsed.get("_timer_mm_int",  0)
                self._timer_ss_int  = parsed.get("_timer_ss_int",  0)
                self._timer_dc_str  = parsed.get("_timer_dc_str",  "")

            # M3: score/cards — only in full frames
            if parsed.get("m3_score_right") is not None:
                self.m3_score_right       = parsed["m3_score_right"]
                self.m3_score_left        = parsed["m3_score_left"]
                self.m3_yellow_card_right = parsed["m3_yellow_card_right"]
                self.m3_red_card_right    = parsed["m3_red_card_right"]
                self.m3_black_card_right  = parsed["m3_black_card_right"]
                self.m3_yellow_card_left  = parsed["m3_yellow_card_left"]
                self.m3_red_card_left     = parsed["m3_red_card_left"]
                self.m3_black_card_left   = parsed["m3_black_card_left"]
                self.m3_priority          = parsed["m3_priority"]
                self.m3_period            = parsed["m3_period"]
                self.m3_video_requests    = parsed["m3_video_requests"]
                self.m3_msg_counter      += 1
                self._piste              = parsed.get("_piste", self._piste)

        self.broadcast("state", self.to_dict())

    def set_names(self, **names) -> dict:
        """Update athlete names (unknown keys ignored) and broadcast the new state."""
        with self._lock:
            for key in DEFAULT_NAMES:
                if key in names and names[key] is not None:
                    self.names[key] = str(names[key])[:32]
            result = dict(self.names)
        self.broadcast("state", self.to_dict())
        return result

    def get_names(self) -> dict:
        with self._lock:
            return dict(self.names)

    def set_connected(self, connected: bool, port: str = "", reconnecting: bool = False):
        with self._lock:
            self.connected    = connected
            self.reconnecting = reconnecting and not connected
            if port:
                self.port = port
        self.broadcast("serial", {"connected":    connected,
                                  "reconnecting": self.reconnecting,
                                  "port":         self.port})

    def to_dict(self) -> dict:
        """
        Returns the full state as a JSON-serializable dict.
        Titling station fields use the m1/m2/m3 schema.
        Scoreboard fields use _prefixed convenience keys.
        """
        with self._lock:
            return {
                # Connection meta
                "ts":        self.ts,
                "connected": self.connected,
                "reconnecting": self.reconnecting,
                "port":      self.port,
                "raw_hex":   self.raw_hex,

                # ── Titling station schema ──────────────────────
                "m1_msg_counter":          self.m1_msg_counter,
                "m1_lights_red":           self.m1_lights_red,
                "m1_lights_green":         self.m1_lights_green,
                "m1_lights_white_right":   self.m1_lights_white_right,
                "m1_lights_white_left":    self.m1_lights_white_left,

                "m2_msg_counter":          self.m2_msg_counter,
                "m2_timer_status":         self.m2_timer_status,
                "m2_timer_mmssdc_raw_str": self.m2_timer_mmssdc_raw_str,
                "m2_timer_mm":             self.m2_timer_mm,
                "m2_timer_ss":             self.m2_timer_ss,
                "m2_timer_dc":             self.m2_timer_dc,

                "m3_msg_counter":          self.m3_msg_counter,
                "m3_score_right":          self.m3_score_right,
                "m3_score_left":           self.m3_score_left,
                "m3_yellow_card_right":    self.m3_yellow_card_right,
                "m3_red_card_right":       self.m3_red_card_right,
                "m3_black_card_right":     self.m3_black_card_right,
                "m3_yellow_card_left":     self.m3_yellow_card_left,
                "m3_red_card_left":        self.m3_red_card_left,
                "m3_black_card_left":      self.m3_black_card_left,
                "m3_priority":             self.m3_priority,
                "m3_period":               self.m3_period,
                "m3_video_requests":       self.m3_video_requests,

                # ── Scoreboard convenience fields ───────────────
                "piste":          self._piste,
                "timer_running":  self._timer_running,
                "timer_display":  self._timer_display,
                "timer_mm":       self._timer_mm_int,
                "timer_ss":       self._timer_ss_int,
                "timer_dc":       self._timer_dc_str,

                "names":          dict(self.names),
            }

    def add_listener(self) -> queue.Queue:
        q: queue.Queue = queue.Queue(maxsize=128)
        with self._lock:
            self._listeners.append(q)
        log.debug("SSE listener added (total: %d)", len(self._listeners))
        return q

    def remove_listener(self, q: queue.Queue):
        with self._lock:
            if q in self._listeners:
                self._listeners.remove(q)
        log.debug("SSE listener removed (total: %d)", len(self._listeners))

    def broadcast(self, event: str, data: dict):
        """
        Push an event to every listener. A slow listener whose queue is full
        loses its oldest event instead of being dropped: dropping it would
        leave its SSE stream (or the uplink) silently frozen on heartbeats.
        Disconnected clients unregister themselves via remove_listener().
        """
        msg = (event, data)
        with self._lock:
            for q in self._listeners:
                try:
                    q.put_nowait(msg)
                except queue.Full:
                    try:
                        q.get_nowait()
                    except queue.Empty:
                        pass
                    try:
                        q.put_nowait(msg)
                    except queue.Full:
                        pass


competition_state = CompetitionState()
