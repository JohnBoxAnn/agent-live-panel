"""Backend contract tests for multi-agent identity, registry and isolation.

All state lives in fresh temporary directories; every HTTP fixture binds an
independent loopback port (0). Nothing here touches the live panel service,
its database, its token, or calls live publish/heartbeat.
"""
from __future__ import annotations

import contextlib
import hashlib
import io
import json
import socket
import sqlite3
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from agent_live_panel.client import (
    PanelPublisher, PanelUnavailable, heartbeat_once, publish_once, read_token,
)
from agent_live_panel.protocol import (
    LEGACY_AGENT_ID, PROTOCOL, PanelConflictError, PanelProtocolError, event_content_hash,
    normalize_agent_name, validate_agent_filter, validate_event,
)
from agent_live_panel.render import channel_views_from_snapshot
from agent_live_panel.service import PRESENCE_TTL_MS, PanelRuntime, make_handler
from agent_live_panel.store import ONLINE_TTL_MS, PanelStore
import scripts.agent_panel as panel_cli


def legacy_digest(source="dsh.agent", channel="agent.activity", kind="state", slot="main",
                  title="", text="", data=None):
    """Independent pre-identity hash oracle (no agent_id field)."""
    payload = {"source": source, "channel": channel, "kind": kind, "slot": slot,
               "title": title, "text": text, "data": data or {}}
    canonical = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def ev(text="hello", **extra):
    base = {"source": "dsh.agent", "channel": "agent.activity", "kind": "state", "slot": "main",
            "title": "", "text": text, "data": {}}
    base.update(extra)
    return base


def http_json(url, token, method, path, payload=None, timeout=4.0):
    headers = {"Accept": "application/json"}
    if token is not None:
        headers["Authorization"] = "Bearer " + token
    data = None
    if payload is not None:
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        headers["Content-Type"] = "application/json; charset=utf-8"
    req = urllib.request.Request(url.rstrip("/") + path, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", "replace")
        exc.close()
        return exc.code, json.loads(body)


class LiveServer:
    """Isolated in-process service on an ephemeral loopback port."""

    def __init__(self, home=None):
        self._tmp = tempfile.TemporaryDirectory() if home is None else None
        self.home = Path(home) if home is not None else Path(self._tmp.name)
        self.runtime = PanelRuntime(self.home, port=0)
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(self.runtime))
        self.runtime.server = self.server
        self.runtime.port = self.server.server_address[1]
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.url = f"http://127.0.0.1:{self.runtime.port}"
        self.token = read_token(self.home)
        self._closed = False

    def close(self):
        if self._closed:
            return
        self._closed = True
        self.runtime.stop_event.set()
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=2)
        self.runtime.store.close()
        if self._tmp is not None:
            self._tmp.cleanup()

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()

    def post(self, path, payload, token=None):
        return http_json(self.url, self.token if token is None else token, "POST", path, payload)

    def get(self, path):
        return http_json(self.url, self.token, "GET", path)


class _LegacyStubHandler(BaseHTTPRequestHandler):
    """A pre-identity service: swallows unknown identity fields and filters."""

    def log_message(self, fmt, *args):
        return

    def _send(self, code, obj):
        body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        path = urllib.parse.urlsplit(self.path).path
        if path == "/health":
            return self._send(200, {"status": "ok", "service": "agent-live-panel", "version": "1.13.0",
                                    "protocol": PROTOCOL, "events": 0, "max_seq": 0})
        if path == "/api/v1/snapshot":
            return self._send(200, {"protocol": PROTOCOL, "server_time_wall_ms": int(time.time() * 1000),
                                    "seq": 0, "states": [], "recent": [], "sources": {}})
        return self._send(404, {"ok": False, "error": "not found"})

    def do_POST(self):
        path = urllib.parse.urlsplit(self.path).path
        length = int(self.headers.get("Content-Length", "0"))
        raw = self.rfile.read(length) if length else b"{}"
        obj = json.loads(raw.decode("utf-8"))
        if path == "/api/v1/publish":
            event = {"protocol": PROTOCOL, "source": obj.get("source"), "channel": obj.get("channel"),
                     "kind": obj.get("kind"), "slot": obj.get("slot"), "title": obj.get("title", ""),
                     "text": obj.get("text", ""), "data": obj.get("data", {}), "seq": 1,
                     "received_wall_ms": int(time.time() * 1000), "content_hash": "0" * 64}
            return self._send(201, {"ok": True, "deduplicated": False, "event": event})
        if path == "/api/v1/heartbeat":
            return self._send(200, {"ok": True, "source": obj.get("source"), "state": obj.get("state", "running"),
                                    "wall_ms": int(time.time() * 1000), "ttl_ms": 5000})
        return self._send(404, {"ok": False, "error": "not found"})


class LegacyStubServer:
    def __init__(self):
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), _LegacyStubHandler)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}"
        self.token = "legacy-token-0123456789abcdef"

    def close(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=2)

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()


class ProtocolIdentityTests(unittest.TestCase):
    def test_agent_id_normalization_and_reserved_rejections(self):
        base = ev("same")
        missing = validate_event(base)
        explicit_null = validate_event({**base, "agent_id": None})
        for event in (missing, explicit_null):
            self.assertEqual(event["agent_id"], LEGACY_AGENT_ID)
            self.assertIsNone(event["agent_name"])
            self.assertIsNone(event["parent_agent_id"])
            self.assertEqual(event["content_hash"], legacy_digest(text="same"))
        self.assertEqual(missing["content_hash"], explicit_null["content_hash"])
        for good in ("A", "0", "Agent.id:@+/=-_", "x" * 128, "a@b:c.d+e/f=g=h-i_j"):
            self.assertEqual(validate_event({**base, "agent_id": good})["agent_id"], good)
        bad_ids = ("@legacy", "", "   ", " bad", "bad ", "-bad", ".bad", "_bad", ":bad", "@Other",
                   "bad id", "bad\nid", "bad\tid", "x" * 129, 123, True, ["a"], {"a": 1}, "@")
        for bad in bad_ids:
            with self.subTest(bad=bad), self.assertRaises(PanelProtocolError):
                validate_event({**base, "agent_id": bad})

    def test_agent_name_is_display_only_trimmed_collapsed_and_bounded(self):
        self.assertEqual(normalize_agent_name("  Alpha \t  one\n two  "), "Alpha one two")
        self.assertIsNone(normalize_agent_name(None))
        self.assertIsNone(normalize_agent_name(""))
        self.assertIsNone(normalize_agent_name(" \t\n "))
        self.assertEqual(normalize_agent_name("名" * 120), "名" * 120)
        self.assertEqual(normalize_agent_name("  " + "x" * 120 + "  "), "x" * 120)
        for bad in ("x" * 121, 42, True, ["x"], {"x": 1}):
            with self.assertRaises(PanelProtocolError):
                normalize_agent_name(bad)
        event = validate_event(ev("named", agent_id="alice", agent_name="  Alice   A.  "))
        self.assertEqual((event["agent_id"], event["agent_name"], event["parent_agent_id"]),
                         ("alice", "Alice A.", None))
        unnamed = validate_event(ev("unnamed", agent_id="alice"))
        self.assertIsNone(unnamed["agent_name"])
        with self.assertRaises(PanelProtocolError):
            validate_event(ev("too long", agent_id="alice", agent_name="x" * 121))

    def test_parent_requires_explicit_nonlegacy_identity_and_rejects_self(self):
        event = validate_event(ev("child", agent_id="child", parent_agent_id="parent"))
        self.assertEqual(event["parent_agent_id"], "parent")
        for bad in (ev("x", parent_agent_id="parent"), ev("x", agent_id=None, parent_agent_id="parent"),
                    ev("x", agent_id="child", parent_agent_id="@legacy"),
                    ev("x", agent_id="child", parent_agent_id="bad parent"),
                    ev("x", agent_id="child", parent_agent_id=""),
                    ev("x", agent_id="child", parent_agent_id=7),
                    ev("x", agent_id="child", parent_agent_id="child")):
            with self.subTest(bad=bad), self.assertRaises(PanelProtocolError):
                validate_event(bad)
        self.assertIsNone(validate_event(ev("root", agent_id="child", parent_agent_id=None))["parent_agent_id"])
        self.assertIsNone(validate_event(ev("legacy", parent_agent_id=None))["parent_agent_id"])

    def test_derived_fields_are_not_accepted_and_unknown_fields_are_dropped(self):
        for field, value in (("root_agent_id", "fake"), ("depth", 0), ("children", []),
                             ("root_agent_id", None), ("depth", None), ("children", None)):
            with self.subTest(field=field), self.assertRaises(PanelProtocolError):
                validate_event(ev("x", agent_id="a", **{field: value}))
        event = validate_event(ev("x", agent_id="a", agent_name=" A ", parent_agent_id="p",
                                  future_field={"nested": True}, seq=999, content_hash="f" * 64,
                                  deduplicated=True, received_wall_ms=1))
        for absent in ("future_field", "seq", "deduplicated", "root_agent_id", "depth", "children"):
            self.assertNotIn(absent, event)
        self.assertNotEqual(event["received_wall_ms"], 1)  # server clock, not the client value
        self.assertNotEqual(event["content_hash"], "f" * 64)
        self.assertEqual(event["agent_name"], "A")
        self.assertNotIn("future_field", json.dumps(event, ensure_ascii=False))

    def test_content_hash_includes_nonlegacy_identity_but_ignores_name_and_parent(self):
        legacy = validate_event(ev("same"))
        self.assertEqual(legacy["content_hash"], legacy_digest(text="same"))
        self.assertEqual(event_content_hash({**legacy, "agent_id": "@legacy"}), legacy["content_hash"])
        self.assertEqual(event_content_hash(legacy), legacy["content_hash"])
        a = validate_event(ev("same", agent_id="alice", agent_name="Alice", parent_agent_id="root"))
        b = validate_event(ev("same", agent_id="bob", agent_name="Alice", parent_agent_id="root"))
        self.assertNotEqual(a["content_hash"], b["content_hash"])
        self.assertNotEqual(a["content_hash"], legacy["content_hash"])
        self.assertEqual(len(a["content_hash"]), 64)
        renamed = validate_event(ev("same", agent_id="alice", agent_name="Renamed", parent_agent_id="other"))
        self.assertEqual(a["content_hash"], renamed["content_hash"])
        self.assertEqual(a["content_hash"], event_content_hash(renamed))
        for patch in ({"text": "changed"}, {"channel": "agent.plan"}, {"slot": "runtime"},
                      {"kind": "message"}, {"title": "T"}, {"data": {"status": "completed"}}):
            changed = validate_event({**ev("same", agent_id="alice"), **patch})
            self.assertNotEqual(changed["content_hash"], a["content_hash"], patch)

    def test_read_side_filter_allows_reserved_legacy_but_rejects_bad_values(self):
        self.assertEqual(validate_agent_filter("@legacy"), "@legacy")
        self.assertEqual(validate_agent_filter("Agent.id:@+/=-_"), "Agent.id:@+/=-_")
        for bad in ("", " ", "@other", "@legacy ", "bad id", None, 12):
            with self.assertRaises(PanelProtocolError):
                validate_agent_filter(bad)


