import os
import sys
import unittest
from unittest.mock import patch

ROOT_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if ROOT_DIR not in sys.path:
    sys.path.append(ROOT_DIR)

os.environ.setdefault("DB_TYPE", "local")
os.environ.setdefault("STORAGE_TYPE", "local")

from fastapi.testclient import TestClient
import app.main as main_mod


class TestHealthEndpoint(unittest.TestCase):
    def setUp(self):
        self.client = TestClient(main_mod.app)

    def test_health_endpoint_unauthenticated_returns_ok_and_version_metadata(self):
        with patch.dict(
            os.environ,
            {
                "DISABLE_AUTH": "false",
                "ALLOWED_BETA_EMAILS": "alice@example.com",
                "APP_VERSION": "2.1.0",
                "GIT_COMMIT_SHA": "abc1234",
            },
        ):
            res = self.client.get("/api/health")
        self.assertEqual(res.status_code, 200)
        body = res.json()
        self.assertEqual(body["status"], "ok")
        self.assertEqual(body["version"], "2.1.0")
        self.assertEqual(body["commit"], "abc1234")


if __name__ == "__main__":
    unittest.main()
