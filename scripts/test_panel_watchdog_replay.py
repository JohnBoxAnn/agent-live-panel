"""Focused service-side tests for repeated watchdog refreshes.

Run with: python scripts/test_panel_watchdog_replay.py

A deduplicated refresh keeps the original occurrence identity (seq,
received_wall_ms, content_hash) but is a new logical occurrence for viewers:
last_seen_wall_ms must increase strictly, even for back-to-back publishes in
one wall-clock millisecond, and its non-null TTL is renewed from that value.
"""
from __future__ import annotations

import json
import sys
import tempfile
import threading
import time
import unittest
import urllib.request
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from agent_live_panel import store as store_module
from agent_live_panel.client import read_token, request_json
from agent_live_panel.protocol import PROTOCOL
from agent_live_panel.service import PanelRuntime, make_handler
from agent_live_panel.store import PanelStore

TTL_MS = 15_000


def watchdog_payload(event_id: str = "watchdog-initial", *, elapsed_ms: int = 0,
                     ttl_ms: int | None = TTL_MS) -> dict:
    return {
        "source": "dsh.agent", "channel": "agent.activity", "kind": "state", "slot": "runtime",
        "title": "", "text": "正在处理当前任务。", "event_id": event_id,
        "client_time_ms": 100 + elapsed_ms, "ttl_ms": ttl_ms,
        "data": {"status": "in_progress", "origin": "runtime_watchdog",
                 "elapsed_ms": elapsed_ms, "timestamp": f"clock-{elapsed_ms}",
                 "detail": "volatile metadata must not fork the occurrence"},
    }


def fake_store_clock(clock: dict[str, int]) -> SimpleNamespace:
    """Patch only the store's clock, leaving the service/SSE loop on real time."""
    return SimpleNamespace(time=lambda: clock["ms"] / 1000.0)


