import sys
import types
import unittest
from unittest.mock import patch

sys.modules.setdefault("decky", types.SimpleNamespace(DECKY_PLUGIN_SETTINGS_DIR="."))
import main


class RouteTests(unittest.TestCase):
    def setUp(self):
        main._routes.clear()
        self.data = {"selected": 0, "pcs": [{
            "host": "lan", "tailscaleHost": "tail", "port": 47990, "token": "test"
        }]}

    def test_falls_back_to_tailscale(self):
        def call(pc, method, path, timeout=4):
            if pc["host"] == "lan":
                raise OSError("offline")
            return {"host": "PC"}

        with patch.object(main, "_load", return_value=self.data), \
             patch.object(main, "_save"), patch.object(main, "_call", side_effect=call):
            self.assertEqual(main._request("GET", "/status")["connection"], "Tailscale")

    def test_does_not_repeat_command_after_timeout(self):
        calls = []

        def call(pc, method, path, timeout=4):
            calls.append((pc["host"], method))
            if method == "POST":
                raise OSError("timeout")
            return {"host": "PC"}

        with patch.object(main, "_load", return_value=self.data), \
             patch.object(main, "_call", side_effect=call):
            result = main._request("POST", "/power/shutdown")
        self.assertIn("error", result)
        self.assertEqual(calls, [("lan", "GET"), ("lan", "POST")])


if __name__ == "__main__":
    unittest.main()
