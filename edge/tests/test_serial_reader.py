"""
SerialReader lifecycle tests with a fake port (no hardware needed).
Run with: python3 -m unittest discover -s tests -t .
"""

import queue
import threading
import time
import unittest
from unittest import mock

import serial

import serial_reader
from config import Config
from state import CompetitionState

FULL_FRAME = b"\x01R0G1W0w0\x0203:00.00\x02ST.012:005.0100.0102.3.02\x04"


class FastConfig(Config):
    RECONNECT_DELAY = 0.05


class FakeSerial:
    """Feeds queued chunks to read(); an Exception in the queue is raised."""

    def __init__(self, **kwargs):
        self.kwargs  = kwargs
        self.is_open = True
        self.feed: queue.Queue = queue.Queue()

    @property
    def in_waiting(self):
        return 0

    def read(self, n):
        try:
            item = self.feed.get(timeout=0.05)
        except queue.Empty:
            return b""
        if isinstance(item, Exception):
            raise item
        return item

    def cancel_read(self):
        self.feed.put(b"")

    def close(self):
        self.is_open = False


class FakeFactory:
    """Stands in for serial.Serial; can be told to fail N times first."""

    def __init__(self, fail: int = 0):
        self.fail      = fail
        self.attempts  = 0
        self.instances: list[FakeSerial] = []

    def __call__(self, **kwargs):
        self.attempts += 1
        if self.fail:
            self.fail -= 1
            raise serial.SerialException("could not open port: No such file")
        s = FakeSerial(**kwargs)
        self.instances.append(s)
        return s


def wait_for(cond, timeout=2.0):
    end = time.time() + timeout
    while time.time() < end:
        if cond():
            return True
        time.sleep(0.01)
    return False


def reader_threads():
    return [t for t in threading.enumerate() if t.name == "fma21-reader" and t.is_alive()]


class SerialReaderTest(unittest.TestCase):

    def setUp(self):
        self.factory = FakeFactory()
        patcher = mock.patch.object(serial_reader.serial, "Serial", self.factory)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.state  = CompetitionState()
        self.events = self.state.add_listener()
        self.reader = serial_reader.SerialReader(FastConfig(), self.state)
        self.addCleanup(self.reader.close)

    def drain_events(self):
        out = []
        while not self.events.empty():
            out.append(self.events.get_nowait())
        return out

    def test_frame_is_parsed_into_state(self):
        ok, _ = self.reader.open("/dev/fake")
        self.assertTrue(ok)
        self.factory.instances[0].feed.put(FULL_FRAME)
        self.assertTrue(wait_for(lambda: self.reader.frames_received == 1))
        self.assertEqual(self.state.m3_score_right, "012")

    def test_open_without_retry_fails_fast(self):
        self.factory.fail = 1
        ok, msg = self.reader.open("/dev/fake")
        self.assertFalse(ok)
        self.assertIn("Failed to open", msg)
        self.assertFalse(self.reader.is_active())

    def test_reconnects_after_serial_error(self):
        self.reader.open("/dev/fake")
        self.factory.fail = 2   # adapter "unplugged" for two attempts
        self.factory.instances[0].feed.put(serial.SerialException("device disconnected"))

        self.assertTrue(wait_for(lambda: len(self.factory.instances) == 2))
        self.assertTrue(wait_for(self.reader.is_open))
        self.assertFalse(self.factory.instances[0].is_open)
        self.assertEqual(self.reader.reconnects, 1)

        st = self.reader.status()
        self.assertTrue(st["connected"])
        self.assertFalse(st["reconnecting"])

        # The new port is actually being read
        self.factory.instances[1].feed.put(FULL_FRAME)
        self.assertTrue(wait_for(lambda: self.reader.frames_received == 1))

        events = [e for e, _ in self.drain_events()]
        self.assertIn("device_error", events)
        self.assertNotIn("error", events)

    def test_startup_retry_until_adapter_appears(self):
        self.factory.fail = 3
        ok, msg = self.reader.open("/dev/fake", retry=True)
        self.assertTrue(ok)
        self.assertTrue(self.reader.status()["reconnecting"])
        self.assertTrue(wait_for(self.reader.is_open))
        self.assertEqual(self.factory.attempts, 4)

    def test_close_stops_retrying(self):
        self.factory.fail = 10**6
        self.reader.open("/dev/fake", retry=True)
        ok, _ = self.reader.close()
        self.assertTrue(ok)
        self.assertFalse(self.reader.is_active())
        attempts = self.factory.attempts
        time.sleep(0.2)
        self.assertEqual(self.factory.attempts, attempts)
        self.assertFalse(self.reader.status()["reconnecting"])

    def test_quick_close_open_leaves_single_reader(self):
        self.reader.open("/dev/fake")
        self.reader.close()
        self.reader.open("/dev/fake")
        self.assertEqual(len(reader_threads()), 1)
        self.assertFalse(self.factory.instances[0].is_open)

        self.factory.instances[1].feed.put(FULL_FRAME)
        self.assertTrue(wait_for(lambda: self.reader.frames_received == 1))

    def test_second_open_is_rejected(self):
        self.reader.open("/dev/fake")
        ok, msg = self.reader.open("/dev/fake")
        self.assertFalse(ok)
        self.assertIn("already open", msg)


if __name__ == "__main__":
    unittest.main()