class StoreIdentityTests(unittest.TestCase):
    def setUp(self):
        self._td = tempfile.TemporaryDirectory()
        self.home = Path(self._td.name)

    def tearDown(self):
        self._td.cleanup()

    def test_same_text_different_agents_and_legacy_are_not_deduplicated(self):
        store = PanelStore(self.home / "events.sqlite3")
        try:
            a = store.append(ev("同一句话", agent_id="alice", agent_name="Alice", parent_agent_id="root"))
            b = store.append(ev("同一句话", agent_id="bob", agent_name="Bob"))
            legacy_a = store.append(ev("同一句话"))
            legacy_b = store.append(ev("同一句话", agent_id=None))
            self.assertEqual((a["deduplicated"], b["deduplicated"], legacy_a["deduplicated"], legacy_b["deduplicated"]),
                             (False, False, False, True))
            self.assertEqual([a["seq"], b["seq"], legacy_a["seq"]], [1, 2, 3])
            self.assertEqual(legacy_b["seq"], legacy_a["seq"])
            self.assertEqual(len({a["content_hash"], b["content_hash"], legacy_a["content_hash"]}), 3)
            self.assertEqual(legacy_a["content_hash"], legacy_digest(text="同一句话"))
            for left, right in ((a, b), (a, legacy_a), (b, legacy_a)):
                self.assertNotEqual(left["seq"], right["seq"])
            time.sleep(0.012)
            again = store.append(ev("同一句话", event_id="a-again", agent_id="alice",
                                    agent_name="Alice Renamed", parent_agent_id="root"))
            self.assertTrue(again["deduplicated"])
            self.assertEqual((again["seq"], again["received_wall_ms"], again["duplicate_count"]),
                             (a["seq"], a["received_wall_ms"], 1))
            self.assertGreater(again["last_seen_wall_ms"], a["last_seen_wall_ms"])
            self.assertEqual(again["agent_name"], "Alice Renamed")
            self.assertEqual(again["parent_agent_id"], "root")
            snap = store.snapshot()
            self.assertEqual([(e["agent_id"], e["text"]) for e in snap["states"]],
                             [("@legacy", "同一句话"), ("alice", "同一句话"), ("bob", "同一句话")])
            self.assertEqual(snap["states"][1]["agent_name"], "Alice Renamed")
            self.assertEqual(snap["states"][0]["agent_name"], None)
            self.assertEqual(snap["states"][0]["parent_agent_id"], None)
            self.assertEqual(len(store.events_since(0)), 3)
            self.assertEqual([e["agent_id"] for e in store.events_since(0)], ["alice", "bob", "@legacy"])
            self.assertEqual(store.counts()["active_states"], 3)
            self.assertNotIn("@legacy", [x["id"] for x in snap["agents"]])
            self.assertEqual([x["id"] for x in snap["agents"]], ["alice", "bob"])
        finally:
            store.close()

    def test_states_are_keyed_by_agent_and_expire_independently(self):
        store = PanelStore(self.home / "states.sqlite3")
        try:
            store.append(ev("A1", agent_id="A"))
            store.append(ev("B1", agent_id="B"))
            store.append(ev("L1"))
            snap = store.snapshot()
            self.assertEqual({e["agent_id"]: e["text"] for e in snap["states"]},
                             {"A": "A1", "B": "B1", "@legacy": "L1"})
            store.append(ev("B2", agent_id="B"))
            store.append(ev("L2"))
            snap = store.snapshot()
            self.assertEqual({e["agent_id"]: e["text"] for e in snap["states"]},
                             {"A": "A1", "B": "B2", "@legacy": "L2"})
            self.assertEqual(snap["sources"]["dsh.agent"]["count"], 5)
            self.assertEqual(snap["sources"]["dsh.agent"]["channels"], ["agent.activity"])
            self.assertEqual(store.counts()["active_states"], 3)
            store.append(ev("short", agent_id="shortlived", ttl_ms=30))
            time.sleep(0.06)
            snap = store.snapshot()
            self.assertNotIn("shortlived", {e["agent_id"] for e in snap["states"]})
            self.assertIn("shortlived", {x["id"] for x in snap["agents"]})
            self.assertFalse(next(x for x in snap["agents"] if x["id"] == "shortlived")["online"])
        finally:
            store.close()

    def test_parent_binds_once_conflicts_and_rejection_is_atomic(self):
        store = PanelStore(self.home / "registry.sqlite3", max_history=100)
        try:
            first = store.append(ev("work", agent_id="kid", agent_name="Kid", parent_agent_id="p1"))
            events_before = store.events_since(0)
            self.assertEqual(len(events_before), 1)
            seq_before = first["seq"]
            sequence_before = store._db.execute(
                "SELECT seq FROM sqlite_sequence WHERE name='events'").fetchone()[0]
            last_seen_before = first["last_seen_wall_ms"]

            conflict_base = ev("work", agent_id="kid", agent_name="Kid")
            conflicts = (
                {"parent_agent_id": "p2", "text": "new", "agent_name": "Hacker"},
                {"parent_agent_id": None, "text": "new", "agent_name": "Hacker"},
                {"agent_name": "Hacker", "text": "new"},
                {"parent_agent_id": "p2", "text": "work", "agent_name": "Hacker"},
                {"parent_agent_id": None, "text": "work", "agent_name": "Hacker"},
                {"text": "work", "agent_name": "Hacker"},
            )
            for patch in conflicts:
                with self.subTest(patch=patch), self.assertRaises(PanelConflictError):
                    store.append({**conflict_base, **patch})
                self.assertEqual(len(store.events_since(0)), 1)
                self.assertEqual(store.events_since(0)[0]["last_seen_wall_ms"], last_seen_before)
                self.assertEqual(store.events_since(0)[0]["duplicate_count"], 0)
                snap = store.snapshot()
                self.assertEqual(snap["seq"], seq_before)
                self.assertEqual(len(snap["states"]), 1)
                entry = next(x for x in snap["agents"] if x["id"] == "kid")
                self.assertEqual((entry["name"], entry["parent_agent_id"]), ("Kid", "p1"))
                current_sequence = store._db.execute(
                    "SELECT seq FROM sqlite_sequence WHERE name='events'").fetchone()[0]
                self.assertEqual(current_sequence, sequence_before)

            # The rejected duplicate did not consume or refresh dedupe state.
            accepted = store.append(ev("work", agent_id="kid", agent_name="Kid Two", parent_agent_id="p1"))
            self.assertTrue(accepted["deduplicated"])
            self.assertEqual(accepted["seq"], first["seq"])
            self.assertEqual(accepted["duplicate_count"], 1)
            self.assertGreater(accepted["last_seen_wall_ms"], last_seen_before)
            self.assertEqual(accepted["agent_name"], "Kid Two")
            entry = next(x for x in store.snapshot()["agents"] if x["id"] == "kid")
            self.assertEqual((entry["name"], entry["parent_agent_id"]), ("Kid Two", "p1"))

            # A root that first appeared without a parent may bind one later;
            # that binding is still first-bind-once and name/html hash is unchanged.
            root_event = store.append(ev("root work", agent_id="rootie"))
            self.assertIsNone(root_event["parent_agent_id"])
            rebound = store.append(ev("root work", agent_id="rootie", parent_agent_id="p1",
                                      agent_name="Rootie Child"))
            self.assertTrue(rebound["deduplicated"])
            self.assertEqual(rebound["seq"], root_event["seq"])
            self.assertEqual(rebound["content_hash"], root_event["content_hash"])
            self.assertEqual(rebound["parent_agent_id"], "p1")
            self.assertEqual(rebound["agent_name"], "Rootie Child")
            snap = store.snapshot()
            old_root_event = next(e for e in snap["states"] if e["seq"] == root_event["seq"])
            self.assertEqual(old_root_event["parent_agent_id"], "p1")
            self.assertEqual(old_root_event["agent_name"], "Rootie Child")
            with self.assertRaises(PanelConflictError):
                store.append(ev("root work", agent_id="rootie", parent_agent_id=None))
            with self.assertRaises(PanelConflictError):
                store.append(ev("root work", agent_id="rootie", parent_agent_id="p2"))
            # Root idempotence and same-parent idempotence.
            self.assertTrue(store.append(ev("root work", agent_id="rootie", parent_agent_id="p1"))["deduplicated"])
            self.assertTrue(store.append(ev("work", agent_id="kid", parent_agent_id="p1"))["deduplicated"])
        finally:
            store.close()

    def test_forward_refs_three_levels_tree_derivation_and_restart(self):
        path = self.home / "tree.sqlite3"
        store = PanelStore(path)
        try:
            child = store.append(ev("child", agent_id="child", agent_name="  Child   One ", parent_agent_id="parent"))
            self.assertEqual((child["agent_name"], child["parent_agent_id"]), ("Child One", "parent"))
            snap = store.snapshot()
            self.assertEqual([(x["id"], x["agent_id"], x["name"], x["parent_agent_id"], x["root_agent_id"],
                               x["depth"], x["children"]) for x in snap["agents"]],
                             [("child", "child", "Child One", "parent", "parent", 1, [])])
            event_in_snap = next(e for e in snap["states"] if e["seq"] == child["seq"])
            self.assertEqual((event_in_snap["agent_id"], event_in_snap["agent_name"],
                              event_in_snap["parent_agent_id"]), ("child", "Child One", "parent"))
            store.append(ev("grandchild", agent_id="grand", agent_name="Grand", parent_agent_id="child"))
            store.append(ev("parent", agent_id="parent", agent_name="Parent"))
            snap = store.snapshot()
            by_id = {x["id"]: x for x in snap["agents"]}
            self.assertEqual(list(by_id), ["child", "grand", "parent"])
            self.assertEqual((by_id["parent"]["root_agent_id"], by_id["parent"]["depth"], by_id["parent"]["children"]),
                             ("parent", 0, ["child"]))
            self.assertEqual((by_id["child"]["root_agent_id"], by_id["child"]["depth"], by_id["child"]["children"]),
                             ("parent", 1, ["grand"]))
            self.assertEqual((by_id["grand"]["root_agent_id"], by_id["grand"]["depth"], by_id["grand"]["children"]),
                             ("parent", 2, []))
            self.assertEqual(by_id["parent"]["parent_agent_id"], None)
            self.assertEqual(by_id["child"]["parent_agent_id"], "parent")
            self.assertEqual(by_id["grand"]["parent_agent_id"], "child")
            # Rename via a normal identity-bearing event; all snapshots use the current alias.
            store.append(ev("rename", agent_id="child", agent_name="Renamed  Kid", parent_agent_id="parent"))
            renamed = store.snapshot()
            self.assertEqual(next(x for x in renamed["agents"] if x["id"] == "child")["name"], "Renamed Kid")
            self.assertTrue(all(e["agent_name"] == "Renamed Kid"
                                for e in renamed["states"] + renamed["recent"] if e["agent_id"] == "child"))
            # Omitting the already-bound parent is a clear attempt, not an implicit keep.
            with self.assertRaises(PanelConflictError):
                store.append(ev("rename", agent_id="child", agent_name="No Parent"))
        finally:
            store.close()
        reopened = PanelStore(path)
        try:
            snap = reopened.snapshot()
            by_id = {x["id"]: x for x in snap["agents"]}
            self.assertEqual((by_id["child"]["name"], by_id["child"]["parent_agent_id"],
                              by_id["child"]["root_agent_id"], by_id["child"]["depth"], by_id["child"]["children"]),
                             ("Renamed Kid", "parent", "parent", 1, ["grand"]))
            self.assertEqual((by_id["grand"]["root_agent_id"], by_id["grand"]["depth"]), ("parent", 2))
            self.assertEqual(by_id["parent"]["children"], ["child"])
            self.assertTrue(reopened.append(ev("after restart", agent_id="child", parent_agent_id="parent"))["seq"] > 0)
            with self.assertRaises(PanelConflictError):
                reopened.append(ev("after restart", agent_id="child", parent_agent_id="other"))
            self.assertTrue(reopened.append(ev("after restart", agent_id="child", parent_agent_id="parent"))["deduplicated"])
        finally:
            reopened.close()

    def test_cycle_detection_direct_indirect_and_forward(self):
        store = PanelStore(self.home / "cycles.sqlite3")
        try:
            store.append(ev("A", agent_id="A"))
            store.append(ev("B", agent_id="B", parent_agent_id="A"))
            store.append(ev("C", agent_id="C", parent_agent_id="B"))
            before = store.events_since(0)
            count_before = store.counts()
            for agent_id, parent in (("A", "C"), ("A", "B"), ("B", "C")):
                with self.subTest(agent=agent_id, parent=parent), self.assertRaises(PanelConflictError):
                    store.append(ev(f"cycle {agent_id}->{parent}", agent_id=agent_id, parent_agent_id=parent,
                                    agent_name="Cyclic Name"))
                self.assertEqual(len(store.events_since(0)), len(before))
                self.assertEqual(store.counts(), count_before)
                snap = store.snapshot()
                entry = next(x for x in snap["agents"] if x["id"] == agent_id)
                self.assertEqual(entry["parent_agent_id"], {"A": None, "B": "A", "C": "B"}[agent_id])
                self.assertIsNone(entry["name"])
            # Direct self reference is a static validation error.
            with self.assertRaises(PanelProtocolError):
                store.append(ev("self", agent_id="A", parent_agent_id="A"))
            # Forward reference followed by the future parent claiming its child is a cycle.
            with self.assertRaises(PanelProtocolError):
                store.register_agent("self-only", parent_agent_id="self-only")
            store.append(ev("X", agent_id="X", parent_agent_id="F"))
            with self.assertRaises(PanelConflictError):
                store.append(ev("F", agent_id="F", parent_agent_id="X"))
            self.assertEqual({x["id"]: (x["parent_agent_id"], x["root_agent_id"], x["depth"])
                              for x in store.snapshot()["agents"]}["X"], ("F", "F", 1))
            self.assertNotIn("F", [x["id"] for x in store.snapshot()["agents"]])
            store.append(ev("F", agent_id="F"))
            by_id = {x["id"]: x for x in store.snapshot()["agents"]}
            self.assertEqual((by_id["F"]["root_agent_id"], by_id["F"]["depth"], by_id["F"]["children"]),
                             ("F", 0, ["X"]))
            self.assertEqual((by_id["X"]["root_agent_id"], by_id["X"]["depth"]), ("F", 1))
        finally:
            store.close()

    def test_registry_survives_ttl_pruning_and_restart(self):
        path = self.home / "durable.sqlite3"
        store = PanelStore(path, max_history=3, dedupe_window_ms=0)
        try:
            store.append(ev("root old", agent_id="root", agent_name="Root", ttl_ms=25))
            store.append(ev("kid old", agent_id="kid", agent_name="Kid", parent_agent_id="root", ttl_ms=25))
            time.sleep(0.05)
            self.assertEqual([e["agent_id"] for e in store.snapshot()["states"]], [])
            for i in range(5):
                store.append(ev(f"noise {i}", agent_id="other"))
            old_seqs = {e["seq"] for e in store.events_since(0)}
            self.assertNotIn("@legacy", {e["agent_id"] for e in store.events_since(0)})
            self.assertTrue(old_seqs)
            by_id = {x["id"]: x for x in store.snapshot()["agents"]}
            self.assertEqual((by_id["root"]["name"], by_id["root"]["depth"], by_id["root"]["children"]),
                             ("Root", 0, ["kid"]))
            self.assertEqual((by_id["kid"]["name"], by_id["kid"]["root_agent_id"], by_id["kid"]["depth"]),
                             ("Kid", "root", 1))
        finally:
            store.close()
        reopened = PanelStore(path, max_history=3)
        try:
            by_id = {x["id"]: x for x in reopened.snapshot()["agents"]}
            self.assertEqual((by_id["root"]["name"], by_id["root"]["children"]), ("Root", ["kid"]))
            self.assertEqual((by_id["kid"]["name"], by_id["kid"]["parent_agent_id"], by_id["kid"]["root_agent_id"],
                              by_id["kid"]["depth"]), ("Kid", "root", "root", 1))
            self.assertGreater(reopened.append(ev("kid new", agent_id="kid", parent_agent_id="root"))["seq"], 0)
            with self.assertRaises(PanelConflictError):
                reopened.append(ev("kid changed", agent_id="kid", parent_agent_id="other"))
            self.assertEqual(next(x for x in reopened.snapshot()["agents"] if x["id"] == "kid")["name"], "Kid")
        finally:
            reopened.close()

    def test_snapshot_and_events_filter_before_limit(self):
        store = PanelStore(self.home / "filters.sqlite3", snapshot_recent=2)
        try:
            a_old = store.append(ev("A old", agent_id="A", agent_name="Alpha", kind="message", source="dsh.alpha"))
            b1 = store.append(ev("B1", agent_id="B", kind="message", source="dsh.beta"))
            b2 = store.append(ev("B2", agent_id="B", kind="message", source="dsh.beta"))
            b3 = store.append(ev("B3", agent_id="B", kind="message", source="dsh.beta"))
            a_state = store.append(ev("A state", agent_id="A", agent_name="Alpha", source="dsh.alpha"))
            legacy = store.append(ev("legacy msg", kind="message", source="voice.stt"))
            global_snap = store.snapshot()
            self.assertEqual([e["text"] for e in global_snap["recent"]], ["B3", "legacy msg"])
            self.assertEqual({aid: [e["text"] for e in bucket]
                              for aid, bucket in global_snap["agent_recent"].items()},
                             {"@legacy": ["legacy msg"], "A": ["A old"], "B": ["B2", "B3"]})
            for aid, bucket in global_snap["agent_recent"].items():
                self.assertLessEqual(len(bucket), 2)
                self.assertTrue(all(e["agent_id"] == aid and e["kind"] != "state" for e in bucket))
                self.assertEqual([e["seq"] for e in bucket], sorted(e["seq"] for e in bucket))
            self.assertEqual([e["text"] for e in global_snap["states"]], ["A state"])
            self.assertEqual({e["agent_id"] for e in global_snap["states"] + global_snap["recent"]},
                             {"A", "B", LEGACY_AGENT_ID})
            self.assertEqual([x["id"] for x in global_snap["agents"]], ["A", "B"])
            self.assertEqual(set(global_snap["sources"]), {"dsh.alpha", "dsh.beta", "voice.stt"})
            for event in global_snap["states"] + global_snap["recent"]:
                for field in ("agent_id", "agent_name", "parent_agent_id"):
                    self.assertIn(field, event)

            snap_a = store.snapshot(agent_id="A")
            self.assertEqual([e["text"] for e in snap_a["recent"]], ["A old"])
            self.assertEqual(set(snap_a["agent_recent"]), {"A"})
            self.assertEqual([e["text"] for e in snap_a["agent_recent"]["A"]], ["A old"])
            self.assertEqual([e["text"] for e in snap_a["states"]], ["A state"])
            self.assertTrue(all(e["agent_id"] == "A" for e in snap_a["states"] + snap_a["recent"]))
            self.assertEqual([x["id"] for x in snap_a["agents"]], ["A"])
            self.assertEqual(set(snap_a["sources"]), {"dsh.alpha"})
            self.assertEqual(snap_a["seq"], global_snap["seq"])
            snap_b = store.snapshot("B")
            self.assertEqual([e["text"] for e in snap_b["recent"]], ["B2", "B3"])
            self.assertEqual({aid: [e["text"] for e in bucket]
                              for aid, bucket in snap_b["agent_recent"].items()}, {"B": ["B2", "B3"]})
            self.assertTrue(all(e["agent_id"] == "B" for e in snap_b["states"] + snap_b["recent"]))
            self.assertEqual([x["id"] for x in snap_b["agents"]], ["B"])
            snap_legacy = store.snapshot("@legacy")
            self.assertEqual([e["text"] for e in snap_legacy["recent"]], ["legacy msg"])
            self.assertEqual({aid: [e["text"] for e in bucket]
                              for aid, bucket in snap_legacy["agent_recent"].items()},
                             {"@legacy": ["legacy msg"]})
            self.assertEqual(snap_legacy["states"], [])
            self.assertEqual(snap_legacy["agents"], [])
            self.assertEqual(set(snap_legacy["sources"]), {"voice.stt"})
            empty = store.snapshot(agent_id="nobody")
            self.assertEqual((empty["states"], empty["recent"], empty["sources"], empty["agents"]), ([], [], {}, []))
            self.assertEqual(empty["agent_recent"], {})
            self.assertEqual(empty["seq"], global_snap["seq"])

            first_a = store.events_since(0, limit=1, agent_id="A")
            self.assertEqual([e["seq"] for e in first_a], [a_old["seq"]])
            next_a = store.events_since(a_old["seq"], limit=1, agent_id="A")
            self.assertEqual([e["seq"] for e in next_a], [a_state["seq"]])
            self.assertGreater(next_a[0]["seq"], b3["seq"])  # skips all B rows before limit
            self.assertEqual(store.events_since(a_state["seq"], limit=1, agent_id="A"), [])
            self.assertEqual([e["seq"] for e in store.events_since(0, limit=1)], [a_old["seq"]])
            self.assertEqual([e["seq"] for e in store.events_since(0, limit=10, agent_id="@legacy")], [legacy["seq"]])
            self.assertEqual([e["seq"] for e in store.events_since(b1["seq"], limit=10, agent_id="B")],
                             [b2["seq"], b3["seq"]])
            self.assertTrue(all(e["agent_id"] == "A" for e in store.events_since(0, limit=100, agent_id="A")))
            for bad in ("", " ", "@other", "bad id"):
                with self.assertRaises(PanelProtocolError):
                    store.snapshot(agent_id=bad)
                with self.assertRaises(PanelProtocolError):
                    store.events_since(0, agent_id=bad)
        finally:
            store.close()

    def test_global_snapshot_agent_recent_is_identity_fair_and_hydrates_renderer(self):
        path = self.home / "fair-snapshot.sqlite3"
        a_specs = (("A 计划确认范围", "agent.plan"),
                   ("A 进展正在验证", "agent.activity"),
                   ("A 结果已经完成", "agent.result"))
        a_texts = [text for text, _ in a_specs]
        # Exactly fill the default max_history (5000) after A's old reports and
        # the legacy report: the scan must cover the whole retained log, not a
        # fixed 2000-row tail in which only B survives.
        b_count = 4996
        store = PanelStore(path, max_history=5000, snapshot_recent=24, dedupe_window_ms=0)
        try:
            for text, channel in a_specs:
                store.append(ev(text, kind="event", agent_id="A", agent_name="Alpha",
                                channel=channel, data={"origin": "explicit_report"}))
            store.append(ev("legacy explicit report", kind="event", data={"origin": "explicit_report"}))
            last_b = None
            for i in range(b_count):
                last_b = store.append(ev(f"B report {i}", kind="message", agent_id="B", agent_name="Beta",
                                         data={"origin": "explicit_report"}))
            self.assertEqual((last_b["seq"], store.counts()["events"]), (5000, 5000))

            snap = store.snapshot()
            expected_tail = [f"B report {i}" for i in range(b_count - 24, b_count)]
            self.assertEqual([e["text"] for e in snap["recent"]], expected_tail)
            self.assertEqual([e["text"] for e in snap["agent_recent"]["A"]], a_texts)
            self.assertEqual([e["text"] for e in snap["agent_recent"]["B"]], expected_tail)
            self.assertEqual([e["text"] for e in snap["agent_recent"][LEGACY_AGENT_ID]],
                             ["legacy explicit report"])
            self.assertEqual(snap["states"], [])
            for aid, bucket in snap["agent_recent"].items():
                self.assertLessEqual(len(bucket), 24)
                self.assertTrue(all(e["agent_id"] == aid and e["kind"] != "state" for e in bucket))
                self.assertEqual([e["seq"] for e in bucket], sorted(e["seq"] for e in bucket))

            scoped_a = store.snapshot(agent_id="A")
            self.assertEqual(scoped_a["seq"], snap["seq"])
            self.assertEqual(set(scoped_a["agent_recent"]), {"A"})
            self.assertEqual([e["text"] for e in scoped_a["recent"]], a_texts)
            self.assertEqual([e["text"] for e in scoped_a["agent_recent"]["A"]], a_texts)
            scoped_legacy = store.snapshot(agent_id=LEGACY_AGENT_ID)
            self.assertEqual(set(scoped_legacy["agent_recent"]), {LEGACY_AGENT_ID})
            self.assertEqual([e["text"] for e in scoped_legacy["agent_recent"][LEGACY_AGENT_ID]],
                             ["legacy explicit report"])
        finally:
            store.close()

        # Restart/mode hydration reads only the global snapshot; the renderer
        # must still recover A's three reports from its additive bucket even
        # though none of them are in the legacy global recent window.
        reopened = PanelStore(path, max_history=5000, snapshot_recent=24)
        try:
            hydrated = reopened.snapshot()
            self.assertEqual([e["text"] for e in hydrated["recent"]], expected_tail)
            self.assertEqual([e["text"] for e in hydrated["agent_recent"]["A"]], a_texts)
            views = channel_views_from_snapshot(hydrated, now_wall_ms=hydrated["server_time_wall_ms"])
            self.assertEqual([m.text for m in views["A"].messages], a_texts)
            self.assertTrue(all(m.agent_id == "A" for m in views["A"].messages))
            self.assertEqual([m.text for m in views["B"].messages], expected_tail[-3:])
            self.assertEqual([m.text for m in views[LEGACY_AGENT_ID].messages], ["legacy explicit report"])
        finally:
            reopened.close()

    def test_snapshot_seq_is_durable_log_high_water_after_expiry(self):
        path = self.home / "highwater.sqlite3"
        store = PanelStore(path, dedupe_window_ms=0)
        try:
            expired = store.append(ev("expired report", kind="event", agent_id="A", ttl_ms=30))
            expired_seq = expired["seq"]
            time.sleep(0.06)
            snap = store.snapshot()
            self.assertEqual((snap["seq"], snap["states"], snap["recent"], snap["agent_recent"]),
                             (expired_seq, [], [], {}))
            self.assertEqual(store.snapshot(agent_id="A")["seq"], expired_seq)
            # Explicit since_seq history semantics remain unchanged: the log
            # still exposes the expired row to old pollers.
            self.assertEqual([(e["seq"], e["text"]) for e in store.events_since(0)],
                             [(expired_seq, "expired report")])
        finally:
            store.close()

        reopened = PanelStore(path, dedupe_window_ms=0)
        try:
            snap = reopened.snapshot()
            self.assertEqual((snap["seq"], snap["states"], snap["recent"], snap["agent_recent"]),
                             (expired_seq, [], [], {}))
            fresh = reopened.append(ev("fresh report", kind="event", agent_id="A"))
            self.assertGreater(fresh["seq"], expired_seq)
            snap = reopened.snapshot()
            self.assertEqual(snap["seq"], fresh["seq"])
            self.assertEqual([e["text"] for e in snap["recent"]], ["fresh report"])
            self.assertEqual([e["seq"] for e in reopened.events_since(expired_seq)], [fresh["seq"]])
        finally:
            reopened.close()

    def test_old_sqlite_schema_migrates_losslessly_and_keeps_legacy_dedupe(self):
        path = self.home / "old.sqlite3"
        old_schema = """
            CREATE TABLE events (
                seq INTEGER PRIMARY KEY AUTOINCREMENT,
                event_id TEXT UNIQUE NOT NULL,
                source TEXT NOT NULL, channel TEXT NOT NULL, kind TEXT NOT NULL, slot TEXT NOT NULL,
                title TEXT NOT NULL, text TEXT NOT NULL, data_json TEXT NOT NULL,
                visibility TEXT NOT NULL, priority TEXT NOT NULL, ttl_ms INTEGER,
                correlation_id TEXT, client_time_ms INTEGER, received_wall_ms INTEGER NOT NULL,
                expires_ms INTEGER, content_hash TEXT, last_seen_wall_ms INTEGER,
                duplicate_count INTEGER NOT NULL DEFAULT 0
            )
        """
        now_ms = int(time.time() * 1000)
        legacy_hash = legacy_digest(title="旧标题", text="legacy sentence", data={"x": 1})
        conn = sqlite3.connect(path)
        try:
            conn.execute(old_schema)
            conn.execute(
                "INSERT INTO events(event_id,source,channel,kind,slot,title,text,data_json,visibility,priority,ttl_ms,"
                "correlation_id,client_time_ms,received_wall_ms,expires_ms,content_hash,last_seen_wall_ms,duplicate_count) "
                "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                ("old-null-hash", "dsh.agent", "agent.activity", "event", "main", "旧标题", "旧事件",
                 json.dumps({"x": 1}, ensure_ascii=False), "public", "normal", None, "corr", 123, 1111, None,
                 None, None, 0))
            conn.execute(
                "INSERT INTO events(event_id,source,channel,kind,slot,title,text,data_json,visibility,priority,ttl_ms,"
                "correlation_id,client_time_ms,received_wall_ms,expires_ms,content_hash,last_seen_wall_ms,duplicate_count) "
                "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                ("old-hashed", "dsh.agent", "agent.activity", "state", "main", "旧标题", "legacy sentence",
                 json.dumps({"x": 1}, ensure_ascii=False), "public", "normal", None, None, None, 2000, None,
                 legacy_hash, now_ms - 500, 2))
            conn.commit()
            conn.row_factory = sqlite3.Row
            before = [dict(r) for r in conn.execute("SELECT * FROM events ORDER BY seq").fetchall()]
        finally:
            conn.close()

        store = PanelStore(path, dedupe_window_ms=30_000)
        try:
            columns = {r[1]: r for r in store._db.execute("PRAGMA table_info(events)").fetchall()}
            for name in ("agent_id", "agent_name", "parent_agent_id"):
                self.assertIn(name, columns)
            self.assertEqual(columns["agent_id"][3], 1)  # NOT NULL
            self.assertEqual(columns["agent_id"][4], "'@legacy'")
            tables = {r[0] for r in store._db.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
            self.assertIn("agents", tables)
            after = [dict(r) for r in store._db.execute("SELECT * FROM events ORDER BY seq").fetchall()]
            self.assertEqual([r["seq"] for r in after], [r["seq"] for r in before])
            for old, new in zip(before, after):
                for preserved in ("event_id", "source", "channel", "kind", "slot", "title", "text", "data_json",
                                  "visibility", "priority", "ttl_ms", "correlation_id", "client_time_ms",
                                  "received_wall_ms", "expires_ms", "duplicate_count"):
                    self.assertEqual(new[preserved], old[preserved], preserved)
                self.assertEqual(new["agent_id"], "@legacy")
                self.assertIsNone(new["agent_name"])
                self.assertIsNone(new["parent_agent_id"])
            self.assertEqual(after[0]["content_hash"],
                             legacy_digest(title="旧标题", text="旧事件", kind="event", data={"x": 1}))
            self.assertEqual(after[0]["last_seen_wall_ms"], 1111)
            self.assertEqual(after[1]["content_hash"], legacy_hash)
            self.assertEqual(after[0]["seq"], 1)
            self.assertEqual(after[1]["seq"], 2)

            snap = store.snapshot()
            self.assertEqual([(e["seq"], e["agent_id"], e["agent_name"], e["parent_agent_id"])
                              for e in snap["recent"]], [(1, "@legacy", None, None)])
            self.assertEqual([(e["seq"], e["agent_id"]) for e in snap["states"]], [(2, "@legacy")])
            self.assertEqual(snap["agents"], [])

            legacy_again = store.append(ev("legacy sentence", title="旧标题", data={"x": 1}))
            self.assertTrue(legacy_again["deduplicated"])
            self.assertEqual((legacy_again["seq"], legacy_again["received_wall_ms"], legacy_again["duplicate_count"]),
                             (2, 2000, 3))
            self.assertGreater(legacy_again["last_seen_wall_ms"], now_ms - 500)
            alice = store.append(ev("legacy sentence", title="旧标题", data={"x": 1}, agent_id="alice",
                                    agent_name="Alice"))
            self.assertFalse(alice["deduplicated"])
            self.assertGreater(alice["seq"], 2)
            self.assertEqual(alice["agent_id"], "alice")
            self.assertNotEqual(alice["content_hash"], legacy_hash)
            self.assertEqual(len(store.events_since(0)), 3)
            self.assertEqual([x["id"] for x in store.snapshot()["agents"]], ["alice"])
        finally:
            store.close()
        # Opening again is idempotent and preserves the migrated rows.
        store2 = PanelStore(path)
        try:
            rows = store2.events_since(0)
            self.assertEqual([(r["seq"], r["agent_id"]) for r in rows],
                             [(1, "@legacy"), (2, "@legacy"), (3, "alice")])
            self.assertEqual(rows[1]["duplicate_count"], 3)
            self.assertEqual(rows[1]["received_wall_ms"], 2000)
        finally:
            store2.close()


class HttpMultiAgentTests(unittest.TestCase):
    def setUp(self):
        self.live = LiveServer()
        self.url, self.token = self.live.url, self.live.token
        self.runtime = self.live.runtime

    def tearDown(self):
        self.live.close()

    def test_health_features_no_identity_leak_and_auth(self):
        status, health = http_json(self.url, None, "GET", "/health")
        self.assertEqual(status, 200)
        self.assertTrue(health["features"]["agent_identity"])
        self.assertTrue(health["features"]["agent_registry"])
        self.assertIn("stream", health["features"]["agent_filters"])
        self.assertEqual((health["status"], health["service"], health["protocol"]),
                         ("ok", "agent-live-panel", PROTOCOL))
        for key in ("events", "active_states", "max_seq", "version", "pid"):
            self.assertIn(key, health)
        status, first = self.live.post("/api/v1/publish", ev("health probe", agent_id="health-agent-xyz",
                                                              agent_name="Health Display Name"))
        self.assertEqual(status, 201)
        self.assertEqual(first["event"]["agent_id"], "health-agent-xyz")
        status, health = http_json(self.url, None, "GET", "/health")
        raw = json.dumps(health, ensure_ascii=False)
        self.assertNotIn("health-agent-xyz", raw)
        self.assertNotIn("Health Display Name", raw)
        self.assertNotIn("agents", health)
        self.assertEqual(health["events"], 1)
        self.assertEqual(health["max_seq"], first["event"]["seq"])
        status, unauthorized = http_json(self.url, None, "GET", "/api/v1/snapshot")
        self.assertEqual(status, 401)
        self.assertFalse(unauthorized["ok"])

    def test_publish_identity_echo_isolation_dedupe_and_validation(self):
        status, a = self.live.post("/api/v1/publish", ev("同一句话", event_id="a1", agent_id="alice",
                                                         agent_name="  Alpha   One ", parent_agent_id="root"))
        self.assertEqual(status, 201)
        self.assertFalse(a["deduplicated"])
        self.assertEqual((a["event"]["agent_id"], a["event"]["agent_name"], a["event"]["parent_agent_id"]),
                         ("alice", "Alpha One", "root"))
        status, b = self.live.post("/api/v1/publish", ev("同一句话", event_id="b1", agent_id="bob",
                                                         agent_name="Bob"))
        self.assertEqual(status, 201)
        self.assertGreater(b["event"]["seq"], a["event"]["seq"])
        self.assertNotEqual(a["event"]["content_hash"], b["event"]["content_hash"])
        time.sleep(0.012)
        status, again = self.live.post("/api/v1/publish", ev("同一句话", event_id="a2", agent_id="alice",
                                                             agent_name=" Alpha Renamed ", parent_agent_id="root"))
        self.assertEqual(status, 200)
        self.assertTrue(again["deduplicated"])
        self.assertEqual((again["event"]["seq"], again["event"]["received_wall_ms"]),
                         (a["event"]["seq"], a["event"]["received_wall_ms"]))
        self.assertEqual((again["event"]["agent_name"], again["event"]["parent_agent_id"]),
                         ("Alpha Renamed", "root"))
        self.assertEqual(again["event"]["duplicate_count"], 1)
        status, legacy = self.live.post("/api/v1/publish", ev("同一句话", event_id="l1"))
        self.assertEqual(status, 201)
        self.assertEqual((legacy["event"]["agent_id"], legacy["event"]["agent_name"],
                          legacy["event"]["parent_agent_id"]), ("@legacy", None, None))
        self.assertEqual(legacy["event"]["content_hash"], legacy_digest(text="同一句话"))
        self.assertGreater(legacy["event"]["seq"], b["event"]["seq"])
        status, legacy_same = self.live.post("/api/v1/publish", ev("同一句话", event_id="l2"))
        self.assertEqual(status, 200)
        self.assertTrue(legacy_same["deduplicated"])
        self.assertEqual(legacy_same["event"]["seq"], legacy["event"]["seq"])
        before = http_json(self.url, None, "GET", "/health")[1]

        rejects = [
            ev("bad", agent_id="@legacy"), ev("bad", agent_id=""), ev("bad", agent_id=" "),
            ev("bad", agent_id=" bad"), ev("bad", agent_id="bad id"), ev("bad", agent_id="bad\n"),
            ev("bad", agent_id=123), ev("bad", agent_id="alice", agent_name="x" * 121),
            ev("bad", agent_name="Alice", parent_agent_id="root"),
            ev("bad", agent_id="alice", parent_agent_id="@legacy"),
            ev("bad", agent_id="alice", parent_agent_id="bad parent"),
            ev("bad", agent_id="alice", parent_agent_id="alice"),
            ev("bad", agent_id="alice", parent_agent_id="root", root_agent_id="fake"),
            ev("bad", agent_id="alice", parent_agent_id="root", depth=0),
            ev("bad", agent_id="alice", parent_agent_id="root", children=[]),
            {**ev("bad", agent_id="alice", parent_agent_id="root"), "visibility": "private"},
        ]
        for payload in rejects:
            with self.subTest(payload={k: payload[k] for k in payload if k not in ("data", "text")}):
                status, body = self.live.post("/api/v1/publish", payload)
                self.assertEqual(status, 422, body)
                self.assertFalse(body["ok"])
        after_rejects = http_json(self.url, None, "GET", "/health")[1]
        self.assertEqual((after_rejects["events"], after_rejects["max_seq"]),
                         (before["events"], before["max_seq"]))

        # Unknown top-level fields are not whitelisted through.
        status, extra = self.live.post("/api/v1/publish", ev("extra field", agent_id="carol",
                                                             unknown_top="dropped", root_agent_id=None))
        self.assertEqual(status, 422)  # derived field, even null, is rejected
        status, extra = self.live.post("/api/v1/publish", ev("extra field", agent_id="carol",
                                                             unknown_top="dropped", future={"x": 1}))
        self.assertEqual(status, 201)
        self.assertEqual(extra["event"]["agent_id"], "carol")
        self.assertNotIn("unknown_top", extra["event"])
        self.assertNotIn("future", extra["event"])
        # Event id uniqueness remains and does not consume registry/event writes.
        status, dup1 = self.live.post("/api/v1/publish", ev("dup one", event_id="dup-id", agent_id="dave"))
        self.assertEqual(status, 201)
        status, dup2 = self.live.post("/api/v1/publish", ev("dup two", event_id="dup-id", agent_id="dave"))
        self.assertEqual(status, 422)
        self.assertEqual(self.live.get("/api/v1/snapshot")[1]["states"][-1]["text"], "dup one")

        snap = self.live.get("/api/v1/snapshot")[1]
        by_id = {x["id"]: x for x in snap["agents"]}
        self.assertEqual(set(by_id), {"alice", "bob", "carol", "dave"})
        self.assertEqual(by_id["alice"]["name"], "Alpha Renamed")
        self.assertEqual(by_id["alice"]["parent_agent_id"], "root")
        for field in ("id", "agent_id", "name", "parent_agent_id", "root_agent_id", "depth", "children",
                      "online", "presence", "last_wall_ms"):
            self.assertIn(field, by_id["alice"])
        self.assertEqual(by_id["alice"]["children"], [])
        self.assertEqual(by_id["alice"]["depth"], 1)
        self.assertEqual(by_id["alice"]["root_agent_id"], "root")
        state_texts = {(e["agent_id"], e["text"]) for e in snap["states"]}
        self.assertIn(("alice", "同一句话"), state_texts)
        self.assertIn(("bob", "同一句话"), state_texts)
        self.assertIn(("@legacy", "同一句话"), state_texts)
        self.assertEqual(next(e for e in snap["states"] if e["agent_id"] == "alice")["agent_name"],
                         "Alpha Renamed")
        self.assertEqual(snap["sources"]["dsh.agent"]["count"], 5)
        health = http_json(self.url, None, "GET", "/health")[1]
        self.assertEqual(health["events"], 5)
        self.assertEqual(health["active_states"], 5)

    def test_registry_409_cycles_forward_refs_ttl_and_restart(self):
        # This test owns its state directory so it can close and reopen the
        # service on the same temp database (the setUp fixture uses an ephemeral dir).
        self.live.close()
        with tempfile.TemporaryDirectory() as td:
            self.live = LiveServer(td)
            self.url, self.token, self.runtime = self.live.url, self.live.token, self.live.runtime
            status, child = self.live.post("/api/v1/publish", ev("child first", agent_id="child", agent_name="Child",
                                                                 parent_agent_id="P", ttl_ms=30))
            self.assertEqual(status, 201)
            snap = self.live.get("/api/v1/snapshot")[1]
            self.assertEqual([(x["id"], x["name"], x["parent_agent_id"], x["root_agent_id"], x["depth"], x["children"])
                              for x in snap["agents"]],
                             [("child", "Child", "P", "P", 1, [])])
            self.assertEqual(next(e for e in snap["states"] if e["seq"] == child["event"]["seq"])["parent_agent_id"], "P")
            status, middle = self.live.post("/api/v1/publish", ev("middle", agent_id="P", agent_name="Parent",
                                                                  parent_agent_id="R"))
            self.assertEqual(status, 201)
            status, root = self.live.post("/api/v1/publish", ev("root", agent_id="R", agent_name="Root"))
            self.assertEqual(status, 201)
            snap = self.live.get("/api/v1/snapshot")[1]
            by_id = {x["id"]: x for x in snap["agents"]}
            self.assertEqual((by_id["R"]["root_agent_id"], by_id["R"]["depth"], by_id["R"]["children"]),
                             ("R", 0, ["P"]))
            self.assertEqual((by_id["P"]["root_agent_id"], by_id["P"]["depth"], by_id["P"]["children"]),
                             ("R", 1, ["child"]))
            self.assertEqual((by_id["child"]["root_agent_id"], by_id["child"]["depth"], by_id["child"]["children"]),
                             ("R", 2, []))
            # TTL expiry removes the active state but never the relationship.
            time.sleep(0.06)
            snap = self.live.get("/api/v1/snapshot")[1]
            self.assertNotIn("child first", [e["text"] for e in snap["states"]])
            self.assertEqual((by_id := {x["id"]: x for x in snap["agents"]})["child"]["parent_agent_id"], "P")
            self.assertEqual(by_id["child"]["root_agent_id"], "R")
            health = http_json(self.url, None, "GET", "/health")[1]
            conflicts = [
                ev("reparent", agent_id="child", parent_agent_id="P2", agent_name="Hacker"),
                ev("clear", agent_id="child", parent_agent_id=None, agent_name="Hacker"),
                ev("omit", agent_id="child", agent_name="Hacker"),
                ev("cycle", agent_id="R", parent_agent_id="child"),
                ev("short cycle", agent_id="P", parent_agent_id="child"),
            ]
            for payload in conflicts:
                with self.subTest(payload=payload["text"]):
                    status, body = self.live.post("/api/v1/publish", payload)
                    self.assertEqual(status, 409, body)
                    self.assertFalse(body["ok"])
                    self.assertEqual(body.get("code"), "agent_parent_conflict")
            status, body = self.live.post("/api/v1/publish", ev("self", agent_id="R", parent_agent_id="R"))
            self.assertEqual(status, 422)
            after = http_json(self.url, None, "GET", "/health")[1]
            self.assertEqual((after["events"], after["max_seq"]), (health["events"], health["max_seq"]))
            snap_after = self.live.get("/api/v1/snapshot")[1]
            by_id = {x["id"]: x for x in snap_after["agents"]}
            self.assertEqual((by_id["child"]["name"], by_id["child"]["parent_agent_id"]), ("Child", "P"))
            self.assertEqual((by_id["R"]["name"], by_id["R"]["parent_agent_id"]), ("Root", None))
            self.assertEqual((by_id["P"]["name"], by_id["P"]["parent_agent_id"]), ("Parent", "R"))
            # Same-parent repeats stay idempotent.
            status, repeat = self.live.post("/api/v1/publish", ev("child repeat", agent_id="child",
                                                                  parent_agent_id="P"))
            self.assertEqual(status, 201)
            status, repeat_dedupe = self.live.post("/api/v1/publish", ev("child repeat", agent_id="child",
                                                                         parent_agent_id="P"))
            self.assertEqual(status, 200)
            self.assertTrue(repeat_dedupe["deduplicated"])
            self.assertEqual(repeat_dedupe["event"]["seq"], repeat["event"]["seq"])

            self.live.close()
            self.live = LiveServer(td)
            self.url, self.token, self.runtime = self.live.url, self.live.token, self.live.runtime
            snap = self.live.get("/api/v1/snapshot")[1]
            by_id = {x["id"]: x for x in snap["agents"]}
            self.assertEqual((by_id["child"]["parent_agent_id"], by_id["child"]["root_agent_id"],
                              by_id["child"]["depth"], by_id["R"]["children"], by_id["P"]["children"]),
                             ("P", "R", 2, ["P"], ["child"]))
            status, after_restart = self.live.post("/api/v1/publish", ev("after restart", agent_id="child",
                                                                         parent_agent_id="P"))
            self.assertEqual(status, 201)
            status, restart_conflict = self.live.post("/api/v1/publish", ev("changed after restart", agent_id="child",
                                                                            parent_agent_id="P2"))
            self.assertEqual(status, 409)
            self.assertFalse(restart_conflict["ok"])
            self.live.close()

    def test_snapshot_events_filters_before_limit_legacy_bucket_and_mode_events(self):
        self.runtime.store.snapshot_recent = 2
        status, a_old = self.live.post("/api/v1/publish", ev("A old", agent_id="A", agent_name="Alpha",
                                                             kind="message", source="dsh.alpha"))
        self.assertEqual(status, 201)
        for i in (1, 2, 3):
            status, _ = self.live.post("/api/v1/publish", ev(f"B{i}", agent_id="B", agent_name="Beta",
                                                             kind="message", source="dsh.beta"))
            self.assertEqual(status, 201)
        status, a_state = self.live.post("/api/v1/publish", ev("A state", agent_id="A", agent_name="Alpha",
                                                               source="dsh.alpha"))
        self.assertEqual(status, 201)
        status, legacy = self.live.post("/api/v1/publish", ev("legacy msg", kind="message", source="voice.stt"))
        self.assertEqual(status, 201)
        self.assertEqual(legacy["event"]["agent_id"], "@legacy")

        snap = self.live.get("/api/v1/snapshot")[1]
        self.assertEqual([e["text"] for e in snap["recent"]], ["B3", "legacy msg"])
        self.assertEqual({aid: [e["text"] for e in bucket]
                          for aid, bucket in snap["agent_recent"].items()},
                         {"@legacy": ["legacy msg"], "A": ["A old"], "B": ["B2", "B3"]})
        self.assertEqual([e["text"] for e in snap["states"]], ["A state"])
        self.assertEqual([x["id"] for x in snap["agents"]], ["A", "B"])
        self.assertEqual(set(snap["sources"]), {"dsh.alpha", "dsh.beta", "voice.stt"})
        for event in snap["states"] + snap["recent"]:
            for field in ("agent_id", "agent_name", "parent_agent_id"):
                self.assertIn(field, event)

        status, snap_a = self.live.get("/api/v1/snapshot?agent_id=A")
        self.assertEqual(status, 200)
        self.assertEqual(snap_a["agent_id"], "A")
        self.assertEqual(snap_a["seq"], snap["seq"])
        self.assertEqual([e["text"] for e in snap_a["recent"]], ["A old"])
        self.assertEqual({aid: [e["text"] for e in bucket]
                          for aid, bucket in snap_a["agent_recent"].items()}, {"A": ["A old"]})
        self.assertEqual([e["text"] for e in snap_a["states"]], ["A state"])
        self.assertTrue(all(e["agent_id"] == "A" and e["agent_name"] == "Alpha"
                            for e in snap_a["states"] + snap_a["recent"]))
        self.assertEqual([x["id"] for x in snap_a["agents"]], ["A"])
        self.assertEqual(set(snap_a["sources"]), {"dsh.alpha"})
        status, snap_b = self.live.get("/api/v1/snapshot?agent_id=B")
        self.assertEqual(status, 200)
        self.assertEqual([e["text"] for e in snap_b["recent"]], ["B2", "B3"])
        self.assertEqual({aid: [e["text"] for e in bucket]
                          for aid, bucket in snap_b["agent_recent"].items()}, {"B": ["B2", "B3"]})
        self.assertTrue(all(e["agent_id"] == "B" for e in snap_b["states"] + snap_b["recent"]))
        self.assertEqual([x["id"] for x in snap_b["agents"]], ["B"])
        self.assertEqual(set(snap_b["sources"]), {"dsh.beta"})
        status, snap_legacy = self.live.get("/api/v1/snapshot?agent_id=%40legacy")
        self.assertEqual(status, 200)
        self.assertEqual((snap_legacy["agent_id"], [e["text"] for e in snap_legacy["recent"]],
                          snap_legacy["states"], snap_legacy["agents"]),
                         ("@legacy", ["legacy msg"], [], []))
        self.assertEqual({aid: [e["text"] for e in bucket]
                          for aid, bucket in snap_legacy["agent_recent"].items()},
                         {"@legacy": ["legacy msg"]})
        self.assertEqual(set(snap_legacy["sources"]), {"voice.stt"})
        status, empty = self.live.get("/api/v1/snapshot?agent_id=nobody")
        self.assertEqual((status, empty["agent_id"], empty["states"], empty["recent"], empty["agents"]),
                         (200, "nobody", [], [], []))
        self.assertEqual(empty["agent_recent"], {})
        self.assertEqual(empty["seq"], snap["seq"])
        for bad in ("", " ", "@other", "bad id"):
            status, body = self.live.get("/api/v1/snapshot?" + urllib.parse.urlencode({"agent_id": bad}))
            self.assertEqual(status, 422, (bad, body))
        status, _ = self.live.get("/api/v1/snapshot?agent_id=A&agent_id=B")
        self.assertEqual(status, 422)

        status, page = self.live.get("/api/v1/events?since_seq=0&limit=1&agent_id=A")
        self.assertEqual(status, 200)
        self.assertEqual(page["agent_id"], "A")
        self.assertEqual([(e["seq"], e["text"], e["agent_id"]) for e in page["events"]],
                         [(a_old["event"]["seq"], "A old", "A")])
        self.assertEqual(page["last_seq"], a_old["event"]["seq"])
        status, page2 = self.live.get(
            f"/api/v1/events?since_seq={a_old['event']['seq']}&limit=1&agent_id=A")
        self.assertEqual([(e["seq"], e["text"]) for e in page2["events"]], [(a_state["event"]["seq"], "A state")])
        self.assertEqual(page2["last_seq"], a_state["event"]["seq"])
        self.assertEqual(page2["agent_id"], "A")
        status, page3 = self.live.get(
            f"/api/v1/events?since_seq={a_state['event']['seq']}&limit=1&agent_id=A")
        self.assertEqual((page3["events"], page3["last_seq"], page3["agent_id"]),
                         ([], a_state["event"]["seq"], "A"))
        status, global_page = self.live.get("/api/v1/events?since_seq=0&limit=2")
        self.assertEqual([e["text"] for e in global_page["events"]], ["A old", "B1"])
        self.assertEqual(global_page["last_seq"], global_page["events"][-1]["seq"])
        self.assertNotIn("agent_id", global_page)
        status, legacy_page = self.live.get("/api/v1/events?since_seq=0&agent_id=%40legacy")
        self.assertEqual([e["text"] for e in legacy_page["events"]], ["legacy msg"])
        self.assertEqual(legacy_page["agent_id"], "@legacy")
        for bad in ("", " ", "@other", "bad id"):
            status, body = self.live.get("/api/v1/events?" + urllib.parse.urlencode({"agent_id": bad}))
            self.assertEqual(status, 422, (bad, body))

        # Global mode events belong to the legacy bucket, never to a real agent.
        status, mode = self.live.post("/api/v1/mode/request",
                                      {"mode": "concise", "requester": "backend.test", "ttl_ms": 60_000})
        self.assertEqual(status, 200)
        self.assertEqual(mode["active_mode"], "concise")
        status, legacy_page = self.live.get("/api/v1/events?since_seq=0&agent_id=%40legacy")
        mode_events = [e for e in legacy_page["events"] if e["channel"] == "system.mode"]
        self.assertEqual(len(mode_events), 1)
        self.assertEqual((mode_events[0]["agent_id"], mode_events[0]["agent_name"],
                          mode_events[0]["parent_agent_id"]), ("@legacy", None, None))
        status, page_a = self.live.get("/api/v1/events?since_seq=0&agent_id=A")
        self.assertFalse(any(e["channel"] == "system.mode" for e in page_a["events"]))
        snap_a = self.live.get("/api/v1/snapshot?agent_id=A")[1]
        self.assertFalse(any(e["channel"] == "system.mode" for e in snap_a["states"] + snap_a["recent"]))
        self.assertEqual(list(snap_a["agent_recent"]), ["A"])
        self.assertEqual(snap_a["presentation"]["mode"], "concise")
        self.assertEqual(self.live.get("/api/v1/snapshot")[1]["presentation"]["mode"], "concise")
        self.assertNotIn("@legacy", [x["id"] for x in self.live.get("/api/v1/snapshot")[1]["agents"]])

    def test_heartbeat_presence_is_per_identity_and_source(self):
        hb = lambda **kw: self.live.post("/api/v1/heartbeat", {"source": "dsh.agent", **kw})
        status, a = hb(agent_id="A", agent_name=" Agent   A ", parent_agent_id="root")
        self.assertEqual(status, 200)
        self.assertEqual((a["ok"], a["source"], a["state"], a["agent_id"], a["agent_name"],
                          a["parent_agent_id"], a["ttl_ms"]),
                         (True, "dsh.agent", "running", "A", "Agent A", "root", PRESENCE_TTL_MS))
        self.assertIsInstance(a["wall_ms"], int)
        status, b = hb(agent_id="B", agent_name="Agent B")
        self.assertEqual(status, 200)
        status, c = hb(agent_id="C")
        self.assertEqual(status, 200)
        status, legacy_hb = hb(source="dsh.legacybeat", agent_id=None)
        self.assertEqual(status, 200)
        self.assertEqual((legacy_hb["agent_id"], legacy_hb["agent_name"], legacy_hb["parent_agent_id"]),
                         ("@legacy", None, None))
        health_before = http_json(self.url, None, "GET", "/health")[1]
        snap = self.live.get("/api/v1/snapshot")[1]
        by_id = {x["id"]: x for x in snap["agents"]}
        self.assertEqual(set(by_id), {"A", "B", "C"})
        self.assertNotIn("@legacy", by_id)
        for aid in ("A", "B", "C"):
            self.assertTrue(by_id[aid]["online"], aid)
            self.assertEqual(by_id[aid]["presence"], "running")
            self.assertIsInstance(by_id[aid]["last_wall_ms"], int)
        self.assertEqual((by_id["A"]["name"], by_id["A"]["parent_agent_id"], by_id["A"]["root_agent_id"],
                          by_id["A"]["depth"]), ("Agent A", "root", "root", 1))
        self.assertTrue(snap["sources"]["dsh.agent"]["online"])
        self.assertEqual(snap["sources"]["dsh.agent"]["presence"], "running")
        self.assertTrue(snap["sources"]["dsh.legacybeat"]["online"])
        self.assertEqual(snap["sources"]["dsh.legacybeat"]["presence"], "running")
        self.assertEqual(health_before["events"], 0)
        self.assertEqual(health_before["max_seq"], 0)

        # A idle cannot clear B (same source). A had no events, so it goes offline.
        status, idle_a = hb(agent_id="A", agent_name="Agent A", parent_agent_id="root", state="idle")
        self.assertEqual(status, 200)
        self.assertEqual((idle_a["agent_id"], idle_a["state"]), ("A", "idle"))
        snap = self.live.get("/api/v1/snapshot")[1]
        by_id = {x["id"]: x for x in snap["agents"]}
        self.assertFalse(by_id["A"]["online"])
        self.assertEqual(by_id["A"]["presence"], "offline")
        self.assertTrue(by_id["B"]["online"])
        self.assertEqual(by_id["B"]["presence"], "running")
        self.assertTrue(snap["sources"]["dsh.agent"]["online"])
        self.assertEqual(snap["sources"]["dsh.agent"]["presence"], "running")
        status, _ = hb(agent_id="C", state="idle")
        self.assertEqual(status, 200)
        self.assertFalse(next(x for x in self.live.get("/api/v1/snapshot")[1]["agents"] if x["id"] == "C")["online"])

        # A stale/expired heartbeat of B becomes offline; C's idle did not affect it.
        self.runtime._presence[("B", "dsh.agent")]["last_wall_ms"] -= PRESENCE_TTL_MS + 1000
        snap = self.live.get("/api/v1/snapshot")[1]
        by_id = {x["id"]: x for x in snap["agents"]}
        self.assertFalse(by_id["B"]["online"])
        self.assertEqual(by_id["B"]["presence"], "offline")
        self.assertFalse(snap["sources"]["dsh.agent"]["online"])
        self.assertEqual(snap["sources"]["dsh.agent"]["presence"], "offline")
        status, _ = hb(agent_id="B", agent_name="Agent B")
        self.assertEqual(status, 200)
        snap = self.live.get("/api/v1/snapshot")[1]
        self.assertTrue(next(x for x in snap["agents"] if x["id"] == "B")["online"])

        # Presence key includes source: idling one source does not clear another
        # running source of the same agent.
        status, _ = hb(source="dsh.agent2", agent_id="B", agent_name="Agent B")
        self.assertEqual(status, 200)
        status, _ = hb(source="dsh.agent", agent_id="B", agent_name="Agent B", state="idle")
        self.assertEqual(status, 200)
        snap = self.live.get("/api/v1/snapshot")[1]
        self.assertTrue(next(x for x in snap["agents"] if x["id"] == "B")["online"])
        self.assertTrue(snap["sources"]["dsh.agent2"]["online"])
        status, _ = hb(source="dsh.agent2", agent_id="B", agent_name="Agent B", state="idle")
        self.assertEqual(status, 200)
        snap = self.live.get("/api/v1/snapshot")[1]
        self.assertFalse(next(x for x in snap["agents"] if x["id"] == "B")["online"])
        # Legacy source idle removes only its legacy presence.
        status, _ = self.live.post("/api/v1/heartbeat", {"source": "dsh.legacybeat", "state": "idle"})
        self.assertEqual(status, 200)
        self.assertNotIn("dsh.legacybeat", self.live.get("/api/v1/snapshot")[1]["sources"])

        # Heartbeat identity binds once, renames, rejects conflicts and cycles
        # without changing presence/registry on rejected transactions.
        status, kid = hb(agent_id="kid", agent_name="Kid", parent_agent_id="p1")
        self.assertEqual(status, 200)
        status, conflict = hb(agent_id="kid", agent_name="Hacker", parent_agent_id="p2")
        self.assertEqual(status, 409)
        self.assertFalse(conflict["ok"])
        status, conflict_clear = hb(agent_id="kid", state="idle")
        self.assertEqual(status, 409)  # omitted parent on a bound child is a clear attempt
        snap = self.live.get("/api/v1/snapshot")[1]
        kid_entry = next(x for x in snap["agents"] if x["id"] == "kid")
        self.assertEqual((kid_entry["name"], kid_entry["parent_agent_id"], kid_entry["online"],
                          kid_entry["presence"], kid_entry["root_agent_id"], kid_entry["depth"]),
                         ("Kid", "p1", True, "running", "p1", 1))
        status, kid_idle = hb(agent_id="kid", agent_name="Kid", parent_agent_id="p1", state="idle")
        self.assertEqual(status, 200)
        self.assertFalse(next(x for x in self.live.get("/api/v1/snapshot")[1]["agents"] if x["id"] == "kid")["online"])
        # Forward cycle through heartbeat registration.
        status, _ = hb(agent_id="fchild", parent_agent_id="fparent")
        self.assertEqual(status, 200)
        status, cyc = hb(agent_id="fparent", parent_agent_id="fchild")
        self.assertEqual(status, 409)
        self.assertNotIn("fparent", [x["id"] for x in self.live.get("/api/v1/snapshot")[1]["agents"]])
        status, fparent = hb(agent_id="fparent")
        self.assertEqual(status, 200)
        by_id = {x["id"]: x for x in self.live.get("/api/v1/snapshot")[1]["agents"]}
        self.assertEqual((by_id["fparent"]["children"], by_id["fchild"]["root_agent_id"], by_id["fchild"]["depth"]),
                         (["fchild"], "fparent", 1))

        # Invalid heartbeats are 422 and never create agents/presence/events.
        before_snap = self.live.get("/api/v1/snapshot")[1]
        bad_payloads = [
            {"source": "dsh.agent", "agent_id": "@legacy"},
            {"source": "dsh.agent", "agent_id": ""},
            {"source": "dsh.agent", "agent_id": "bad id"},
            {"source": "dsh.agent", "parent_agent_id": "p1"},
            {"source": "dsh.agent", "agent_id": "kid2", "parent_agent_id": "kid2"},
            {"source": "dsh.agent", "agent_id": "kid2", "state": "sleeping"},
            {"source": "dsh.agent", "agent_id": "kid2", "root_agent_id": "fake"},
            {"source": "UPPER", "agent_id": "kid2"},
            ["not", "an", "object"],
        ]
        for payload in bad_payloads:
            with self.subTest(payload=payload):
                status, body = self.live.post("/api/v1/heartbeat", payload)
                self.assertEqual(status, 422, body)
        after_snap = self.live.get("/api/v1/snapshot")[1]
        self.assertEqual(after_snap["agents"], before_snap["agents"])
        health_after = http_json(self.url, None, "GET", "/health")[1]
        self.assertEqual((health_after["events"], health_after["max_seq"]), (0, 0))

    def test_filtered_sse_initial_snapshot_and_updates_do_not_leak_other_agents(self):
        status, a0 = self.live.post("/api/v1/publish", ev("A before", agent_id="A", kind="state"))
        self.assertEqual(status, 201)
        status, b0 = self.live.post("/api/v1/publish", ev("B before", agent_id="B", kind="state"))
        self.assertEqual(status, 201)
        for bad in ("", " ", "@other", "bad id"):
            status, body = self.live.get("/api/v1/stream?" + urllib.parse.urlencode({"agent_id": bad}))
            self.assertEqual(status, 422, (bad, body))
        req = urllib.request.Request(self.url + "/api/v1/stream?agent_id=A",
                                     headers={"Authorization": "Bearer " + self.token})
        with urllib.request.urlopen(req, timeout=5) as resp:
            first = resp.readline().decode("utf-8").strip()
            self.assertEqual(first, "event: snapshot")
            data = b""
            while not data.startswith(b"data: "):
                data = resp.readline()
            snap = json.loads(data[6:].decode("utf-8"))
            self.assertEqual(snap["agent_id"], "A")
            self.assertTrue(all(e["agent_id"] == "A" for e in snap["states"] + snap["recent"]))
            self.assertEqual([x["id"] for x in snap["agents"]], ["A"])
            self.assertEqual({e["text"] for e in snap["states"]}, {"A before"})
            # B is published first; a leaking stream would deliver B's update first.
            status, b_new = self.live.post("/api/v1/publish", ev("B secret update", agent_id="B", kind="message"))
            self.assertEqual(status, 201)
            status, a_new = self.live.post("/api/v1/publish", ev("A stream update", agent_id="A", kind="message"))
            self.assertEqual(status, 201)
            updates = []
            deadline = time.time() + 4.0
            while time.time() < deadline and not updates:
                line = resp.readline()
                if not line:
                    break
                if line.startswith(b"data: "):
                    updates.append(json.loads(line[6:].decode("utf-8")))
            self.assertEqual(len(updates), 1)
            self.assertEqual((updates[0]["text"], updates[0]["agent_id"], updates[0]["seq"]),
                             ("A stream update", "A", a_new["event"]["seq"]))
            self.assertNotIn("B secret update", json.dumps(updates, ensure_ascii=False))
        # since_seq resumes with the same no-leak filter.
        req2 = urllib.request.Request(
            self.url + f"/api/v1/stream?agent_id=A&since_seq={a_new['event']['seq']}",
            headers={"Authorization": "Bearer " + self.token})
        with urllib.request.urlopen(req2, timeout=5) as resp2:
            status, b_next = self.live.post("/api/v1/publish", ev("B again", agent_id="B", kind="message"))
            self.assertEqual(status, 201)
            status, a_next = self.live.post("/api/v1/publish", ev("A next", agent_id="A", kind="message"))
            self.assertEqual(status, 201)
            updates2 = []
            deadline = time.time() + 4.0
            while time.time() < deadline and not updates2:
                line = resp2.readline()
                if not line:
                    break
                if line.startswith(b"data: "):
                    updates2.append(json.loads(line[6:].decode("utf-8")))
            self.assertEqual([(e["text"], e["agent_id"]) for e in updates2], [("A next", "A")])

    def test_sse_initial_cursor_is_full_log_high_water_and_since_seq_still_replays(self):
        status, expired = self.live.post(
            "/api/v1/publish", ev("expired update", kind="event", agent_id="A", ttl_ms=30))
        self.assertEqual(status, 201)
        expired_seq = expired["event"]["seq"]
        time.sleep(0.06)
        snap = self.live.get("/api/v1/snapshot")[1]
        self.assertEqual((snap["seq"], snap["states"], snap["recent"], snap["agent_recent"]),
                         (expired_seq, [], [], {}))

        # A new stream without since_seq starts at the durable high-water mark
        # and therefore does not replay the expired historical row.
        req = urllib.request.Request(self.url + "/api/v1/stream",
                                     headers={"Authorization": "Bearer " + self.token})
        with urllib.request.urlopen(req, timeout=5) as resp:
            self.assertEqual(resp.readline().decode("utf-8").strip(), "event: snapshot")
            data = b""
            while not data.startswith(b"data: "):
                data = resp.readline()
            first_snap = json.loads(data[6:].decode("utf-8"))
            self.assertEqual(first_snap["seq"], expired_seq)
            self.assertEqual((first_snap["states"], first_snap["recent"], first_snap["agent_recent"]),
                             ([], [], {}))
            status, fresh = self.live.post("/api/v1/publish", ev("fresh update", kind="event", agent_id="A"))
            self.assertEqual(status, 201)
            updates = []
            deadline = time.time() + 4.0
            while time.time() < deadline and not updates:
                line = resp.readline()
                if not line:
                    break
                if line.startswith(b"data: "):
                    updates.append(json.loads(line[6:].decode("utf-8")))
            self.assertEqual([(e["seq"], e["text"]) for e in updates],
                             [(fresh["event"]["seq"], "fresh update")])

        # Explicit since_seq keeps the old history/replay semantics, including
        # rows that have already expired.
        req2 = urllib.request.Request(self.url + "/api/v1/stream?since_seq=0",
                                      headers={"Authorization": "Bearer " + self.token})
        with urllib.request.urlopen(req2, timeout=5) as resp2:
            replay = []
            deadline = time.time() + 4.0
            while time.time() < deadline and not replay:
                line = resp2.readline()
                if not line:
                    break
                if line.startswith(b"data: "):
                    replay.append(json.loads(line[6:].decode("utf-8")))
            self.assertEqual([(e["seq"], e["text"]) for e in replay],
                             [(expired_seq, "expired update")])

    def test_heartbeat_running_idle_register_and_presence_are_atomic(self):
        runtime = self.runtime
        original_register = runtime.store.register_agent
        running_entered = threading.Event()
        release_running = threading.Event()
        idle_entered = threading.Event()
        running_done = threading.Event()
        idle_done = threading.Event()
        snapshot_done = threading.Event()
        failures = []

        def gated_register(agent_id, **kwargs):
            thread_name = threading.current_thread().name
            if thread_name == "hb-running":
                running_entered.set()
                if not release_running.wait(5):
                    raise AssertionError("running heartbeat gate timed out")
            elif thread_name == "hb-idle":
                idle_entered.set()
            return original_register(agent_id, **kwargs)

        def heartbeat_worker(state, done):
            try:
                runtime.heartbeat("dsh.agent", state, agent_id="gateA", agent_name="Gate")
            except BaseException as exc:  # noqa: BLE001 - surfaced by assertion below
                failures.append(exc)
            finally:
                done.set()

        def snapshot_worker():
            try:
                runtime.snapshot()
            except BaseException as exc:  # noqa: BLE001 - surfaced by assertion below
                failures.append(exc)
            finally:
                snapshot_done.set()

        runtime.store.register_agent = gated_register
        running = threading.Thread(target=heartbeat_worker, args=("running", running_done), name="hb-running")
        idle = threading.Thread(target=heartbeat_worker, args=("idle", idle_done), name="hb-idle")
        snap_thread = threading.Thread(target=snapshot_worker, name="hb-snapshot")
        try:
            running.start()
            self.assertTrue(running_entered.wait(3), "running heartbeat did not enter registration")
            # snapshot() releases the store lock before it copies presence, so
            # it must not deadlock behind a heartbeat blocked in registration.
            snap_thread.start()
            idle.start()
            # On the buggy split-lock path idle completes while running is
            # paused between registration and presence. With one atomic
            # register+presence critical section idle cannot enter
            # registration until running leaves it.
            if idle_entered.wait(0.4):
                self.assertTrue(idle_done.wait(3), "idle heartbeat did not finish")
            release_running.set()
            self.assertTrue(running_done.wait(3), "running heartbeat did not finish")
            self.assertTrue(idle_done.wait(3), "idle heartbeat did not finish")
            snap_thread.join(3)
            self.assertTrue(snapshot_done.is_set(), "snapshot deadlocked with heartbeat")
        finally:
            release_running.set()
            runtime.store.register_agent = original_register
            for thread in (running, idle, snap_thread):
                if thread.is_alive():
                    thread.join(3)
        self.assertEqual(failures, [])
        entry = next(x for x in runtime.snapshot()["agents"] if x["id"] == "gateA")
        self.assertFalse(entry["online"])
        self.assertEqual(entry["presence"], "offline")
        self.assertNotIn(("gateA", "dsh.agent"), runtime._presence)


class ClientCliTests(unittest.TestCase):
    def test_client_helpers_echo_and_async_publisher_identity(self):
        with LiveServer() as live, tempfile.TemporaryDirectory() as td:
            a = publish_once(live.url, live.token, source="dsh.agent", channel="agent.activity",
                             text="client same", agent_id="clientA", agent_name="  Client   A ",
                             parent_agent_id="root")
            self.assertEqual((a["event"]["agent_id"], a["event"]["agent_name"], a["event"]["parent_agent_id"]),
                             ("clientA", "Client A", "root"))
            b = publish_once(live.url, live.token, source="dsh.agent", channel="agent.activity",
                             text="client same", agent_id="clientB")
            self.assertNotEqual(a["event"]["seq"], b["event"]["seq"])
            hb = heartbeat_once(live.url, live.token, source="dsh.agent", agent_id="clientA",
                                agent_name="Client A", parent_agent_id="root")
            self.assertEqual((hb["agent_id"], hb["agent_name"], hb["parent_agent_id"], hb["state"]),
                             ("clientA", "Client A", "root", "running"))
            publisher = PanelPublisher(live.url, live.token)
            self.assertTrue(publisher.publish(source="dsh.agent", channel="agent.activity", text="async same",
                                              agent_id="clientC", agent_name="Client C"))
            self.assertTrue(publisher.publish(source="dsh.agent", channel="agent.activity", text="async same",
                                              agent_id="clientD", agent_name="Client D"))
            publisher.close()
            self.assertEqual((publisher.stats["sent"], publisher.stats["errors"], publisher.stats["queued"]),
                             (2, 0, 2))
            snap = live.get("/api/v1/snapshot")[1]
            states = {(e["agent_id"], e["name"] if "name" in e else e["agent_name"], e["text"])
                      for e in snap["states"]}
            self.assertIn(("clientA", "Client A", "client same"), states)
            self.assertIn(("clientB", None, "client same"), states)
            self.assertIn(("clientC", "Client C", "async same"), states)
            self.assertIn(("clientD", "Client D", "async same"), states)
            self.assertTrue(next(x for x in snap["agents"] if x["id"] == "clientA")["online"])
            # Legacy client calls still work on the new service without echo checks.
            legacy = publish_once(live.url, live.token, source="dsh.agent", channel="agent.activity",
                                  text="legacy client")
            self.assertEqual(legacy["event"]["agent_id"], "@legacy")
            legacy_hb = heartbeat_once(live.url, live.token, source="dsh.legacyclient")
            self.assertEqual(legacy_hb["agent_id"], "@legacy")

    def test_old_service_cannot_turn_explicit_identity_into_success(self):
        with LegacyStubServer() as stub, tempfile.TemporaryDirectory() as td:
            home = Path(td)
            (home / "write_token.txt").write_text(stub.token + "\n", encoding="utf-8")
            with self.assertRaises(PanelUnavailable):
                publish_once(stub.url, stub.token, source="dsh.agent", channel="agent.activity",
                             text="x", agent_id="oldA", agent_name="Old A")
            with self.assertRaises(PanelUnavailable):
                publish_once(stub.url, stub.token, source="dsh.agent", channel="agent.activity",
                             text="x", agent_id="oldA", parent_agent_id="root")
            # Old legacy calls still succeed against the old service.
            legacy = publish_once(stub.url, stub.token, source="dsh.agent", channel="agent.activity", text="x")
            self.assertTrue(legacy["ok"])
            self.assertNotIn("agent_id", legacy["event"])
            with self.assertRaises(PanelUnavailable):
                heartbeat_once(stub.url, stub.token, source="dsh.agent", agent_id="oldA")
            self.assertTrue(heartbeat_once(stub.url, stub.token, source="dsh.agent")["ok"])
            publisher = PanelPublisher(stub.url, stub.token)
            self.assertTrue(publisher.publish(source="dsh.agent", channel="agent.activity", text="explicit",
                                              agent_id="oldA"))
            publisher.close()
            self.assertEqual((publisher.stats["sent"], publisher.stats["errors"], publisher.stats["queued"]),
                             (0, 1, 1))
            publisher2 = PanelPublisher(stub.url, stub.token)
            self.assertTrue(publisher2.publish(source="dsh.agent", channel="agent.activity", text="legacy"))
            publisher2.close()
            self.assertEqual((publisher2.stats["sent"], publisher2.stats["errors"]), (1, 0))

            def run_cli(argv):
                out, err = io.StringIO(), io.StringIO()
                with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                    rc = panel_cli.main(argv)
                return rc, out.getvalue(), err.getvalue()

            base = ["--home", str(home), "--url", stub.url]
            rc, out, err = run_cli(base + ["publish", "--source", "dsh.agent", "--channel", "agent.activity",
                                           "--text", "x", "--agent-id", "oldA"])
            self.assertEqual(rc, 2)
            self.assertIn("did not echo", err)
            rc, out, err = run_cli(base + ["snapshot", "--agent-id", "oldA"])
            self.assertEqual(rc, 2)
            self.assertIn("did not confirm", err)
            rc, out, err = run_cli(base + ["publish", "--source", "dsh.agent", "--channel", "agent.activity",
                                           "--text", "legacy cli"])
            self.assertEqual(rc, 0)
            self.assertTrue(json.loads(out)["ok"])

    def test_cli_additive_identity_parameters_and_filter_echo_checks(self):
        with LiveServer() as live:
            def run_cli(argv):
                out, err = io.StringIO(), io.StringIO()
                with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                    rc = panel_cli.main(argv)
                return rc, out.getvalue(), err.getvalue()

            base = ["--home", str(live.home), "--url", live.url]
            rc, out, err = run_cli(base + ["publish", "--source", "dsh.agent", "--channel", "agent.activity",
                                           "--title", "CLI", "--text", "cli one", "--agent-id", "cli.A",
                                           "--agent-name", "  CLI   Agent ", "--parent-agent-id", "cli.root"])
            self.assertEqual(rc, 0, err)
            result = json.loads(out)
            event = result["event"]
            self.assertEqual((event["agent_id"], event["agent_name"], event["parent_agent_id"]),
                             ("cli.A", "CLI Agent", "cli.root"))
            rc, out, err = run_cli(base + ["publish", "--source", "dsh.agent", "--channel", "agent.activity",
                                           "--text", "other", "--agent-id", "cli.B"])
            self.assertEqual(rc, 0, err)
            rc, out, err = run_cli(base + ["snapshot", "--agent-id", "cli.A"])
            self.assertEqual(rc, 0, err)
            snap = json.loads(out)
            self.assertEqual(snap["agent_id"], "cli.A")
            self.assertEqual([e["text"] for e in snap["states"]], ["cli one"])
            self.assertEqual([x["id"] for x in snap["agents"]], ["cli.A"])
            rc, out, err = run_cli(base + ["events", "--since-seq", "0", "--limit", "1", "--agent-id", "cli.A"])
            self.assertEqual(rc, 0, err)
            evs = json.loads(out)
            self.assertEqual((evs["agent_id"], len(evs["events"]), evs["events"][0]["text"]),
                             ("cli.A", 1, "cli one"))
            rc, out, err = run_cli(base + ["heartbeat", "--source", "dsh.agent", "--agent-id", "cli.A",
                                           "--agent-name", "CLI Agent", "--parent-agent-id", "cli.root"])
            self.assertEqual(rc, 0, err)
            hb = json.loads(out)
            self.assertEqual((hb["agent_id"], hb["agent_name"], hb["parent_agent_id"], hb["state"]),
                             ("cli.A", "CLI Agent", "cli.root", "running"))
            # A conflicting CLI heartbeat is a failure, not a silent success.
            rc, out, err = run_cli(base + ["heartbeat", "--source", "dsh.agent", "--agent-id", "cli.A",
                                           "--parent-agent-id", "cli.root2"])
            self.assertEqual(rc, 2)
            self.assertIn("409", err)
            # Unfiltered snapshot keeps the old global view.
            rc, out, err = run_cli(base + ["snapshot"])
            self.assertEqual(rc, 0, err)
            global_snap = json.loads(out)
            self.assertNotIn("agent_id", global_snap)
            self.assertEqual([x["id"] for x in global_snap["agents"]], ["cli.A", "cli.B"])

    def test_cli_stop_only_reports_already_stopped_for_connection_refused(self):
        def run_cli(argv):
            out, err = io.StringIO(), io.StringIO()
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                rc = panel_cli.main(argv)
            return rc, out.getvalue(), err.getvalue()

        with LiveServer() as live:
            (live.home / "write_token.txt").write_text("not-the-service-token\n", encoding="utf-8")
            rc, out, err = run_cli(["--home", str(live.home), "--url", live.url, "stop"])
            self.assertEqual(rc, 2, err)
            self.assertNotIn("already_stopped", out)
            self.assertIn("401", err)
            self.assertEqual(http_json(live.url, None, "GET", "/health")[0], 200,
                             "an auth failure must not be reported as a stopped service")

        with tempfile.TemporaryDirectory() as td:
            home = Path(td)
            (home / "write_token.txt").write_text("unused\n", encoding="utf-8")
            with socket.socket() as sock:
                sock.bind(("127.0.0.1", 0))
                port = sock.getsockname()[1]
            rc, out, err = run_cli(["--home", str(home), "--url", f"http://127.0.0.1:{port}", "stop"])
            self.assertEqual(rc, 0, err)
            self.assertTrue(json.loads(out)["already_stopped"])


class SessionContextTests(unittest.TestCase):
    def test_session_context_titles_revision_persistence_and_filters(self):
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "panel.sqlite3"
            store = PanelStore(path)
            try:
                store.register_agent("root-A", agent_name="lead", now_ms=1000)
                store.register_agent("root-B", agent_name="lead", now_ms=1000)
                first = store.sync_session_context({
                    "current_agent_id": "root-A",
                    "sessions": [
                        {"agent_id": "root-A", "title": "修复登录问题", "fallback_title": "AgentPanel"},
                        {"agent_id": "root-B", "title": "更新构建脚本"},
                        {"agent_id": "unrelated", "title": "不应创建空频道"},
                    ],
                }, now_ms=2000)
                self.assertEqual((first["current_agent_id"], first["revision"]), ("root-A", 1))
                snap = store.snapshot()
                self.assertEqual(snap["current_session"]["agent_id"], "root-A")
                self.assertEqual(snap["current_session"]["title"], "修复登录问题")
                self.assertEqual(snap["current_session"]["revision"], 1)
                self.assertNotIn("unrelated", [a["id"] for a in snap["agents"]])
                by_id = {a["id"]: a for a in snap["agents"]}
                self.assertEqual((by_id["root-A"]["title"], by_id["root-A"]["fallback_title"]),
                                 ("修复登录问题", "AgentPanel"))
                self.assertEqual(by_id["root-B"]["title"], "更新构建脚本")

                # Title-only edits update the display metadata but do not bump
                # the selection revision.
                same = store.sync_session_context({
                    "current_agent_id": "root-A",
                    "sessions": [
                        {"agent_id": "root-A", "title": "修复登录问题（新）"},
                        {"agent_id": "root-B", "title": "更新插件并重启"},
                    ],
                }, now_ms=3000)
                self.assertEqual(same["revision"], 1)
                by_id = {a["id"]: a for a in store.snapshot()["agents"]}
                self.assertEqual(by_id["root-A"]["title"], "修复登录问题（新）")
                # A missing fallback in a later poll must not erase the known
                # human fallback from the first DSH list.
                self.assertEqual(by_id["root-A"]["fallback_title"], "AgentPanel")
                self.assertEqual(by_id["root-B"]["title"], "更新插件并重启")

                switched = store.sync_session_context({"current_agent_id": "root-B", "sessions": []},
                                                        now_ms=4000)
                self.assertEqual((switched["current_agent_id"], switched["revision"]), ("root-B", 2))
                # A filtered snapshot never reveals a different current Agent.
                self.assertIsNone(store.snapshot("root-A")["current_session"])
                scoped_b = store.snapshot("root-B")
                self.assertEqual(scoped_b["current_session"]["agent_id"], "root-B")
                self.assertEqual([a["id"] for a in scoped_b["agents"]], ["root-B"])

                # An unknown current Session gets a real placeholder channel so
                # the renderer can follow it before its first report/title.
                placeholder = store.sync_session_context({
                    "current_agent_id": "root-new",
                    "sessions": [{"agent_id": "root-new", "fallback_title": "新会话"}],
                }, now_ms=5000)
                self.assertEqual(placeholder["revision"], 3)
                current = store.snapshot()["current_session"]
                self.assertEqual((current["agent_id"], current["title"], current["fallback_title"]),
                                 ("root-new", None, "新会话"))
                by_id = {a["id"]: a for a in store.snapshot()["agents"]}
                self.assertEqual(by_id["root-new"]["name"], "新会话")
            finally:
                store.close()

            reopened = PanelStore(path)
            try:
                current = reopened.snapshot()["current_session"]
                self.assertEqual((current["agent_id"], current["revision"]), ("root-new", 3))
                by_id = {a["id"]: a for a in reopened.snapshot()["agents"]}
                self.assertEqual(by_id["root-B"]["title"], "更新插件并重启")
                # A ready DSH list with no mainView selection explicitly
                # clears the stale current (revision advances). A legacy-style
                # null without view_ready stays a no-op; repeating the clear
                # does not advance the revision again.
                noop = reopened.sync_session_context({"current_agent_id": None, "sessions": []}, now_ms=6000)
                self.assertEqual((noop["current_agent_id"], noop["revision"]), ("root-new", 3))
                cleared = reopened.sync_session_context(
                    {"current_agent_id": None, "sessions": [], "view_ready": True}, now_ms=7000)
                self.assertEqual((cleared["current_agent_id"], cleared["revision"]), (None, 4))
                self.assertIsNone(reopened.snapshot()["current_session"])
                repeated = reopened.sync_session_context(
                    {"current_agent_id": None, "sessions": [], "view_ready": True}, now_ms=8000)
                self.assertEqual((repeated["current_agent_id"], repeated["revision"]), (None, 4))
                reselected = reopened.sync_session_context(
                    {"current_agent_id": "root-A", "sessions": [], "view_ready": True}, now_ms=9000)
                self.assertEqual((reselected["current_agent_id"], reselected["revision"]), ("root-A", 5))
                self.assertEqual(reopened.snapshot()["current_session"]["agent_id"], "root-A")
            finally:
                reopened.close()

    def test_session_context_http_validation_auth_and_parent_conflict_are_atomic(self):
        with LiveServer() as live:
            status, _ = live.post("/api/v1/publish", ev("根消息", agent_id="root-A", agent_name="lead",
                                                        channel="agent.activity", kind="event"))
            self.assertEqual(status, 201)
            visible = {"current_agent_id": "root-A", "sessions": [{"agent_id": "root-A", "title": "修复登录"}]}
            status, body = live.post("/api/v1/session-context", visible)
            self.assertEqual((status, body["revision"]), (200, 1))
            status, snap = live.get("/api/v1/snapshot")
            self.assertEqual(snap["agents"][0]["title"], "修复登录")
            self.assertEqual(snap["current_session"]["agent_id"], "root-A")

            # Regression: an unauthenticated request with a non-empty body must
            # still receive its 401 reliably. Closing before draining the body
            # used to reset the loopback connection intermittently.
            for _ in range(24):
                status, _ = http_json(live.url, None, "POST", "/api/v1/session-context", visible)
                self.assertEqual(status, 401)
            bad_payloads = [
                {"current_agent_id": "@legacy"},
                {"current_agent_id": "bad id"},
                {"sessions": "not-a-list"},
                {"sessions": [{"agent_id": "root-A"}, {"agent_id": "root-A"}]},
                {"sessions": [{"agent_id": "child", "parent_agent_id": "child"}]},
                {"sessions": [{"agent_id": f"root-{i}"} for i in range(401)]},
            ]
            for payload in bad_payloads:
                with self.subTest(payload=str(payload)[:80]):
                    status, _ = live.post("/api/v1/session-context", payload)
                    self.assertEqual(status, 422)
            self.assertEqual(live.get("/api/v1/snapshot")[1]["current_session"]["revision"], 1)

            # Bind child→root-A, then try rebinding via session metadata while
            # also changing an existing title earlier in the same batch.
            status, _ = live.post("/api/v1/publish", ev("子消息", agent_id="child", agent_name="子代理",
                                                        parent_agent_id="root-A",
                                                        channel="agent.activity", kind="event"))
            self.assertEqual(status, 201)
            conflict = {
                "current_agent_id": "child",
                "sessions": [
                    {"agent_id": "root-A", "title": "不应被提交的标题"},
                    {"agent_id": "child", "title": "子代理标题", "parent_agent_id": "root-B"},
                ],
            }
            status, body = live.post("/api/v1/session-context", conflict)
            self.assertEqual((status, body["code"]), (409, "agent_parent_conflict"))
            after = live.get("/api/v1/snapshot")[1]
            by_id = {a["id"]: a for a in after["agents"]}
            self.assertEqual(by_id["root-A"]["title"], "修复登录")
            self.assertIsNone(by_id["child"]["title"])
            self.assertEqual(after["current_session"]["revision"], 1)


if __name__ == "__main__":
    unittest.main(verbosity=2)
