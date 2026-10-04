"""
fma_parser.py — FMA21 / ST MTS600V2 protocol parser
=====================================================

The device sends three message types over RS485, each as a continuous
byte stream. Non-printable bytes act as field separators.

MESSAGE 1 — Lamps (m1):
  ...R0G0W0w0...
  R=red lamp, G=green lamp, W=white-right, w=white-left
  Values: "0"=off, "1"=on

MESSAGE 2 — Timer (m2):
  Running:  " 2:29.8 "  (spaces around, single tenths digit)
  Stopped:  "03:00.00"  (two tenths digits)
  Status:   R=running, S=stopped (derived from tenths field)

MESSAGE 3 — Score/Cards (m3):
  ...ST. RRR:LLL .YYrr.YYrr.P.NN...
  RRR=score right, LLL=score left
  YY=yellow cards (2 digits), rr=red cards (2 digits)
  P=piste, NN=period/round

Output JSON follows the titling station schema:
  m1_lights_red, m1_lights_green, m1_lights_white_right, m1_lights_white_left
  m2_timer_status (R/S), m2_timer_mmssdc_raw_str, m2_timer_mm, m2_timer_ss, m2_timer_dc
  m3_score_right, m3_score_left
  m3_yellow_card_right, m3_red_card_right, m3_black_card_right
  m3_yellow_card_left,  m3_red_card_left,  m3_black_card_left
  m3_priority, m3_period, m3_video_requests
"""

from __future__ import annotations

import re
import logging

log = logging.getLogger("fma21.parser")


