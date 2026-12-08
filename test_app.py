import json
import threading
import unittest
from urllib.error import HTTPError
from urllib.request import urlopen

import app


class DemoAppTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        app.set_ready(True)
        cls.server = app.create_server("127.0.0.1", 0)
        cls.port = cls.server.server_address[1]
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()
        cls.thread.join(timeout=2)

    def _get(self, path: str):
        url = f"http://127.0.0.1:{self.port}{path}"
        try:
            with urlopen(url, timeout=5) as resp:
                return resp.status, json.loads(resp.read().decode("utf-8"))
        except HTTPError as err:
            with err:
                return err.code, json.loads(err.read().decode("utf-8"))

    def test_root_returns_service_info(self):
        status, data = self._get("/")
        self.assertEqual(status, 200)
        self.assertEqual(data["service"], "devops-demo-app")
        self.assertIn("version", data)

    def test_healthz_returns_200(self):
        status, data = self._get("/healthz")
        self.assertEqual(status, 200)
        self.assertEqual(data["status"], "alive")

    def test_readyz_reflects_draining_state(self):
        app.set_ready(True)
        status, data = self._get("/readyz")
        self.assertEqual(status, 200)
        self.assertEqual(data["status"], "ready")

        app.set_ready(False)
        status, data = self._get("/readyz")
        self.assertEqual(status, 503)
        self.assertEqual(data["status"], "draining")
        app.set_ready(True)

    def test_unknown_path_returns_404(self):
        status, data = self._get("/does-not-exist")
        self.assertEqual(status, 404)
        self.assertEqual(data["error"], "not_found")


if __name__ == "__main__":
    unittest.main()
