#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
"""Unit & HTTP tests for the scoped Bearer-token cloud crawler API."""
from __future__ import annotations

import json
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from crawler.api_server import CrawlerServiceState, TokenAuthorizer, create_server  # noqa: E402
from crawler.config import Config  # noqa: E402
from crawler.store import CrawlerStore  # noqa: E402


class ApiServerTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        data_dir = Path(self.tmp.name)
        self.config = Config(
            data_dir=data_dir,
            db_path=data_dir / "index.db",
            token_file=data_dir / "token",
            log_path=data_dir / "crawler.log",
        )
        store = CrawlerStore(self.config.db_path)
        store.upsert_repo(
            {
                "slug": "acme/sec-dashboard",
                "owner": "acme",
                "name": "sec-dashboard",
                "description": "Open-source SIEM and security dashboard UI for SOC analysts",
                "stars": 1450,
                "forks": 120,
                "language": "TypeScript",
                "topics": ["security", "siem", "dashboard"],
                "html_url": "https://github.com/acme/sec-dashboard",
                "created_at": "2025-07-01T00:00:00Z",
                "pushed_at": "2026-12-09T00:00:00Z",
            },
            source="test",
        )
        store.add_snapshot("acme/sec-dashboard", stars=1200, forks=100, stars_in_period=120, period="daily", trending_rank=3, source="test")
        store.add_snapshot("acme/sec-dashboard", stars=1450, forks=120, stars_in_period=250, period="daily", trending_rank=2, source="test")
        store.close()

        tokens_json = json.dumps([
            {"name": "superui", "token": "tok_read_only", "scopes": ["read:status", "read:repos", "read:rising", "read:discover"]},
            {"name": "scheduler", "token": "tok_admin_tick", "scopes": ["read:status", "admin:tick", "admin:backup"]},
        ])
        self.tick_calls = 0

        def fake_tick(_cfg):
            self.tick_calls += 1
            return {"trending": 5, "expanded": 2, "related": 1}

        self.state = CrawlerServiceState(
            config=self.config,
            authorizer=TokenAuthorizer.from_json(tokens_json),
            gcs_bucket=None,
            tick_fn=fake_tick,
        )
        self.state.ready = True
        self.server = create_server("127.0.0.1", 0, self.state)
        self.port = self.server.server_address[1]
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self.tmp.cleanup()

    def _req(self, method: str, path: str, token: str | None = None, body: dict | None = None):
        headers = {}
        data = None
        if token:
            headers["Authorization"] = f"Bearer {token}"
        if body is not None:
            data = json.dumps(body).encode("utf-8")
            headers["Content-Type"] = "application/json"
        req = urllib.request.Request(
            f"http://127.0.0.1:{self.port}{path}",
            data=data,
            headers=headers,
            method=method,
        )
        try:
            with urllib.request.urlopen(req, timeout=5) as resp:
                return resp.status, json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as err:
            return err.code, json.loads(err.read().decode("utf-8"))

    def test_health_is_public(self) -> None:
        code, data = self._req("GET", "/health")
        self.assertEqual(code, 200)
        self.assertTrue(data["ok"])
        self.assertEqual(data["repos"], 1)

    def test_unauthenticated_and_wrong_scope_rejected(self) -> None:
        code, _ = self._req("GET", "/v1/status")
        self.assertEqual(code, 401)

        code, _ = self._req("GET", "/v1/status", token="wrong_token")
        self.assertEqual(code, 401)

        # superui read token MUST be denied 403 on admin:tick
        code, data = self._req("POST", "/v1/tick", token="tok_read_only")
        self.assertEqual(code, 403)
        self.assertIn("admin:tick", data["error"])
        self.assertEqual(self.tick_calls, 0)

    def test_scoped_read_and_admin_endpoints(self) -> None:
        code, status = self._req("GET", "/v1/status", token="tok_read_only")
        self.assertEqual(code, 200)
        self.assertEqual(status["repos"], 1)
        self.assertEqual(status["source"], "cloud_api")

        code, stats = self._req("POST", "/v1/repos/stats", token="tok_read_only", body={"slugs": ["acme/sec-dashboard"]})
        self.assertEqual(code, 200)
        self.assertEqual(stats["stats"]["acme/sec-dashboard"]["stars"], 1450)
        self.assertEqual(stats["stats"]["acme/sec-dashboard"]["star_delta"], 250)

        code, rising = self._req("GET", "/v1/repos/rising?limit=10", token="tok_read_only")
        self.assertEqual(code, 200)
        self.assertEqual(len(rising["items"]), 1)
        self.assertEqual(rising["items"][0]["slug"], "acme/sec-dashboard")

        code, disc = self._req("GET", "/v1/repos/discover?min_stars=400&limit=10", token="tok_read_only")
        self.assertEqual(code, 200)
        self.assertEqual(len(disc["items"]), 1)

        code, search = self._req("GET", "/v1/repos/search?q=siem", token="tok_read_only")
        self.assertEqual(code, 200)
        self.assertEqual(search["items"][0]["slug"], "acme/sec-dashboard")

        code, tick = self._req("POST", "/v1/tick", token="tok_admin_tick")
        self.assertEqual(code, 200)
        self.assertTrue(tick["ok"])
        self.assertEqual(self.tick_calls, 1)


if __name__ == "__main__":
    unittest.main()
