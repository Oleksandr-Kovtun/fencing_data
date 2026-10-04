import os
import stat
import tempfile
import unittest

import settings

CURRENT = {
    "FMA21_PISTE_ID": "1",
    "FMA21_RELAY_URL": "wss://fma21-relay.onrender.com/ingest",
    "FMA21_RELAY_TOKEN": "secret-token-1234",
    "FMA21_SERIAL_PORT": "/dev/ttyACM0",
    "FMA21_UPLINK_ENABLED": "1",
}


def form(**over):
    f = {"piste_id": "2", "relay_url": "https://fma21-relay.onrender.com",
         "relay_token": "", "serial_port": "/dev/ttyUSB0", "uplink_enabled": True}
    f.update(over)
    return f


class NormalizeUrlTest(unittest.TestCase):

    def test_variants(self):
        n = settings.normalize_relay_url
        self.assertEqual(n("https://fma21-relay.onrender.com"), "wss://fma21-relay.onrender.com/ingest")
        self.assertEqual(n("https://fma21-relay.onrender.com/"), "wss://fma21-relay.onrender.com/ingest")
        self.assertEqual(n("fma21-relay.onrender.com"), "wss://fma21-relay.onrender.com/ingest")
        self.assertEqual(n("http://192.168.1.10:8000"), "ws://192.168.1.10:8000/ingest")
        self.assertEqual(n("wss://x.onrender.com/ingest"), "wss://x.onrender.com/ingest")
        self.assertEqual(n("  "), "")


class ValidateTest(unittest.TestCase):

    def test_valid_form_keeps_token_for_same_host(self):
        values, errors = settings.validate(form(), CURRENT)
        self.assertEqual(errors, {})
        self.assertEqual(values["FMA21_PISTE_ID"], "2")
        self.assertEqual(values["FMA21_RELAY_URL"], "wss://fma21-relay.onrender.com/ingest")
        self.assertEqual(values["FMA21_RELAY_TOKEN"], "secret-token-1234")
        self.assertEqual(values["FMA21_SERIAL_PORT"], "/dev/ttyUSB0")
        self.assertEqual(values["FMA21_UPLINK_ENABLED"], "1")

    def test_stored_token_not_reused_for_other_host(self):
        _, errors = settings.validate(form(relay_url="https://evil.example.com"), CURRENT)
        self.assertIn("relay_token", errors)
        values, errors = settings.validate(
            form(relay_url="https://other.onrender.com", relay_token="new-token"), CURRENT)
        self.assertEqual(errors, {})
        self.assertEqual(values["FMA21_RELAY_TOKEN"], "new-token")

    def test_rejects_bad_values_and_newline_injection(self):
        _, errors = settings.validate(form(
            piste_id="1\nFMA21_RELAY_URL=x", relay_token="a b",
            serial_port="/dev/tty\nX", relay_url="ftp://host"), CURRENT)
        self.assertEqual(set(errors), {"piste_id", "relay_token", "serial_port", "relay_url"})

    def test_empty_url_means_local_only(self):
        values, errors = settings.validate(form(relay_url="", uplink_enabled=False), CURRENT)
        self.assertEqual(errors, {})
        self.assertEqual(values["FMA21_RELAY_URL"], "")
        self.assertEqual(values["FMA21_UPLINK_ENABLED"], "0")


class FileTest(unittest.TestCase):

    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        self.path = os.path.join(self.dir.name, "sub", "fma21.env")

    def test_save_load_roundtrip_private_and_merging(self):
        with open(os.path.join(self.dir.name, "x"), "w"):
            pass
        os.makedirs(os.path.dirname(self.path))
        with open(self.path, "w") as f:
            f.write("# comment\nFMA21_PISTE_ID=1\nCUSTOM_KEY='kept'\nbroken line\n")
        settings.save({"FMA21_PISTE_ID": "7", "FMA21_RELAY_TOKEN": "t"}, self.path)
        self.assertEqual(settings.load(self.path),
                         {"FMA21_PISTE_ID": "7", "FMA21_RELAY_TOKEN": "t", "CUSTOM_KEY": "kept"})
        self.assertEqual(stat.S_IMODE(os.stat(self.path).st_mode), 0o600)
        self.assertEqual([n for n in os.listdir(os.path.dirname(self.path)) if n.startswith(".")], [])

    def test_missing_file_and_path_resolution(self):
        self.assertEqual(settings.load(self.path), {})
        self.assertTrue(settings.writable(self.path))
        env = {"FMA21_SETTINGS_FILE": "", "STATE_DIRECTORY": "/var/lib/fma21"}
        old = {k: os.environ.get(k) for k in env}
        try:
            os.environ.pop("FMA21_SETTINGS_FILE", None)
            os.environ["STATE_DIRECTORY"] = "/var/lib/fma21"
            self.assertEqual(settings.settings_path(), "/var/lib/fma21/fma21.env")
        finally:
            for k, v in old.items():
                if v is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = v


if __name__ == "__main__":
    unittest.main()