class WatchdogRefreshStoreTests(unittest.TestCase):
    def setUp(self) -> None:
        self.base_ms = int(time.time()) * 1000

    def test_same_millisecond_refreshes_strictly_increase_last_seen_and_keep_identity(self):
        clock = {"ms": self.base_ms}
        with tempfile.TemporaryDirectory() as td, mock.patch.object(
                store_module, "time", fake_store_clock(clock)):
            store = PanelStore(Path(td) / "panel.sqlite3", dedupe_window_ms=30_000)
            try:
                first = store.append(watchdog_payload())
                seq, received, digest = first["seq"], first["received_wall_ms"], first["content_hash"]
                self.assertFalse(first["deduplicated"])
                self.assertEqual((received, first["last_seen_wall_ms"], first["duplicate_count"]),
                                 (self.base_ms, self.base_ms, 0))
                self.assertEqual(first["expires_wall_ms"], self.base_ms + TTL_MS)
                self.assertEqual(first["protocol"], PROTOCOL)

                # The store clock does not advance between these accepted refreshes.
                duplicates = [
                    store.append(watchdog_payload(f"watchdog-refresh-{i}", elapsed_ms=i * 1000))
                    for i in range(1, 4)
                ]
                last_seen = [event["last_seen_wall_ms"] for event in duplicates]
                self.assertEqual(last_seen, [self.base_ms + 1, self.base_ms + 2, self.base_ms + 3])
                self.assertEqual(len(set(last_seen)), 3)
                self.assertEqual(last_seen, sorted(last_seen))
                for i, event in enumerate(duplicates, start=1):
                    with self.subTest(refresh=i):
                        self.assertTrue(event["deduplicated"])
                        self.assertEqual(event["seq"], seq)
                        self.assertEqual(event["received_wall_ms"], received)
                        self.assertEqual(event["content_hash"], digest)
                        self.assertEqual(event["duplicate_count"], i)
                        self.assertGreater(event["last_seen_wall_ms"], self.base_ms + i - 1)
                        self.assertEqual(event["expires_wall_ms"], self.base_ms + TTL_MS + i)
                        self.assertEqual(event["expires_ms"], event["expires_wall_ms"])
                        # Dedupe updates only liveness fields, never the payload of the first occurrence.
                        self.assertEqual(event["data"]["elapsed_ms"], 0)
                        self.assertEqual(event["client_time_ms"], 100)

                snap = store.snapshot()
                self.assertEqual(snap["seq"], seq)
                self.assertEqual(len(snap["states"]), 1)
                row = snap["states"][0]
                self.assertEqual((row["seq"], row["received_wall_ms"], row["last_seen_wall_ms"],
                                  row["duplicate_count"]), (seq, self.base_ms, self.base_ms + 3, 3))
                self.assertEqual(row["content_hash"], digest)
                self.assertEqual(row["expires_ms"], self.base_ms + TTL_MS + 3)
                self.assertEqual(row["protocol"], PROTOCOL)
                self.assertEqual(row["data"]["origin"], "runtime_watchdog")
                self.assertNotIn("deduplicated", row)  # only the publish response uses that flag

                replayed = store.events_since(0)
                self.assertEqual(len(replayed), 1)
                self.assertEqual(replayed[0]["seq"], seq)
                self.assertEqual(replayed[0]["received_wall_ms"], received)
                self.assertEqual(replayed[0]["last_seen_wall_ms"], self.base_ms + 3)
                self.assertEqual(replayed[0]["duplicate_count"], 3)
                self.assertEqual(store.counts(), {"events": 1, "active_states": 1, "max_seq": seq})
            finally:
                store.close()

    def test_ttl_extension_and_refresh_order_survive_reopen(self):
        clock = {"ms": self.base_ms}
        with tempfile.TemporaryDirectory() as td, mock.patch.object(
                store_module, "time", fake_store_clock(clock)):
            path = Path(td) / "panel.sqlite3"
            store = PanelStore(path, dedupe_window_ms=30_000)
            try:
                first = store.append(watchdog_payload())
                seq, received, digest = first["seq"], first["received_wall_ms"], first["content_hash"]
                refreshed = store.append(watchdog_payload("watchdog-refresh-before-reopen"))
                self.assertTrue(refreshed["deduplicated"])
                self.assertEqual((refreshed["last_seen_wall_ms"], refreshed["duplicate_count"],
                                  refreshed["expires_wall_ms"]),
                                 (self.base_ms + 1, 1, self.base_ms + TTL_MS + 1))
            finally:
                store.close()

            reopened = PanelStore(path, dedupe_window_ms=30_000)
            try:
                row = reopened.snapshot()["states"][0]
                self.assertEqual((row["seq"], row["received_wall_ms"], row["last_seen_wall_ms"],
                                  row["duplicate_count"], row["expires_ms"], row["content_hash"]),
                                 (seq, received, self.base_ms + 1, 1, self.base_ms + TTL_MS + 1, digest))

                # A later wall-clock refresh moves forward by real elapsed time and
                # extends TTL relative to the new last_seen, not the original receipt.
                clock["ms"] = self.base_ms + 5_000
                renewed = reopened.append(watchdog_payload("watchdog-refresh-after-reopen"))
                self.assertTrue(renewed["deduplicated"])
                self.assertEqual((renewed["seq"], renewed["received_wall_ms"], renewed["content_hash"]),
                                 (seq, received, digest))
                self.assertEqual(renewed["last_seen_wall_ms"], self.base_ms + 5_000)
                self.assertEqual(renewed["expires_wall_ms"], self.base_ms + 5_000 + TTL_MS)
                self.assertGreater(renewed["expires_wall_ms"], row["expires_ms"])
                self.assertEqual(renewed["duplicate_count"], 2)
            finally:
                reopened.close()

            # Reopening in the same wall millisecond cannot reuse the persisted
            # last_seen value: the next accepted refresh is still strictly newer.
            again = PanelStore(path, dedupe_window_ms=30_000)
            try:
                refreshed = again.append(watchdog_payload("watchdog-refresh-after-second-reopen"))
                self.assertTrue(refreshed["deduplicated"])
                self.assertEqual((refreshed["seq"], refreshed["received_wall_ms"], refreshed["content_hash"]),
                                 (seq, received, digest))
                self.assertEqual(refreshed["last_seen_wall_ms"], self.base_ms + 5_001)
                self.assertEqual(refreshed["expires_wall_ms"], self.base_ms + 5_001 + TTL_MS)
                self.assertEqual(refreshed["duplicate_count"], 3)
                row = again.snapshot()["states"][0]
                self.assertEqual((row["last_seen_wall_ms"], row["duplicate_count"], row["expires_ms"]),
                                 (self.base_ms + 5_001, 3, self.base_ms + 5_001 + TTL_MS))
                self.assertEqual(len(again.events_since(0)), 1)
            finally:
                again.close()

    def test_snapshot_states_keep_refreshed_watchdog_visible_and_sorted(self):
        clock = {"ms": self.base_ms}
        with tempfile.TemporaryDirectory() as td, mock.patch.object(
                store_module, "time", fake_store_clock(clock)):
            store = PanelStore(Path(td) / "panel.sqlite3", dedupe_window_ms=30_000)
            try:
                first = store.append(watchdog_payload())
                # Newer states from several sources/channels must neither hide
                # the older refreshed row nor change its deterministic sort slot.
                for source, channel, slot, text in (
                    ("dsh.agent", "agent.activity", "main", "显式报告正在运行实机验收。"),
                    ("dsh.agent", "agent.plan", "main", "接下来：整理回归测试结果。"),
                    ("dsh.agent", "agent.result", "result", "已完成：验证其他面板状态。"),
                    ("nitrogen.game", "game.action", "main", "游戏仍在前台运行。"),
                    ("voice.stt", "voice.transcript", "main", "语音转写仍然可用。"),
                ):
                    store.append({"source": source, "channel": channel, "kind": "state", "slot": slot,
                                  "title": "", "text": text, "data": {"origin": "explicit_report"}})
                original_keys = [(event["source"], event["channel"], event["slot"])
                                 for event in store.snapshot()["states"]]
                self.assertEqual(original_keys, sorted(original_keys))
                self.assertEqual(len(original_keys), 6)
                self.assertIn(("dsh.agent", "agent.activity", "runtime"), original_keys)

                # Renew before the first expiry, then move past that original
                # expiry: the refreshed row is still present and in the same slot.
                clock["ms"] = self.base_ms + 10_000
                renewed = store.append(watchdog_payload("watchdog-before-original-expiry"))
                self.assertTrue(renewed["deduplicated"])
                self.assertEqual(renewed["expires_wall_ms"], self.base_ms + 25_000)
                clock["ms"] = self.base_ms + 20_000
                after_original_expiry = store.snapshot()
                self.assertEqual(after_original_expiry["seq"], renewed["seq"] + 5)
                keys = [(event["source"], event["channel"], event["slot"])
                        for event in after_original_expiry["states"]]
                self.assertEqual(keys, original_keys)
                row = after_original_expiry["states"][keys.index(("dsh.agent", "agent.activity", "runtime"))]
                self.assertEqual((row["seq"], row["received_wall_ms"], row["last_seen_wall_ms"],
                                  row["duplicate_count"], row["expires_ms"]),
                                 (first["seq"], first["received_wall_ms"], self.base_ms + 10_000, 1,
                                  self.base_ms + 25_000))
                self.assertEqual(row["text"], "正在处理当前任务。")
                self.assertEqual(row["data"]["origin"], "runtime_watchdog")

                # Three more same-ms refreshes only change liveness fields; the
                # row stays visible, active, and at the same sorted position.
                for i in range(1, 4):
                    refreshed = store.append(watchdog_payload(f"watchdog-sorted-{i}", elapsed_ms=i * 1000))
                    self.assertTrue(refreshed["deduplicated"])
                    self.assertEqual(refreshed["last_seen_wall_ms"], self.base_ms + 20_000 + i - 1)
                final_snap = store.snapshot()
                final_keys = [(event["source"], event["channel"], event["slot"])
                              for event in final_snap["states"]]
                self.assertEqual(final_keys, original_keys)
                row = final_snap["states"][final_keys.index(("dsh.agent", "agent.activity", "runtime"))]
                self.assertEqual((row["seq"], row["received_wall_ms"], row["last_seen_wall_ms"],
                                  row["duplicate_count"], row["expires_ms"]),
                                 (first["seq"], first["received_wall_ms"], self.base_ms + 20_002, 4,
                                  self.base_ms + 20_002 + TTL_MS))
                self.assertEqual(len(final_snap["states"]), 6)
                self.assertEqual(final_snap["recent"], [])
            finally:
                store.close()

    def test_refresh_without_ttl_keeps_null_expiry(self):
        clock = {"ms": self.base_ms}
        with tempfile.TemporaryDirectory() as td, mock.patch.object(
                store_module, "time", fake_store_clock(clock)):
            store = PanelStore(Path(td) / "panel.sqlite3")
            try:
                first = store.append(watchdog_payload(ttl_ms=None))
                refreshed = store.append(watchdog_payload("watchdog-no-ttl-refresh", ttl_ms=None))
                self.assertTrue(refreshed["deduplicated"])
                self.assertEqual(refreshed["last_seen_wall_ms"], first["last_seen_wall_ms"] + 1)
                self.assertIsNone(refreshed["expires_wall_ms"])
                self.assertIsNone(refreshed["expires_ms"])
                self.assertIsNone(store.snapshot()["states"][0]["expires_ms"])
            finally:
                store.close()


