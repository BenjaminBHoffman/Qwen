"""Atomic state files and the HTTP adapter (atomic writes, NFR-2.3 file modes, NFR-4.5 timeouts)."""

from __future__ import annotations

import stat
import time
import unittest
from unittest import mock

from assistant.core import net
from assistant.core.fsutil import PRIVATE, StateFileError, read_json, write_atomic, write_json
from tests.helpers import Recorded, StandIn, TempDirTestCase, free_port


class AtomicWriteTests(TempDirTestCase):
    def test_creates_folders_and_writes_the_content(self) -> None:
        target = self.tmp / "a" / "b" / "state.json"
        write_json(target, {"x": 1})
        self.assertEqual(read_json(target, None), {"x": 1})

    def test_private_files_are_chmod_600(self) -> None:
        target = self.tmp / "secret.json"
        write_atomic(target, "token", mode=PRIVATE)
        self.assertEqual(stat.S_IMODE(target.stat().st_mode), 0o600)

    def test_a_failed_write_keeps_the_old_file_and_leaves_no_temporary_file(self) -> None:
        target = self.tmp / "state.json"
        write_atomic(target, "old")
        with (mock.patch("assistant.core.fsutil.os.replace", side_effect=OSError("disk full")),
              self.assertRaises(OSError)):
            write_atomic(target, "new")
        self.assertEqual(target.read_text(), "old")
        self.assertEqual([path.name for path in self.tmp.iterdir()], ["state.json"])

    def test_a_missing_file_gives_the_default(self) -> None:
        self.assertEqual(read_json(self.tmp / "nope.json", {"empty": True}), {"empty": True})

    def test_a_damaged_file_names_the_file_and_the_fix(self) -> None:
        target = self.tmp / "watch.json"
        target.write_text("{not json")
        with self.assertRaises(StateFileError) as caught:
            read_json(target, {})
        self.assertIn(str(target), str(caught.exception))
        self.assertIn("mv ", str(caught.exception))


class NetTests(unittest.TestCase):
    def test_posts_json_and_returns_the_response(self) -> None:
        with StandIn((200, {}, {"ok": True})) as server:
            response = net.post_json(server.url + "/v1/x", {"a": 1}, timeout=5, headers={"X-Test": "1"})
        self.assertEqual((response.status, response.json()), (200, {"ok": True}))
        self.assertEqual(server.requests[0].json(), {"a": 1})
        self.assertEqual(server.requests[0].headers.get("X-Test"), "1")

    def test_error_statuses_are_returned_not_raised(self) -> None:
        with StandIn((429, {"Retry-After": "3"}, {"error": {"message": "slow down"}})) as server:
            response = net.post_json(server.url, {}, timeout=5)
        self.assertEqual(response.status, 429)
        self.assertEqual(response.header("retry-after"), "3")

    def test_only_http_and_https_urls_are_opened(self) -> None:
        for url in ("file:///etc/passwd", "ftp://example.com/x", "http:///no-host"):
            with self.subTest(url=url), self.assertRaises(net.NetError):
                net.request("GET", url, timeout=1)

    def test_redirects_to_other_schemes_are_not_followed(self) -> None:
        with StandIn((302, {"Location": "file:///etc/passwd"}, "")) as server:
            response = net.request("GET", server.url, timeout=5)
        self.assertEqual(response.status, 302)

    def test_a_refused_connection_is_a_net_error_but_not_a_timeout(self) -> None:
        with self.assertRaises(net.NetError) as caught:
            net.post_json(f"http://127.0.0.1:{free_port()}/", {}, timeout=2)
        self.assertFalse(caught.exception.timeout)

    def test_a_timeout_is_flagged(self) -> None:
        def slow(_request: Recorded) -> tuple[int, dict[str, str], dict[str, str]]:
            time.sleep(1.0)
            return 200, {}, {}

        with StandIn(slow) as server, self.assertRaises(net.NetError) as caught:
            net.post_json(server.url, {}, timeout=0.2)
        self.assertTrue(caught.exception.timeout)

    def test_oversized_bodies_are_dropped(self) -> None:
        with StandIn((200, {}, "x" * 2000)) as server, self.assertRaises(net.NetError):
            net.request("GET", server.url, timeout=5, max_bytes=1000)

    def test_loopback_hosts_are_recognized(self) -> None:
        for host in ("127.0.0.1", "localhost", "::1", "[::1]"):
            self.assertTrue(net.is_loopback(host))
        self.assertFalse(net.is_loopback("api.openai.com"))
