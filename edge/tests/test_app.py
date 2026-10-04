"""Flask endpoints smoke test (skipped when Flask is not installed)."""

import os
import tempfile
import unittest

try:
    import flask  # noqa: F401
    FLASK_OK = True
except ImportError:
    FLASK_OK = False


@unittest.skipUnless(FLASK_OK, "flask not installed")
class EdgeAppTest(unittest.TestCase):

    @classmethod
    def setUpClass(cls):
        os.environ["FMA21_RELAY_URL"] = ""        # local-only mode
        cls.tmp = tempfile.TemporaryDirectory()
        cls.settings_file = os.path.join(cls.tmp.name, "fma21.env")
        os.environ["FMA21_SETTINGS_FILE"] = cls.settings_file
        import app as edge_app
        cls.app = edge_app
        cls.client = edge_app.app.test_client()

    @classmethod
    def tearDownClass(cls):
        cls.app.uplink.stop(timeout=1)
        os.environ.pop("FMA21_SETTINGS_FILE", None)
        cls.tmp.cleanup()

    def test_scoreboard_served_from_web(self):
        r = self.client.get("/")
        self.assertEqual(r.status_code, 200)
        self.assertIn(b"API_STREAM", r.data)

    def test_names_roundtrip_into_state(self):
        r = self.client.post("/api/names", json={"left_name": "Kovtun", "left_nat": "UKR"})
        self.assertTrue(r.get_json()["ok"])
        self.assertEqual(self.client.get("/api/names").get_json()["left_name"], "Kovtun")
        self.assertEqual(self.client.get("/api/state").get_json()["names"]["left_nat"], "UKR")

    def test_uplink_status_local_only(self):
        self.client.post("/api/settings", json={
            "piste_id": "1", "relay_url": "", "serial_port": "/dev/ttyACM0",
            "uplink_enabled": True})
        u = self.client.get("/api/uplink/status").get_json()
        self.assertFalse(u["enabled"])
        self.assertIn("FMA21_RELAY_URL", u["last_error"])

    def test_settings_save_apply_and_mask_token(self):
        r = self.client.post("/api/settings", json={
            "piste_id": "5", "relay_url": "http://127.0.0.1:9",
            "relay_token": "super-secret-token-9876", "serial_port": "/dev/ttyUSB1",
            "uplink_enabled": True})
        self.assertEqual(r.status_code, 200, r.get_json())
        data = r.get_json()
        self.assertEqual(data["settings"]["piste_id"], "5")
        self.assertEqual(data["settings"]["token_hint"], "9876")
        self.assertNotIn("super-secret", r.get_data(as_text=True))
        self.assertNotIn("super-secret", self.client.get("/api/settings").get_data(as_text=True))

        # persisted and applied live
        from settings import load
        saved = load(self.settings_file)
        self.assertEqual(saved["FMA21_RELAY_URL"], "ws://127.0.0.1:9/ingest")
        self.assertEqual(saved["FMA21_RELAY_TOKEN"], "super-secret-token-9876")
        u = self.client.get("/api/uplink/status").get_json()
        self.assertEqual(u["url"], "ws://127.0.0.1:9/ingest/5")
        from uplink import WEBSOCKET_OK
        self.assertEqual(u["enabled"], WEBSOCKET_OK)

        # empty token keeps the stored one; disabling stops the uplink
        r = self.client.post("/api/settings", json={
            "piste_id": "5", "relay_url": "http://127.0.0.1:9", "relay_token": "",
            "serial_port": "/dev/ttyUSB1", "uplink_enabled": False})
        self.assertEqual(r.status_code, 200)
        self.assertEqual(load(self.settings_file)["FMA21_RELAY_TOKEN"], "super-secret-token-9876")
        self.assertFalse(self.client.get("/api/uplink/status").get_json()["enabled"])

    def test_settings_validation_errors(self):
        r = self.client.post("/api/settings", json={
            "piste_id": "bad id", "relay_url": "x", "serial_port": ""})
        self.assertEqual(r.status_code, 400)
        self.assertIn("piste_id", r.get_json()["errors"])
        self.assertIn("serial_port", r.get_json()["errors"])

    def test_admin_page(self):
        r = self.client.get("/admin")
        self.assertEqual(r.status_code, 200)
        self.assertIn(b"uplinkPill", r.data)
        self.assertIn(b"settingsForm", r.data)


if __name__ == "__main__":
    unittest.main()
