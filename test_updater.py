#!/usr/bin/env python3
"""Offline unit tests for registry-updater/update_registry.py."""

from __future__ import annotations

import json
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parent))
import update_registry as ur  # noqa: E402


class _MockHandler(BaseHTTPRequestHandler):
    def log_message(self, format: str, *args: object) -> None:  # noqa: A002
        return

    def _send(self, status: int, body: bytes, content_type: str = "application/json") -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def do_HEAD(self) -> None:  # noqa: N802
        if self.path.startswith("/streams/ok"):
            self._send(200, b"", "application/vnd.apple.mpegurl")
        elif self.path.startswith("/streams/range_only"):
            self._send(405, b"", "text/plain")
        else:
            self._send(404, b"", "text/plain")

    def do_GET(self) -> None:  # noqa: N802
        port = self.server.server_port  # type: ignore[attr-defined]
        base = f"http://127.0.0.1:{port}"

        if self.path.startswith("/streams/range_only"):
            self._send(206, b"ok", "video/mp4")
            return
        if self.path.startswith("/streams/ok"):
            self._send(200, b"#EXTM3U\n", "application/vnd.apple.mpegurl")
            return

        if self.path == "/repo/config.json":
            payload = {
                "sites": [
                    {
                        "key": "unsafe-jar",
                        "name": "Unsafe Spider",
                        "type": 3,
                        "api": "csp_Unsafe",
                        "jar": f"{base}/evil.jar",
                    },
                    {
                        "key": "vod-auto",
                        "name": "Auto Detail VOD",
                        "type": 1,
                        "api": f"{base}/api/vod",
                    },
                ],
                "lives": [
                    {"name": "Relative Live", "url": "./live.txt"},
                ],
            }
            text = f"// mirror,{base}/ignored\n" + json.dumps(payload)
            self._send(200, text.encode("utf-8"), "text/plain")
            return

        if self.path == "/repo/live.txt":
            txt = f"Open,#genre#\nDemo Channel,{base}/streams/ok.m3u8\n"
            self._send(200, txt.encode("utf-8"), "text/plain")
            return

        if self.path == "/api/vod":
            payload = {"list": [{"vod_id": 1, "vod_name": "Needs Detail"}]}
            self._send(200, json.dumps(payload).encode("utf-8"))
            return

        if self.path == "/api/vod?ac=detail":
            payload = {
                "list": [
                    {
                        "vod_id": 1,
                        "vod_name": "Public Film",
                        "vod_play_url": f"HD${base}/streams/range_only.mp4",
                    }
                ]
            }
            self._send(200, json.dumps(payload).encode("utf-8"))
            return

        if self.path == "/jar-only.json":
            payload = {
                "sites": [{"key": "j", "type": 3, "api": "csp_X", "jar": f"{base}/x.jar"}]
            }
            self._send(200, json.dumps(payload).encode("utf-8"))
            return

        if self.path == "/direct.m3u":
            m3u = f"#EXTM3U\n#EXTINF:-1,Open Live\n{base}/streams/ok2.m3u8\n"
            self._send(200, m3u.encode("utf-8"), "text/plain")
            return

        self._send(404, b"not found", "text/plain")


