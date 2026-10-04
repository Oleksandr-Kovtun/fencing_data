"""Run with: python3 -m unittest discover -s tests -t ."""

import unittest

from fma_parser import parse_raw_frame

STX, SEP, ETX = b"\x01", b"\x02", b"\x04"


def frame(*fields: bytes) -> bytes:
    return STX + SEP.join(fields) + ETX


class ParserTest(unittest.TestCase):

    def test_lamps(self):
        p = parse_raw_frame(frame(b"R1G0W0w1"))
        self.assertEqual(p["m1_lights_red"], "1")
        self.assertEqual(p["m1_lights_green"], "0")
        self.assertEqual(p["m1_lights_white_right"], "0")
        self.assertEqual(p["m1_lights_white_left"], "1")

    def test_short_frame_timer_running(self):
        p = parse_raw_frame(frame(b"R0G0W0w0", b" 2:29.8 "))
        self.assertEqual(p["frame_type"], "short")
        self.assertEqual(p["m2_timer_status"], "R")
        self.assertEqual(p["_timer_display"], "2:29")
        self.assertEqual(p["_timer_mm_int"], 2)
        self.assertEqual(p["_timer_ss_int"], 29)
        self.assertEqual(p["_timer_dc_str"], "8")
        self.assertIsNone(p["m3_score_left"])   # preserved from last full frame

    def test_full_frame_timer_stopped_score_cards(self):
        p = parse_raw_frame(frame(b"R0G1W0w0", b"03:00.00",
                                  b"ST.012:005.0100.0102.3.02"))
        self.assertEqual(p["frame_type"], "full")
        self.assertEqual(p["m2_timer_status"], "S")
        self.assertEqual(p["m3_score_right"], "012")
        self.assertEqual(p["m3_score_left"], "005")
        self.assertEqual(p["_y_right"], 1)
        self.assertEqual(p["_r_right"], 0)
        self.assertEqual(p["_y_left"], 1)
        self.assertEqual(p["_r_left"], 2)
        self.assertEqual(p["m3_red_card_left"], " 2")
        self.assertEqual(p["_piste"], "3")
        self.assertEqual(p["m3_period"], "02")

    def test_garbage(self):
        p = parse_raw_frame(b"\x01\xff\x00zz\x04")
        self.assertEqual(p["frame_type"], "short")
        self.assertIsNone(p["m1_lights_red"])
        self.assertIsNone(p["m2_timer_status"])


if __name__ == "__main__":
    unittest.main()