class WatchdogRefreshHttpAndSseTests(unittest.TestCase):
    def setUp(self) -> None:
        self.td = tempfile.TemporaryDirectory()
        self.runtime = PanelRuntime(self.td.name, port=0)
        self.server = __import__("http.server").server.ThreadingHTTPServer(("127.0.0.1", 0),
                                                                             make_handler(self.runtime))
        self.runtime.server = self.server
        self.runtime.port = self.server.server_address[1]
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.url = f"http://127.0.0.1:{self.runtime.port}"
        self.token = read_token(self.td.name)
        self.base_ms = int(time.time()) * 1000

    def tearDown(self) -> None:
        self.runtime.stop_event.set()
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=2)
        self.runtime.store.close()
        self.td.cleanup()

    def _publish(self, payload: dict) -> dict:
        return request_json(self.url, self.token, "POST", "/api/v1/publish", payload)

    def _open_stream(self, query: str = "", *, timeout: float = 2.0):
        req = urllib.request.Request(self.url + "/api/v1/stream" + query,
                                     headers={"Authorization": "Bearer " + self.token})
        return urllib.request.urlopen(req, timeout=timeout)

    @staticmethod
    def _read_frame(resp) -> dict:
        event_name, event_id, data = None, None, None
        while True:
            raw = resp.readline()
            if not raw:
                raise EOFError("SSE stream ended before a complete frame")
            line = raw.decode("utf-8").rstrip("\r\n")
            if not line:
                if data is not None:
                    return {"event": event_name, "id": event_id, "data": json.loads(data)}
                continue
            if line.startswith("event: "):
                event_name = line[len("event: "):]
            elif line.startswith("id: "):
                event_id = line[len("id: "):]
            elif line.startswith("data: "):
                data = line[len("data: "):]

    def test_http_publish_snapshot_and_history_expose_refresh_fields(self):
        clock = {"ms": self.base_ms}
        with mock.patch.object(store_module, "time", fake_store_clock(clock)):
            first = self._publish(watchdog_payload())
            self.assertFalse(first["deduplicated"])
            payload = first["event"]
            seq, received, digest = payload["seq"], payload["received_wall_ms"], payload["content_hash"]
            self.assertEqual((payload["last_seen_wall_ms"], payload["duplicate_count"]),
                             (self.base_ms, 0))

            duplicates = [self._publish(watchdog_payload(f"http-refresh-{i}", elapsed_ms=i * 1000))
                          for i in range(1, 4)]
            last_seen = [result["event"]["last_seen_wall_ms"] for result in duplicates]
            self.assertEqual(last_seen, [self.base_ms + 1, self.base_ms + 2, self.base_ms + 3])
            self.assertEqual(len(set(last_seen)), 3)
            for i, result in enumerate(duplicates, start=1):
                with self.subTest(refresh=i):
                    self.assertTrue(result["ok"])
                    self.assertTrue(result["deduplicated"])
                    event = result["event"]
                    self.assertEqual((event["seq"], event["received_wall_ms"], event["content_hash"]),
                                     (seq, received, digest))
                    self.assertEqual((event["last_seen_wall_ms"], event["duplicate_count"]),
                                     (self.base_ms + i, i))
                    self.assertEqual(event["expires_wall_ms"], self.base_ms + TTL_MS + i)

            snap = request_json(self.url, self.token, "GET", "/api/v1/snapshot")
            self.assertEqual(snap["seq"], seq)
            row = next(e for e in snap["states"] if e["seq"] == seq)
            self.assertEqual((row["received_wall_ms"], row["last_seen_wall_ms"], row["duplicate_count"],
                              row["expires_ms"], row["content_hash"]),
                             (received, self.base_ms + 3, 3, self.base_ms + TTL_MS + 3, digest))
            self.assertEqual(row["data"]["origin"], "runtime_watchdog")

            history = request_json(self.url, self.token, "GET", "/api/v1/events?since_seq=0")
            self.assertEqual(history["last_seq"], seq)
            self.assertEqual(len(history["events"]), 1)
            row = history["events"][0]
            self.assertEqual((row["seq"], row["received_wall_ms"], row["last_seen_wall_ms"],
                              row["duplicate_count"], row["expires_ms"]),
                             (seq, received, self.base_ms + 3, 3, self.base_ms + TTL_MS + 3))
            self.assertEqual(request_json(self.url, "", "GET", "/health", auth=False)["max_seq"], seq)

    def test_sse_snapshot_and_cursor_replay_carry_refreshed_last_seen(self):
        clock = {"ms": self.base_ms}
        with mock.patch.object(store_module, "time", fake_store_clock(clock)):
            first = self._publish(watchdog_payload())["event"]
            seq, received, digest = first["seq"], first["received_wall_ms"], first["content_hash"]
            for i in range(1, 4):
                result = self._publish(watchdog_payload(f"sse-refresh-{i}", elapsed_ms=i * 1000))
                self.assertTrue(result["deduplicated"])

            with self._open_stream() as resp:
                frame = self._read_frame(resp)
                self.assertEqual(frame["event"], "snapshot")
                self.assertEqual(frame["data"]["seq"], seq)
                row = next(e for e in frame["data"]["states"] if e["seq"] == seq)
                self.assertEqual((row["seq"], row["received_wall_ms"], row["last_seen_wall_ms"],
                                  row["duplicate_count"], row["expires_ms"], row["content_hash"]),
                                 (seq, received, self.base_ms + 3, 3, self.base_ms + TTL_MS + 3, digest))

            with self._open_stream("?since_seq=0") as resp:
                frame = self._read_frame(resp)
                self.assertEqual(frame["event"], "update")
                self.assertEqual(frame["id"], str(seq))
                row = frame["data"]
                self.assertEqual((row["seq"], row["last_seen_wall_ms"], row["duplicate_count"]),
                                 (seq, self.base_ms + 3, 3))
                self.assertEqual(row["content_hash"], digest)

    def test_live_sse_keeps_seq_cursor_and_does_not_emit_dedupe_frames(self):
        clock = {"ms": self.base_ms}
        with mock.patch.object(store_module, "time", fake_store_clock(clock)):
            first = self._publish(watchdog_payload())["event"]
            seq = first["seq"]
            # The live stream is seq-cursor based. Dedupe keeps seq stable and,
            # per the existing SSE contract, writes no update frame for it.
            with self._open_stream("", timeout=0.3) as resp:
                snapshot = self._read_frame(resp)
                self.assertEqual(snapshot["event"], "snapshot")
                self.assertEqual(snapshot["data"]["states"][0]["last_seen_wall_ms"], self.base_ms)
                for i in range(1, 4):
                    result = self._publish(watchdog_payload(f"live-refresh-{i}", elapsed_ms=i * 1000))
                    self.assertTrue(result["deduplicated"])
                    self.assertEqual(result["event"]["last_seen_wall_ms"], self.base_ms + i)
                try:
                    while True:
                        raw = resp.readline()
                        if not raw:
                            break
                        line = raw.decode("utf-8").rstrip("\r\n")
                        if line.startswith(("id:", "event:", "data:")):
                            self.fail(f"unexpected live SSE frame after dedupe: {line!r}")
                        # Blank separators and keepalive comments are harmless.
                except (TimeoutError, OSError):
                    pass

            snap = request_json(self.url, self.token, "GET", "/api/v1/snapshot")
            self.assertEqual(snap["seq"], seq)
            row = next(e for e in snap["states"] if e["seq"] == seq)
            self.assertEqual((row["last_seen_wall_ms"], row["duplicate_count"]), (self.base_ms + 3, 3))
            with self._open_stream() as resp:
                row = next(e for e in self._read_frame(resp)["data"]["states"] if e["seq"] == seq)
                self.assertEqual((row["last_seen_wall_ms"], row["duplicate_count"]), (self.base_ms + 3, 3))


if __name__ == "__main__":
    unittest.main(verbosity=2)