class TestRegistryUpdater(unittest.TestCase):
    server: ThreadingHTTPServer
    thread: threading.Thread
    base_url: str

    @classmethod
    def setUpClass(cls) -> None:
        cls.server = ThreadingHTTPServer(("127.0.0.1", 0), _MockHandler)
        cls.base_url = f"http://127.0.0.1:{cls.server.server_port}"
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()

    @classmethod
    def tearDownClass(cls) -> None:
        cls.server.shutdown()
        cls.server.server_close()

    def test_strip_json_comments(self) -> None:
        raw = (
            '\ufeff/* header */\n'
            '{\n'
            '  "url": "https://example.com/a.m3u8", // inline\n'
            '  "items": [{"name": "One",},],\n'
            '}\n'
        )
        cleaned = ur.strip_json_comments(raw)
        data = json.loads(cleaned)
        self.assertEqual(data["url"], "https://example.com/a.m3u8")
        self.assertEqual(data["items"][0]["name"], "One")

    def test_normalize_repo_raw_url(self) -> None:
        self.assertEqual(
            ur.normalize_repo_raw_url(
                "https://github.moeyy.xyz/https://raw.githubusercontent.com/u/r/main/a.json"
            ),
            "https://raw.githubusercontent.com/u/r/main/a.json",
        )
        self.assertEqual(
            ur.normalize_repo_raw_url(
                "https://999740.xyz/raw.githubusercontent.com/u/r/main/b.json"
            ),
            "https://raw.githubusercontent.com/u/r/main/b.json",
        )
        self.assertEqual(
            ur.normalize_repo_raw_url(
                "https://ghps.cc/https://github.com/u/r/blob/main/c.m3u"
            ),
            "https://raw.githubusercontent.com/u/r/main/c.m3u",
        )

    def test_verify_candidate_url_skips_jar_resolves_relative_and_retries_detail(self) -> None:
        entries, reason = ur.verify_candidate_url(f"{self.base_url}/jar-only.json", timeout=3.0)
        self.assertEqual(entries, [])
        self.assertIn(".jar", reason)

        entries, reason = ur.verify_candidate_url(f"{self.base_url}/repo/config.json", timeout=3.0)
        self.assertEqual(len(entries), 2, reason)
        urls = {e["url"] for e in entries}
        self.assertIn(f"{self.base_url}/api/vod", urls)
        self.assertIn(f"{self.base_url}/repo/live.txt", urls)
        types = {e["type"] for e in entries}
        self.assertEqual(types, {"json_catalog", "m3u_playlist"})

    def test_run_update_writes_valid_registry_and_report(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            cfg_path = tmp_path / "config.json"
            out_path = tmp_path / "registry.json"
            rep_path = tmp_path / "scan_report.md"

            cfg_path.write_text(
                json.dumps(
                    {
                        "registryId": "test-reg",
                        "registryName": "Test Registry",
                        "searchQueries": [],
                        "seedUrls": [
                            f"{self.base_url}/repo/config.json",
                            f"{self.base_url}/direct.m3u",
                            f"{self.base_url}/jar-only.json",
                            f"{self.base_url}/missing.json",
                        ],
                    }
                ),
                encoding="utf-8",
            )

            registry = ur.run_update(cfg_path, out_path, rep_path, dry_run=False)
            self.assertEqual(registry["registryId"], "test-reg")
            self.assertEqual(len(registry["sources"]), 3)
            self.assertTrue(out_path.exists())
            self.assertTrue(rep_path.exists())

            saved = json.loads(out_path.read_text(encoding="utf-8"))
            for src in saved["sources"]:
                for key in ("id", "name", "type", "version", "updatedAt", "url"):
                    self.assertIn(key, src)
                self.assertIn(src["type"], ("json_catalog", "m3u_playlist"))

            report_text = rep_path.read_text(encoding="utf-8")
            self.assertIn("Working Sources Published:** 3", report_text)
            self.assertIn(".jar", report_text)

    def test_extract_urls_from_text_filters_noise_and_unwraps_proxies(self) -> None:
        thread = """
        Try [list](https://ghps.cc/https://raw.githubusercontent.com/u/r/main/movies.m3u),
        also https://cdn.example.com/feed.json and https://img.example.com/logo.png
        and skip https://bad.example.com/spider.jar and https://github.com/u/r
        """
        urls = ur.extract_urls_from_text(thread)
        self.assertEqual(
            set(urls),
            {
                "https://raw.githubusercontent.com/u/r/main/movies.m3u",
                "https://cdn.example.com/feed.json",
            },
        )

    def test_apply_diversity_cap_limits_entries_per_repo(self) -> None:
        entries = [
            {
                "url": f"https://raw.githubusercontent.com/alice/big/main/l{i}.m3u",
                "latencyMs": 100 + i * 10,
            }
            for i in range(5)
        ] + [
            {
                "url": f"https://raw.githubusercontent.com/bob/alt/main/a{i}.m3u",
                "latencyMs": 200 + i * 10,
            }
            for i in range(2)
        ]
        selected = ur.apply_diversity_cap(entries, max_per_repo=2, max_total=5)
        self.assertEqual(len(selected), 4)
        alice_kept = [e for e in selected if "alice/big" in e["url"]]
        bob_kept = [e for e in selected if "bob/alt" in e["url"]]
        self.assertEqual(len(alice_kept), 2)
        self.assertEqual(len(bob_kept), 2)
        self.assertEqual(alice_kept[0]["latencyMs"], 100)
        self.assertEqual(alice_kept[1]["latencyMs"], 110)


if __name__ == "__main__":
    unittest.main()