def parse_raw_frame(data: bytes | bytearray | list[int]) -> dict:
    """
    Parse one raw RS485 frame from FMA21.
    Returns a dict with titling-station-compatible field names.
    Fields absent in a short (running) frame are returned as None
    so CompetitionState can preserve them from the previous full frame.
    """
    raw_bytes = list(data) if not isinstance(data, list) else data
    raw_str   = "".join(chr(b) if 0x20 <= b <= 0x7E else " " for b in raw_bytes)
    raw_hex   = " ".join(f"{b:02x}" for b in raw_bytes)

    log.debug("Raw: %r", raw_str)

    result = {
        "raw_hex":    raw_hex,
        "frame_type": "unknown",

        # m1 — lamps
        "m1_msg_counter":        None,
        "m1_lights_red":         None,
        "m1_lights_green":       None,
        "m1_lights_white_right": None,
        "m1_lights_white_left":  None,

        # m2 — timer
        "m2_msg_counter":        None,
        "m2_timer_status":       None,
        "m2_timer_mmssdc_raw_str": None,
        "m2_timer_mm":           None,
        "m2_timer_ss":           None,
        "m2_timer_dc":           None,

        # m3 — score / cards
        "m3_msg_counter":        None,
        "m3_score_right":        None,
        "m3_score_left":         None,
        "m3_yellow_card_right":  None,
        "m3_red_card_right":     None,
        "m3_black_card_right":   None,
        "m3_yellow_card_left":   None,
        "m3_red_card_left":      None,
        "m3_black_card_left":    None,
        "m3_priority":           None,
        "m3_period":             None,
        "m3_video_requests":     None,
    }

    # ── M1: Lamps ────────────────────────────────────────────────
    # Pattern: R(0|1)G(0|1)W(0|1)w(0|1)
    lm = re.search(r"R([01])G([01])W([01])w([01])", raw_str)
    if lm:
        result["m1_lights_red"]         = lm.group(1)   # "0" or "1"
        result["m1_lights_green"]       = lm.group(2)
        result["m1_lights_white_right"] = lm.group(3)   # W = white right
        result["m1_lights_white_left"]  = lm.group(4)   # w = white left

    # ── M2: Timer ────────────────────────────────────────────────
    # Full frame (stopped):  "03:00.00"  — two tenths digits
    # Short frame (running): " 2:29.8 "  — one tenths digit, spaces around
    # Capture everything between the digits groups
    tm = re.search(
        r"(\s*\d{1,2}):(\d{2})\.([\d ]{1,3})",
        raw_str,
    )
    if tm:
        mm_raw = tm.group(1)    # e.g. " 2" or "03"
        ss_raw = tm.group(2)    # e.g. "29" or "00"
        dc_raw = tm.group(3)    # e.g. "8 " or "00"

        # Timer is running when tenths field has fewer than 2 digits
        # (FMA21 sends spaces instead of tenths when running)
        tenths_stripped = dc_raw.strip()
        is_running = len(tenths_stripped) < 2

        raw_timer_str = f"{mm_raw}:{ss_raw}.{dc_raw}"

        result["m2_timer_status"]          = "R" if is_running else "S"
        result["m2_timer_mmssdc_raw_str"]  = raw_timer_str
        result["m2_timer_mm"]              = mm_raw
        result["m2_timer_ss"]              = ss_raw
        result["m2_timer_dc"]              = dc_raw

        # Convenience fields for scoreboard display
        result["_timer_running"]  = is_running
        result["_timer_display"]  = f"{mm_raw.strip()}:{ss_raw}"
        result["_timer_mm_int"]   = int(mm_raw.strip() or "0")
        result["_timer_ss_int"]   = int(ss_raw.strip() or "0")
        result["_timer_dc_str"]   = tenths_stripped

    # ── M3: Score / Cards / Priority / Period ────────────────────
    # Pattern after ST marker:
    #   .RRR:LLL.YYrr.YYrr.P.NN
    st = re.search(
        r"ST\s*[.\s]"
        r"(\s*\d+)\s*:\s*(\d+)"   # score right : score left
        r"\s*[.\s]\s*(\d{4})"     # right cards YYrr
        r"\s*[.\s]\s*(\d{4})"     # left  cards YYrr
        r"\s*[.\s]\s*(\d+)"       # piste
        r"\s*[.\s]\s*(\d+)",      # period/round
        raw_str,
    )
    if st:
        result["frame_type"] = "full"

        sr_raw = st.group(1).strip()   # score right  e.g. "001" or "12"
        sl_raw = st.group(2).strip()   # score left   e.g. "002" or "21"
        cr_raw = st.group(3)           # cards right  e.g. "0103"
        cl_raw = st.group(4)           # cards left   e.g. "0102"
        piste  = st.group(5).strip()
        period = st.group(6).strip()

        # Cards: first 2 digits = yellow, last 2 = red
        y_right = int(cr_raw[0:2])
        r_right = int(cr_raw[2:4])
        y_left  = int(cl_raw[0:2])
        r_left  = int(cl_raw[2:4])

        # Format with leading space like titling station expects: " 2", " 5"
        def fmt(n: int) -> str:
            return f"{n:2d}"

        result["m3_score_right"]       = sr_raw
        result["m3_score_left"]        = sl_raw
        result["m3_yellow_card_right"] = fmt(y_right)
        result["m3_red_card_right"]    = fmt(r_right)
        result["m3_black_card_right"]  = "0"
        result["m3_yellow_card_left"]  = fmt(y_left)
        result["m3_red_card_left"]     = fmt(r_left)
        result["m3_black_card_left"]   = "0"
        result["m3_priority"]          = "0"
        result["m3_period"]            = period
        result["m3_video_requests"]    = "  "

        # Convenience fields for scoreboard
        result["_piste"]   = piste
        result["_period"]  = period
        result["_y_right"] = y_right
        result["_r_right"] = r_right
        result["_y_left"]  = y_left
        result["_r_left"]  = r_left
    else:
        result["frame_type"] = "short"

    log.debug(
        "[%s] timer=%s(%s) score=%s:%s lamps=R%s G%s WR%s WL%s",
        result["frame_type"],
        result.get("_timer_display"), result.get("m2_timer_status"),
        result.get("m3_score_right"), result.get("m3_score_left"),
        result.get("m1_lights_red"),  result.get("m1_lights_green"),
        result.get("m1_lights_white_right"), result.get("m1_lights_white_left"),
    )

    return result
