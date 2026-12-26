"""Offline/in-process tests for the independent protocol-driven Agent Live Panel."""
from __future__ import annotations

import json
import os
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from pathlib import Path

# These legacy suites exercise the full optional-mode rendering retained for
# local builds. The public-profile regression below removes the flag explicitly.
os.environ["AGENT_PANEL_ENABLE_EXTRA_MODES"] = "1"

from PIL import ImageChops

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from agent_live_panel.client import PanelPublisher, PanelUnavailable, read_token, request_json
from agent_live_panel.protocol import PROTOCOL, PanelProtocolError, event_content_hash, validate_event
from agent_live_panel.render import (
    CONTROL_COLUMN_BOTTOM, CONTROL_COLUMN_BOTTOM_TOP, CONTROL_COLUMN_RIGHT, CONTROL_COLUMN_X,
    CONTROL_WINDOW_HEIGHT, CONTROL_WINDOW_WIDTH, FEED_CARD_SIDE_INSET, INK, SKY_BLUE, animation_frame,
    control_layout, hit_action, message_animation_ms, paragraph_schedule,
    format_relative_age, render_controls, render_panel, view_from_snapshot,
)
from agent_live_panel.interactive import (
    DOCK_PEEK_PX, DOCK_REVEAL_MS, DOCK_TRIGGER_PX, SHELL_COLLAPSE_MS, SHELL_EXPAND_MS, PanelUiModel,
)
from agent_live_panel.modes import EXTRA_MODES_ENV, available_modes
from agent_live_panel.service import PanelRuntime, make_handler
from agent_live_panel.store import PanelStore


class ProtocolTests(unittest.TestCase):
    def test_public_envelope_normalizes(self):
        e = validate_event({"source": "dsh.agent", "channel": "agent.activity", "title": "正在做", "text": "实机验证", "data": {"step": 3}})
        self.assertEqual((e["protocol"], e["kind"], e["visibility"], e["slot"]), (PROTOCOL, "event", "public", "main"))

    def test_private_or_hidden_content_rejected(self):
        for obj in (
            {"source": "dsh.agent", "channel": "agent.activity", "text": "x", "visibility": "private"},
            {"source": "dsh.agent", "channel": "agent.activity", "text": "x", "data": {"chain_of_thought": "secret"}},
            {"source": "dsh.agent", "channel": "agent.activity", "text": "x", "data": {"nested": [{"reasoning": "raw"}]}},
            {"source": "dsh.agent", "channel": "agent.activity", "text": "x", "data": {"api_key": "x"}},
        ):
            with self.assertRaises(PanelProtocolError):
                validate_event(obj)
        validate_event({"source": "deepseek.strategy", "channel": "game.strategy", "title": "公开意图", "text": "保持距离，先观察敌人起手"})

    def test_bad_shapes_and_limits_rejected(self):
        good = {"source": "voice.stt", "channel": "voice.transcript", "text": "你好"}
        for patch in ({"protocol": "other.v1"}, {"source": "UPPER"}, {"channel": "bad channel"},
                      {"kind": "hidden"}, {"ttl_ms": 5}, {"title": "x" * 200}, {"text": "x" * 2000},
                      {"priority": "urgent"}, {"data": {"x": object()}}, {"data": {"x": "y" * 40000}}):
            with self.assertRaises(PanelProtocolError):
                validate_event({**good, **patch})

    def test_content_hash_ignores_transport_and_volatile_time_but_detects_real_changes(self):
        base = {"event_id": "a1", "source": "dsh.agent", "channel": "agent.activity", "kind": "state",
                "slot": "main", "title": "", "text": "正在处理当前任务。", "client_time_ms": 111,
                "data": {"status": "in_progress", "origin": "runtime_watchdog", "elapsed_ms": 900,
                         "timestamp": "2026-12-19T13:00:00Z", "meta": {"age_ms": 900, "step": "edit"}}}
        other = {**base, "event_id": "b2", "client_time_ms": 999999, "priority": "high", "ttl_ms": 15000,
                 "data": {"origin": "runtime_watchdog", "status": "in_progress", "elapsed_ms": 16800,
                          "timestamp": "2026-12-19T13:00:08Z", "meta": {"step": "edit", "age_ms": 16800}}}
        a = validate_event(base, received_wall_ms=1000)
        b = validate_event(other, received_wall_ms=9999)
        self.assertEqual(a["content_hash"], b["content_hash"])
        self.assertEqual(len(a["content_hash"]), 64)
        self.assertEqual(event_content_hash(a), event_content_hash(b))
        for patch in ({"text": "文件已修改，开始测试。"}, {"title": "重要进展"},
                      {"data": {**base["data"], "status": "completed"}}, {"slot": "runtime"}, {"channel": "agent.plan"}):
            changed = validate_event({**base, **patch})
            self.assertNotEqual(changed["content_hash"], a["content_hash"], patch)


class StoreTests(unittest.TestCase):
    def test_state_replaces_events_append_expire_and_survive_reopen(self):
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "p.sqlite3"
            store = PanelStore(path)
            a = store.append({"source": "deepseek.tactics", "channel": "game.plan", "kind": "state", "title": "计划A", "text": "W200"})
            store.append({"source": "nitrogen.game", "channel": "game.action", "kind": "state", "text": "按住W"})
            store.append({"source": "dsh.agent", "channel": "agent.activity", "kind": "message", "text": "完成单元测试"})
            store.append({"source": "voice.stt", "channel": "voice.transcript", "kind": "state", "text": "短命", "ttl_ms": 25})
            s = store.snapshot()
            self.assertEqual(len([x for x in s["states"] if x["channel"] == "voice.transcript"]), 1)
            store.append({"source": "deepseek.tactics", "channel": "game.plan", "kind": "state", "title": "计划B", "text": "W400"})
            s = store.snapshot()
            plans = [x for x in s["states"] if x["channel"] == "game.plan"]
            self.assertEqual((len(plans), plans[0]["title"], plans[0]["seq"] > a["seq"]), (1, "计划B", True))
            self.assertEqual([x["text"] for x in s["recent"]], ["完成单元测试"])
            self.assertGreaterEqual(len(store.events_since(a["seq"])), 3)
            store.close()
            time.sleep(0.04)
            reopened = PanelStore(path)
            s2 = reopened.snapshot()
            self.assertEqual([x["title"] for x in s2["states"] if x["channel"] == "game.plan"], ["计划B"])
            self.assertFalse(any(x["channel"] == "voice.transcript" for x in s2["states"]))
            reopened.close()

    def test_recent_identical_content_is_deduplicated_without_new_seq_and_window_slides(self):
        with tempfile.TemporaryDirectory() as td:
            store = PanelStore(Path(td) / "dedupe.sqlite3", dedupe_window_ms=120)
            event = {"source": "dsh.agent", "channel": "agent.activity", "kind": "state", "slot": "runtime",
                     "title": "", "text": "正在处理当前任务。",
                     "data": {"status": "in_progress", "origin": "runtime_watchdog", "elapsed_ms": 100}}
            first = store.append({**event, "event_id": "same-a"})
            self.assertFalse(first["deduplicated"])
            time.sleep(0.035)
            second = store.append({**event, "event_id": "same-b", "client_time_ms": 123456,
                                   "data": {**event["data"], "elapsed_ms": 8500, "timestamp": "ignored"}})
            self.assertTrue(second["deduplicated"])
            self.assertEqual(second["seq"], first["seq"])
            self.assertEqual(second["received_wall_ms"], first["received_wall_ms"])
            self.assertGreater(second["last_seen_wall_ms"], first["received_wall_ms"])
            self.assertEqual(second["duplicate_count"], 1)
            snap = store.snapshot()
            self.assertEqual((snap["seq"], len(snap["states"])), (first["seq"], 1))
            self.assertEqual(snap["states"][0]["received_wall_ms"], first["received_wall_ms"])
            self.assertEqual(snap["states"][0]["duplicate_count"], 1)

            changed = store.append({**event, "event_id": "new-b", "text": "已定位问题，正在验证修复。"})
            self.assertFalse(changed["deduplicated"])
            self.assertGreater(changed["seq"], first["seq"])
            # Identical old content can match its still-recent row even after other content; the matched row's window slides.
            time.sleep(0.03)
            again = store.append({**event, "event_id": "same-c"})
            self.assertTrue(again["deduplicated"])
            self.assertEqual(again["seq"], first["seq"])
            self.assertEqual(again["duplicate_count"], 2)
            # After enough quiet time the sliding window expires; the same text is then a legitimate new occurrence.
            time.sleep(0.16)
            renewed = store.append({**event, "event_id": "same-d", "ttl_ms": 250})
            self.assertFalse(renewed["deduplicated"])
            self.assertGreater(renewed["seq"], changed["seq"])
            before_expiry = store.snapshot()["states"][0]
            time.sleep(0.04)
            touched = store.append({**event, "event_id": "same-e", "ttl_ms": 250})
            self.assertTrue(touched["deduplicated"])
            self.assertEqual(touched["seq"], renewed["seq"])
            self.assertGreater(touched["last_seen_wall_ms"], renewed["last_seen_wall_ms"])
            self.assertGreater(touched["expires_wall_ms"], renewed["expires_wall_ms"])
            self.assertEqual(before_expiry["ttl_ms"], 250)
            self.assertEqual(len(store.events_since(0)), 3)
            store.close()


class HttpAndRenderTests(unittest.TestCase):
    def setUp(self):
        self.td = tempfile.TemporaryDirectory()
        self.runtime = PanelRuntime(self.td.name, port=0)
        self.server = __import__("http.server").server.ThreadingHTTPServer(("127.0.0.1", 0), make_handler(self.runtime))
        self.runtime.server = self.server
        self.runtime.port = self.server.server_address[1]
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.url = f"http://127.0.0.1:{self.runtime.port}"
        self.token = read_token(self.td.name)

    def tearDown(self):
        self.runtime.stop_event.set()
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=2)
        self.runtime.store.close()
        self.td.cleanup()

    def test_health_public_auth_required_and_sse_initial_snapshot(self):
        h = request_json(self.url, "", "GET", "/health", auth=False)
        self.assertEqual((h["status"], h["service"], h["protocol"]), ("ok", "agent-live-panel", PROTOCOL))
        with self.assertRaises(Exception):
            request_json(self.url, "", "GET", "/api/v1/snapshot")
        publisher = PanelPublisher(self.url, self.token)
        publisher.publish(source="dsh.agent", channel="agent.activity", title="正在做", text="构建多源面板", priority="high")
        publisher.close()
        self.assertEqual((publisher.stats["sent"], publisher.stats["errors"]), (1, 0))
        snap = request_json(self.url, self.token, "GET", "/api/v1/snapshot")
        self.assertEqual(snap["states"][0]["text"], "构建多源面板")
        req = urllib.request.Request(self.url + "/api/v1/stream", headers={"Authorization": "Bearer " + self.token})
        with urllib.request.urlopen(req, timeout=2) as resp:
            first = resp.readline().decode()
            self.assertEqual(first.strip(), "event: snapshot")
            data_line = b""
            while not data_line.startswith(b"data: "):
                data_line = resp.readline()
            payload = json.loads(data_line[6:].decode())
            self.assertEqual(payload["states"][0]["channel"], "agent.activity")

    def test_authenticated_requests_reject_non_loopback_or_ambiguous_urls(self):
        original_open = urllib.request.urlopen

        def unexpected_network_call(*args, **kwargs):
            raise AssertionError("a rejected URL must not attempt a network request")

        urllib.request.urlopen = unexpected_network_call
        try:
            for url in (
                "http://panel.example",
                "https://127.0.0.1:32178",
                "http://127.0.0.1:32178/some/path",
                "http://user:password@127.0.0.1:32178",
                "http://127.0.0.1:32178/?x=1",
            ):
                with self.subTest(url=url), self.assertRaises(PanelUnavailable):
                    request_json(url, self.token, "GET", "/api/v1/snapshot")
        finally:
            urllib.request.urlopen = original_open
        # A trailing slash on an otherwise valid loopback base URL remains valid.
        self.assertEqual(request_json(self.url + "/", self.token, "GET", "/health")["status"], "ok")

    def test_snapshot_renders_data_driven_headerless_agent_feed(self):
        for src, channel, text in (
            ("nitrogen.game", "game.action", "Lumine镜头200ms + DeepSeek W按住"),
            ("deepseek.strategy", "game.strategy", "保持距离，观察敌人起手"),
            ("deepseek.tactics", "game.plan", "按住W并连续三次点击"),
            ("dsh.agent", "agent.activity", "正在做：运行实机验收"),
            ("dsh.agent", "agent.plan", "接下来：整理验收证据"),
        ):
            self.runtime.store.append({"source": src, "channel": channel, "kind": "state", "title": "", "text": text,
                                       "data": {"status": "in_progress", "origin": "explicit_report"} if src == "dsh.agent" else {}})
        snap = request_json(self.url, self.token, "GET", "/api/v1/snapshot")
        view = view_from_snapshot(snap)
        self.assertEqual(view.mode, "agent")
        # Two actual Agent messages roll in arrival order; no synthetic extra lane.
        self.assertEqual(len(view.messages), 2)
        self.assertEqual([m.label for m in view.messages], ["进展", "下一步"])
        self.assertEqual([m.text for m in view.messages], ["运行实机验收", "整理验收证据"])
        self.assertFalse(hasattr(view, "title"))
        self.assertFalse(hasattr(view, "footer"))
        self.assertFalse(any(m.source in {"nitrogen.game", "deepseek.strategy", "deepseek.tactics"} for m in view.messages))
        self.assertNotIn("语音", " ".join(m.label for m in view.messages))
        img = render_panel(view, width=1320, height=610, alpha=205)
        self.assertEqual((img.mode, img.size), ("RGBA", (1320, 610)))
        self.assertGreater(max(p[3] for p in img.getdata()), 100)
        self.assertTrue(any(p[3] == 0 for p in img.getdata()))
        out = ROOT / "results" / "agent_panel"
        out.mkdir(parents=True, exist_ok=True)
        img.save(out / "panel_render_test.png")

    def test_heartbeat_keeps_source_online_without_events_or_overwriting_message(self):
        publisher = PanelPublisher(self.url, self.token)
        publisher.publish(source="dsh.agent", channel="agent.activity", kind="state", title="短标题", text="正在逐步完善面板的信息流排版。")
        publisher.close()
        before = request_json(self.url, self.token, "GET", "/api/v1/snapshot")
        seq_before = before["seq"]
        hb = request_json(self.url, self.token, "POST", "/api/v1/heartbeat", {"source": "dsh.agent", "state": "running"})
        self.assertTrue(hb["ok"])
        snap = request_json(self.url, self.token, "GET", "/api/v1/snapshot")
        self.assertEqual(snap["seq"], seq_before)  # liveness is not a durable event
        self.assertTrue(snap["sources"]["dsh.agent"]["online"])
        self.assertEqual(snap["sources"]["dsh.agent"]["presence"], "running")
        self.assertEqual(snap["states"][0]["text"], "正在逐步完善面板的信息流排版。")
        request_json(self.url, self.token, "POST", "/api/v1/heartbeat", {"source": "dsh.testbeat"})
        self.assertTrue(request_json(self.url, self.token, "GET", "/api/v1/snapshot")["sources"]["dsh.testbeat"]["online"])
        self.runtime._presence["dsh.testbeat"]["last_wall_ms"] -= 6000
        stale = request_json(self.url, self.token, "GET", "/api/v1/snapshot")
        self.assertFalse(stale["sources"]["dsh.testbeat"]["online"])
        request_json(self.url, self.token, "POST", "/api/v1/heartbeat", {"source": "dsh.testbeat"})
        request_json(self.url, self.token, "POST", "/api/v1/heartbeat", {"source": "dsh.testbeat", "state": "idle"})
        idle = request_json(self.url, self.token, "GET", "/api/v1/snapshot")
        self.assertNotIn("dsh.testbeat", idle["sources"])
        self.assertEqual(len(request_json(self.url, self.token, "GET", "/api/v1/events?since_seq=0")["events"]), 1)

    def test_http_publish_reports_hash_dedup_and_does_not_advance_seq(self):
        event = {"source": "dsh.agent", "channel": "agent.activity", "kind": "state", "slot": "runtime",
                 "title": "", "text": "正在处理当前任务。", "ttl_ms": 8000,
                 "data": {"status": "in_progress", "origin": "runtime_watchdog"}}
        first = request_json(self.url, self.token, "POST", "/api/v1/publish", {**event, "event_id": "p1", "client_time_ms": 10})
        self.assertFalse(first["deduplicated"])
        seq = first["event"]["seq"]
        self.assertEqual(len(first["event"]["content_hash"]), 64)
        time.sleep(0.03)
        second = request_json(self.url, self.token, "POST", "/api/v1/publish",
                              {**event, "event_id": "p2", "client_time_ms": 999999,
                               "data": {**event["data"], "elapsed_ms": 8000, "timestamp": 123}})
        self.assertTrue(second["deduplicated"])
        self.assertEqual(second["event"]["seq"], seq)
        self.assertEqual(second["event"]["received_wall_ms"], first["event"]["received_wall_ms"])
        self.assertEqual(second["event"]["duplicate_count"], 1)
        health = request_json(self.url, "", "GET", "/health", auth=False)
        self.assertEqual(health["events"], 1)
        self.assertEqual(health["max_seq"], seq)
        self.assertEqual(len(request_json(self.url, self.token, "GET", "/api/v1/events?since_seq=0")["events"]), 1)
        newer = request_json(self.url, self.token, "POST", "/api/v1/publish", {**event, "event_id": "p3", "text": "正在验证内容去重。"})
        self.assertFalse(newer["deduplicated"])
        self.assertGreater(newer["event"]["seq"], seq)
        self.assertEqual(request_json(self.url, "", "GET", "/health", auth=False)["events"], 2)

    def test_mode_leases_request_release_latest_wins_default_agent_and_ttl(self):
        self.assertEqual(request_json(self.url, self.token, "GET", "/api/v1/mode")["mode"], "agent")
        r = request_json(self.url, self.token, "POST", "/api/v1/mode/request",
                         {"mode": "game", "requester": "game.runtime", "ttl_ms": 60000})
        self.assertEqual((r["active_mode"], r["mode"], r["ok"]), ("game", "game", True))
        r2 = request_json(self.url, self.token, "POST", "/api/v1/mode/request",
                          {"mode": "reasoning", "requester": "reasoning.viewer", "ttl_ms": 60000})
        self.assertEqual(r2["active_mode"], "reasoning")
        r3 = request_json(self.url, self.token, "POST", "/api/v1/mode/request",
                          {"mode": "concise", "requester": "game.runtime", "ttl_ms": 60000})
        state = request_json(self.url, self.token, "GET", "/api/v1/mode")
        self.assertEqual(state["mode"], "concise")
        self.assertEqual(len(state["leases"]), 2)
        fall = request_json(self.url, self.token, "POST", "/api/v1/mode/release", {"requester": "reasoning.viewer"})
        self.assertEqual((fall["active_mode"], fall["released"]), ("concise", 1))
        self.runtime._mode_leases[-1]["expires_wall_ms"] = int(time.time() * 1000) - 1
        self.assertEqual(self.runtime.presentation()["mode"], "agent")
        req = urllib.request.Request(self.url + "/api/v1/mode/request", method="POST",
                                     data=json.dumps({"mode": "turbo", "requester": "x1", "ttl_ms": 1000}).encode(),
                                     headers={"Authorization": "Bearer " + self.token, "Content-Type": "application/json"})
        with self.assertRaises(urllib.error.HTTPError) as cm:
            urllib.request.urlopen(req, timeout=2)
        self.assertEqual(cm.exception.code, 422)
        events = request_json(self.url, self.token, "GET", "/api/v1/events?since_seq=0")["events"]
        self.assertTrue(any(e["channel"] == "system.mode" and e["data"].get("event") == "request" for e in events))


class ModeRenderingAndShellTests(unittest.TestCase):
    def _snapshot(self, now_ms):
        def ev(seq, source, channel, title, text, ago_ms, **extra):
            data = dict(extra.get("data", {}))
            if source == "dsh.agent":
                data.setdefault("origin", "explicit_report")
            return {"seq": seq, "event_id": f"e{seq}", "source": source, "channel": channel, "kind": "state",
                    "slot": "main", "title": title, "text": text, "data": data,
                    "priority": extra.get("priority", "normal"), "received_wall_ms": now_ms - ago_ms}
        states = [
            ev(1, "nitrogen.game", "game.action", "游戏实况", "Lumine镜头200ms + DeepSeek W按住", 8000),
            ev(2, "deepseek.strategy", "game.strategy", "DeepSeek公开意图", "保持距离观察起手", 6500),
            ev(3, "deepseek.tactics", "game.plan", "战术计划", "W400ms + 三次LMB", 6000),
            ev(4, "dsh.agent", "agent.activity", "DSH Agent", "正在做：运行实机验收", 5000, data={"status": "in_progress"}),
            ev(5, "dsh.agent", "agent.plan", "公开计划", "接下来：整理证据并汇报", 4500),
            ev(6, "dsh.agent", "agent.rationale", "公开判断依据", "先确认物理连续性再汇报", 4000),
            ev(7, "voice.stt", "voice.transcript", "实时语音", "请继续测试面板模式", 1000),
            ev(8, "dsh.agent", "agent.result", "完成结果", "已完成：模式与面板升级。进度、计划与结果按到达顺序显示。", 100, data={"status": "completed"}),
        ]
        return {"seq": 8, "states": states, "recent": [],
                "sources": {s: {"online": True} for s in {e["source"] for e in states}}}

    @staticmethod
    def _labels(messages):
        return [m.label for m in messages]

    def test_five_modes_only_render_real_data_in_arrival_order(self):
        snap = self._snapshot(100_000)
        agent = view_from_snapshot(snap, now_wall_ms=100_000, mode_override="agent")
        # Three-slot arrival order: actual fresh voice sits between the real plan/result.
        self.assertEqual(self._labels(agent.messages), ["下一步", "语音", "已完成"])
        self.assertEqual([m.seq for m in agent.messages], [5, 7, 8])
        self.assertNotIn("已完成：", agent.messages[-1].text)  # label already says it; no duplicated prefix
        self.assertTrue(agent.messages[-1].text.startswith("模式与面板升级"))
        labels_a = " ".join(self._labels(agent.messages))
        text_a = " ".join(m.text for m in agent.messages)
        for absent in ("公开判断", "补充说明", "最近一次工作", "最近结果", "接下来", "等待", "预留"):
            self.assertNotIn(absent, labels_a + text_a)
        for hidden in ("Lumine镜头200ms", "保持距离观察起手", "W400ms + 三次LMB", "先确认物理连续性"):
            self.assertNotIn(hidden, text_a)

        reasoning = view_from_snapshot(snap, now_wall_ms=100_000, mode_override="reasoning")
        self.assertEqual(self._labels(reasoning.messages), ["公开意图", "战术计划", "语音"])
        joined_r = " ".join(m.text for m in reasoning.messages)
        for wanted in ("W400ms + 三次LMB", "请继续测试面板模式"):
            self.assertIn(wanted, joined_r)
        for hidden in ("先确认物理连续性", "整理证据并汇报", "运行实机验收"):
            self.assertNotIn(hidden, joined_r)

        # Compatibility aliases documented in the protocol are routed to the
        # same public strategy/tactics lanes as their primary channel names.
        def alias(seq, channel, text):
            return {"seq": seq, "event_id": f"alias-{seq}", "source": "external.producer",
                    "channel": channel, "kind": "state", "slot": "main", "title": "",
                    "text": text, "data": {}, "received_wall_ms": 99_990 + seq}

        alias_snap = {"seq": 3, "states": [
            alias(1, "strategy.intent", "Public intent."),
            alias(2, "game.tactics", "Public tactics."),
            alias(3, "game.control", "Public control."),
        ], "recent": [], "sources": {}}
        aliased_reasoning = view_from_snapshot(alias_snap, now_wall_ms=100_000, mode_override="reasoning")
        self.assertEqual([m.channel for m in aliased_reasoning.messages], ["strategy.intent", "game.tactics"])
        aliased_game = view_from_snapshot(alias_snap, now_wall_ms=100_000, mode_override="game")
        self.assertEqual([m.channel for m in aliased_game.messages], ["game.tactics", "game.control"])

        game = view_from_snapshot(snap, now_wall_ms=100_000, mode_override="game")
        self.assertEqual(len(game.messages), 3)
        self.assertTrue(all(m.channel.startswith("game.") for m in game.messages))
        self.assertEqual([m.seq for m in game.messages], [1, 2, 3])
        self.assertNotIn("请继续测试面板模式", " ".join(m.text for m in game.messages))
        self.assertNotIn("运行实机验收", " ".join(m.text for m in game.messages))

        concise = view_from_snapshot(snap, now_wall_ms=100_000, mode_override="concise")
        self.assertEqual(self._labels(concise.messages), ["已完成"])
        self.assertEqual([m.seq for m in concise.messages], [8])
        for msg in concise.messages:
            self.assertNotIn("agent.result", msg.label)
            self.assertNotIn("voice.transcript", msg.label)
            self.assertNotIn("公开判断", msg.text)

        debug = view_from_snapshot(snap, now_wall_ms=100_000, mode_override="debug")
        self.assertEqual(len(debug.messages), 8)
        self.assertEqual([m.seq for m in debug.messages], list(range(1, 9)))
        self.assertTrue(debug.messages[3].label.startswith("dsh.agent · agent.activity"))
        self.assertIn("DEBUG", debug.status)
        for m in ("agent", "reasoning", "game", "concise"):
            v = view_from_snapshot(snap, now_wall_ms=100_000, mode_override=m)
            self.assertFalse(hasattr(v, "title") or hasattr(v, "footer"))
            img = render_panel(v, width=1320, height=610, alpha=205)
            self.assertEqual(img.size, (1320, 610))
        render_panel(debug, width=1320, height=610, alpha=205).save(ROOT / "results" / "agent_panel" / "panel_debug_render_test.png")
        # Debug is a diagnostic view: its source/channel label must not be
        # silently clipped. Check the actual fit_text budget used at 1080px.
        from unittest import mock
        from PIL import Image, ImageDraw
        import agent_live_panel.render as render_mod
        seen_labels = []
        real_fit_text = render_mod.fit_text

        def tracked_fit_text(draw, text, font, max_width):
            seen_labels.append((text, max_width))
            return real_fit_text(draw, text, font, max_width)

        with mock.patch.object(render_mod, "fit_text", side_effect=tracked_fit_text):
            render_panel(debug, width=1080, height=640)
        expected_labels = {f"{int(m.seq)} · {m.label}" for m in debug.messages}
        budgets = {text: max_width for text, max_width in seen_labels if text in expected_labels}
        measure = ImageDraw.Draw(Image.new("RGBA", (1, 1)))
        label_font = render_mod.load_font("msyhbd.ttc", 15)
        for label in expected_labels:
            self.assertIn(label, budgets)
            self.assertGreaterEqual(budgets[label], measure.textlength(label, font=label_font), label)

    def test_debug_mode_uses_transparent_glass_cards_and_richer_metadata(self):
        from unittest import mock
        from PIL import ImageDraw
        import agent_live_panel.render as render_mod

        snap = self._snapshot(100_000)
        snap["states"][3]["data"]["origin"] = "runtime_watchdog"
        long_text = "甲" * 240 + "重要尾标记"
        snap["states"].append({
            "seq": 9, "event_id": "e9", "source": "dsh.agent", "channel": "agent.activity",
            "kind": "state", "slot": "main", "title": "", "text": long_text,
            "data": {"status": "in_progress", "origin": "explicit_report"},
            "priority": "normal", "received_wall_ms": 99_900,
            "agent_id": "agent-test-0001", "agent_name": "测试 Agent",
        })
        snap["seq"] = 9
        debug = view_from_snapshot(snap, now_wall_ms=100_000, mode_override="debug")
        self.assertEqual([m.seq for m in debug.messages], list(range(1, 10)))
        self.assertEqual(debug.messages[-1].text, long_text)
        layout = render_mod._debug_layout(debug, 1080, 640)
        self.assertEqual(len(layout.cards), 9)
        for index, card in enumerate(layout.cards):
            self.assertEqual(card.message.seq, index + 1)
            self.assertLessEqual(card.bottom, 640)
            if index:
                self.assertGreater(card.top, layout.cards[index - 1].bottom)
            self.assertGreaterEqual(len(card.lines), 1)
        self.assertEqual("".join(layout.cards[-1].lines), long_text)
        self.assertTrue(all(card.hidden_chars == 0 for card in layout.cards))

        img = render_panel(debug, width=1080, height=640)
        for point in ((5, 5), (1074, 5), (5, 634), (1074, 634)):
            self.assertEqual(img.getpixel(point)[3], 0)
        self.assertGreater(img.getpixel((50, layout.cards[0].top + 10))[3], 0)
        self.assertEqual(img.getpixel((110, layout.cards[0].bottom + 1))[3], 0)

        seen = []
        original = ImageDraw.ImageDraw.text

        def record_text(self, xy, text, *args, **kwargs):
            seen.append(str(text))
            return original(self, xy, text, *args, **kwargs)

        with mock.patch.object(ImageDraw.ImageDraw, "text", record_text):
            render_panel(debug, width=1080, height=640)
        joined = "\n".join(seen)
        for wanted in ("in_progress", "completed", "自动心跳", "测试 Agent", "重要尾标记"):
            self.assertIn(wanted, joined)
        clock = time.strftime("%H:%M:%S", time.localtime(99_900 / 1000))
        self.assertTrue(any(clock in text for text in seen))
        self.assertIn("1 · nitrogen.game · game.action", seen)

        wrapped_text = (
            "现状确认：debug 用整窗炭黑蓝边背景，其他模式用独立半透明卡片；"
            "9 条记录各只显示一行，状态、来源和时间等信息被挤掉。等 Codex 方案后实现卡片化与换行。"
        )
        wrapped = render_mod._wrap_debug_text(
            wrapped_text, render_mod.load_font("msyh.ttc", 18),
            1320 - render_mod._DEBUG_TEXT_X - render_mod._DEBUG_TEXT_RIGHT,
        )
        self.assertTrue(any("等 Codex 方案" in line for line in wrapped))
        self.assertFalse(any(line and line[0] in "，。！？；：、）】》」』,.!?;:%)]}" for line in wrapped))
        self.assertEqual("".join(wrapped).replace(" ", ""), wrapped_text.replace(" ", ""))

        from dataclasses import replace
        huge = replace(debug.messages[-1], status="阻塞阻塞" * 20,
                       origin="外部来源\n额外行" + "长" * 80)
        huge_view = replace(debug, messages=debug.messages[:-1] + (huge,))
        boxes = []

        def record_box(self, xy, text, *args, **kwargs):
            font = kwargs.get("font")
            anchor = kwargs.get("anchor", "la")
            width = font.getlength(str(text))
            left = xy[0] - width if anchor.startswith("r") else xy[0]
            right = xy[0] if anchor.startswith("r") else xy[0] + width
            boxes.append((left, right, str(text)))
            return original(self, xy, text, *args, **kwargs)

        with mock.patch.object(ImageDraw.ImageDraw, "text", record_box):
            render_panel(huge_view, width=1080, height=640)
        self.assertTrue(boxes)
        self.assertGreaterEqual(min(box[0] for box in boxes), 73.5)
        self.assertLessEqual(max(box[1] for box in boxes), 1023)
        self.assertFalse(any("\n" in box[2] for box in boxes))
        self.assertTrue(any("…" in box[2] for box in boxes))

    def test_debug_layout_uses_spare_lines_marks_omissions_and_prioritises_blocked(self):
        import agent_live_panel.render as render_mod

        states = []
        for seq in range(1, 10):
            states.append({
                "seq": seq, "event_id": f"e{seq}", "source": "dsh.agent",
                "channel": "agent.activity", "kind": "state", "slot": "main",
                "title": "", "text": f"{seq:02d}" + "长" * 220,
                "data": {"status": "blocked" if seq == 1 else "in_progress",
                         "origin": "explicit_report"},
                "received_wall_ms": 99_000 + seq * 100,
            })
        debug = view_from_snapshot({"seq": 9, "states": states, "recent": [], "sources": {}},
                                    now_wall_ms=100_000, mode_override="debug")
        self.assertEqual(len(debug.messages), 9)
        layout = render_mod._debug_layout(debug, 900, 500)
        self.assertEqual(layout.metrics.body_size, 17)
        self.assertEqual(len(layout.cards), 9)
        self.assertLessEqual(layout.cards[-1].bottom, 500)
        self.assertTrue(all(1 <= len(card.lines) <= card.natural_lines for card in layout.cards))
        self.assertTrue(any(card.hidden_chars > 0 for card in layout.cards))
        self.assertGreater(len(layout.cards[0].lines), 1)
        self.assertEqual(len(layout.cards[-1].lines), 1)
        for card in layout.cards:
            if card.hidden_chars:
                self.assertRegex(card.lines[-1], rf"… 余{card.hidden_chars}字$")
            else:
                self.assertNotIn("… 余", card.lines[-1])
        import re
        for card in layout.cards:
            if not card.hidden_chars:
                continue
            shown_text = re.sub(r" … 余\d+字$", "", "\n".join(card.lines))
            shown_chars = sum(1 for char in shown_text if not char.isspace())
            total_chars = sum(1 for char in card.message.text if not char.isspace())
            self.assertEqual(card.hidden_chars, total_chars - shown_chars, card.message.seq)
        wide = render_mod._debug_layout(debug, 1080, 640)
        self.assertEqual(len(wide.cards), 9)
        self.assertLessEqual(wide.cards[-1].bottom, 640)
        self.assertTrue(all(card.hidden_chars > 0 for card in wide.cards))

    def test_public_profile_hides_extra_modes_but_retains_the_local_switch(self):
        from unittest import mock
        import contextlib
        import io
        import scripts.agent_panel as panel_cli
        from agent_live_panel.tray import TrayIcon

        with mock.patch.dict(os.environ, {EXTRA_MODES_ENV: ""}):
            self.assertEqual(available_modes(), ("debug", "agent", "concise"))

            with tempfile.TemporaryDirectory() as td:
                runtime = PanelRuntime(td, port=0)
                try:
                    self.assertEqual(runtime.presentation()["available"], ["debug", "agent", "concise"])
                    for hidden in ("reasoning", "game"):
                        with self.assertRaises(PanelProtocolError):
                            runtime.request_mode(hidden, "tester", 60_000)
                finally:
                    runtime.store.close()

            snap = self._snapshot(100_000)
            self.assertEqual(view_from_snapshot(
                snap, now_wall_ms=100_000, mode_override="reasoning").mode, "agent")
            ui = PanelUiModel(width=1320, height=610, screen_w=2560, screen_h=1440)
            ui.update_base(view_from_snapshot(snap, now_wall_ms=100_000))
            self.assertEqual(ui.click("mode_menu"), {"type": "menu", "open": True})
            opened = control_layout(CONTROL_WINDOW_WIDTH, CONTROL_WINDOW_HEIGHT, ui.view())
            self.assertEqual({k for k in opened if k.startswith("mode:")},
                             {"mode:debug", "mode:agent", "mode:concise"})
            self.assertIsNone(ui.click("mode:reasoning"))
            self.assertIsNone(ui.click("mode:game"))
            self.assertEqual(ui.view().mode, "agent")
            self.assertEqual(ui.click("mode:concise"), {"type": "mode_change", "mode": "concise"})
            self.assertEqual(ui.view().mode, "concise")

            class _Gui:
                def __init__(self):
                    self.calls = []

                def AppendMenu(self, *args):
                    self.calls.append(args)

            class _Con:
                MF_STRING = 0
                MF_SEPARATOR = 1

            fake_gui = _Gui()
            TrayIcon._populate_menu(fake_gui, _Con, None)
            self.assertEqual([c[3] for c in fake_gui.calls if c[3]],
                             ["显示 / 收起面板", "Debug 诊断", "Agent 视图", "简洁视图", "停止服务并退出"])
            actions = []
            tray = TrayIcon("test", "unused", actions.append)
            tray._dispatch(11)
            tray._dispatch(13)
            tray._dispatch(12)
            self.assertEqual(actions, ["mode:agent"])

            with contextlib.redirect_stderr(io.StringIO()):
                with self.assertRaises(SystemExit) as caught:
                    panel_cli.main(["mode", "--action", "request", "--mode", "reasoning"])
            self.assertEqual(caught.exception.code, 2)

        with mock.patch.dict(os.environ, {EXTRA_MODES_ENV: "1"}):
            self.assertEqual(available_modes(), ("debug", "reasoning", "agent", "game", "concise"))

    def test_no_data_means_no_synthetic_lanes_or_voice_placeholder(self):
        for mode in ("agent", "reasoning", "game", "concise", "debug"):
            empty = view_from_snapshot({"seq": 0, "states": [], "recent": [], "sources": {}},
                                       now_wall_ms=100_000, mode_override=mode)
            self.assertEqual(empty.messages, ())
            self.assertNotIn("语音", empty.status)
            img = render_panel(empty, width=1320, height=610, alpha=205)
            self.assertEqual(img.size, (1320, 610))
        stale_voice = {
            "seq": 1, "recent": [], "sources": {"voice.stt": {"online": False}},
            "states": [{"seq": 1, "event_id": "v1", "source": "voice.stt", "channel": "voice.partial",
                        "kind": "state", "title": "实时语音", "text": "很久以前的话",
                        "data": {}, "received_wall_ms": 10_000}],
        }
        self.assertEqual(view_from_snapshot(stale_voice, now_wall_ms=100_000, mode_override="agent").messages, ())
        self.assertEqual(view_from_snapshot(stale_voice, now_wall_ms=100_000, mode_override="reasoning").messages, ())

    def test_relative_age_uses_the_largest_whole_unit(self):
        day = 24 * 60 * 60
        cases = [
            (-1000, "刚刚"),
            (0, "刚刚"),
            (999, "刚刚"),
            (1000, "1 秒前"),
            (59_999, "59 秒前"),
            (60_000, "1 分钟前"),
            (3_599_999, "59 分钟前"),
            (3_600_000, "1 小时前"),
            (86_399_999, "23 小时前"),
            (day * 1000, "1 天前"),
            ((29 * day + 23 * 3600 + 59 * 60 + 59) * 1000, "29 天前"),
            (30 * day * 1000, "1 个月前"),
            (60 * day * 1000, "2 个月前"),
            (364 * day * 1000, "12 个月前"),
            (365 * day * 1000, "1 年前"),
            (730 * day * 1000, "2 年前"),
        ]
        for age_ms, expected in cases:
            with self.subTest(age_ms=age_ms):
                self.assertEqual(format_relative_age(age_ms), expected)

    def test_newer_events_cover_completed_plan_and_synthetic_recent_work(self):
        def ev(seq, channel, text, status="in_progress", ago=100, kind="state", **data):
            return {"seq": seq, "event_id": f"x{seq}", "source": "dsh.agent", "channel": channel, "kind": kind,
                    "slot": "main", "title": "", "text": text,
                    "data": {"status": status, "origin": "explicit_report", **data} if status is not None else {"origin": "explicit_report", **data},
                    "priority": "normal", "received_wall_ms": 100_000 - ago}
        result = ev(10, "agent.result", "已完成：上一项升级已经完成。", status="completed", ago=5000)
        activity = ev(11, "agent.activity", "正在重新排版信息流。", ago=3000)
        snap = {"seq": 11, "states": [result, activity], "recent": [], "sources": {"dsh.agent": {"online": True}}}
        v = view_from_snapshot(snap, now_wall_ms=100_000)
        # Task initialization / first new progress only rotates the queue: the
        # previous completed newest entry stays visible until two real new
        # reports have arrived. Nothing is wiped wholesale.
        self.assertEqual(self._labels(v.messages), ["已完成", "进展"])
        self.assertEqual([m.seq for m in v.messages], [10, 11])
        self.assertIn("上一项升级", v.messages[0].text)
        self.assertEqual(v.messages[-1].text, "正在重新排版信息流。")
        self.assertNotIn("最近一次工作", " ".join(m.label for m in v.messages))

        plan = ev(12, "agent.plan", "接下来：检查多行排版和动画。", status=None, ago=2000)
        snap["states"].append(plan); snap["seq"] = 12
        v = view_from_snapshot(snap, now_wall_ms=100_000)
        # Arrival A,B + plan C fills the three-slot queue without dropping A.
        self.assertEqual(self._labels(v.messages), ["已完成", "进展", "下一步"])
        self.assertEqual([m.seq for m in v.messages], [10, 11, 12])
        self.assertEqual(v.messages[1].text, "正在重新排版信息流。")
        self.assertIn("检查多行排版", v.messages[2].text)

        newer = ev(13, "agent.activity", "正在核对动画的逐段节奏。", ago=1000)
        snap["states"].append(newer); snap["seq"] = 13
        v = view_from_snapshot(snap, now_wall_ms=100_000)
        # [result10, activity11, plan12] + activity13 -> [11,12,13]; only oldest retired.
        self.assertEqual(self._labels(v.messages), ["进展", "下一步", "进展"])
        self.assertEqual([m.seq for m in v.messages], [11, 12, 13])
        self.assertNotIn("上一项升级", " ".join(m.text for m in v.messages))

        auto = ev(14, "agent.activity", "正在推进当前任务。", ago=500, origin="runtime_watchdog")
        snap["states"].append(auto); snap["seq"] = 14
        v = view_from_snapshot(snap, now_wall_ms=100_000)
        # Automatic liveness is not a new visible message and never displaces
        # or replaces the real rolling reports.
        self.assertEqual([m.seq for m in v.messages], [11, 12, 13])
        self.assertEqual(self._labels(v.messages), ["进展", "下一步", "进展"])
        self.assertEqual(v.messages[-1].text, "正在核对动画的逐段节奏。")
        self.assertIsNotNone(v.watchdog)
        self.assertIn("正在推进当前任务", v.watchdog.text)

        manual_again = ev(15, "agent.activity", "正在验证已完成的新排版。", ago=100)
        snap["states"].append(manual_again); snap["seq"] = 15
        v = view_from_snapshot(snap, now_wall_ms=100_000)
        self.assertEqual([m.seq for m in v.messages], [12, 13, 15])
        # A newer watchdog pulse at task/turn initialization must not occupy,
        # replace or clear either real history slot.
        watchdog_init = ev(16, "agent.activity", "正在处理当前任务。", ago=50, origin="runtime_watchdog")
        snap["states"].append(watchdog_init); snap["seq"] = 16
        v = view_from_snapshot(snap, now_wall_ms=100_000)
        self.assertEqual([m.seq for m in v.messages], [12, 13, 15])
        self.assertEqual(self._labels(v.messages), ["下一步", "进展", "进展"])
        self.assertNotIn("正在处理当前任务", " ".join(m.text for m in v.messages))

        # A runtime pulse with no manual progress in this epoch is the honest
        # generic fallback; a legacy un-tagged activity state cannot leak back.
        lone_auto = {"seq": 40, "states": [auto, {**activity, "seq": 39, "data": {"status": "in_progress"}}],
                     "recent": [], "sources": {"dsh.agent": {"online": True}}}
        v = view_from_snapshot(lone_auto, now_wall_ms=100_000)
        self.assertEqual([m.seq for m in v.messages], [14])
        self.assertIn("正在推进当前任务", v.messages[0].text)

    def test_progress_event_stream_is_rolling_and_final_result_retires_only_oldest(self):
        base = {"seq": 21, "states": [{"seq": 20, "event_id": "done20", "source": "dsh.agent", "channel": "agent.result",
                                       "kind": "state", "slot": "result", "title": "", "text": "已完成：上一轮工作。",
                                       "data": {"status": "completed"}, "received_wall_ms": 80_000, "ttl_ms": 4_000_000,
                                       "expires_wall_ms": 90_000}],
                "recent": [
                    {"seq": 21, "event_id": "p21", "source": "dsh.agent", "channel": "agent.activity", "kind": "event",
                     "slot": "runtime", "title": "", "text": "正在验证新版信息流。", "data": {"status": "in_progress", "origin": "explicit_report"},
                     "received_wall_ms": 99_000, "ttl_ms": 60000, "expires_wall_ms": 160_000},
                    {"seq": 22, "event_id": "p22", "source": "dsh.agent", "channel": "agent.activity", "kind": "event",
                     "slot": "runtime", "title": "", "text": "正在实测逐段显现动画。", "data": {"status": "in_progress", "origin": "explicit_report"},
                     "received_wall_ms": 99_800, "ttl_ms": 60000, "expires_wall_ms": 160_000},
                ], "sources": {"dsh.agent": {"online": True}}}
        # Store snapshot sorts recent newest-first; view must restore arrival order.
        v = view_from_snapshot(base, now_wall_ms=100_000)
        self.assertEqual([m.seq for m in v.messages], [21, 22])
        self.assertEqual([m.text for m in v.messages], ["正在验证新版信息流。", "正在实测逐段显现动画。"])
        self.assertNotIn("上一轮工作", " ".join(m.text for m in v.messages))

        final = {"seq": 30, "event_id": "done30", "source": "dsh.agent", "channel": "agent.result", "kind": "state",
                 "slot": "result", "title": "", "text": "已完成：信息流改版完成。", "data": {"status": "completed", "origin": "explicit_report"},
                 "received_wall_ms": 99_900, "ttl_ms": None, "expires_wall_ms": None}
        base["states"].append(final)
        v = view_from_snapshot(base, now_wall_ms=100_000)
        # [21,22] + final30 fills all three slots.
        self.assertEqual(self._labels(v.messages), ["进展", "进展", "已完成"])
        self.assertEqual([m.seq for m in v.messages], [21, 22, 30])
        self.assertEqual(v.messages[-1].text, "信息流改版完成。")
        self.assertEqual(len(v.messages), 3)
        unreported = {**final, "seq": 31, "event_id": "unreported31", "text": "本轮已结束，但未提交公开结果。", "data": {"status": "unreported", "origin": "runtime_watchdog"}, "received_wall_ms": 99_950}
        base["states"].append(unreported)
        v = view_from_snapshot(base, now_wall_ms=100_000)
        self.assertEqual(self._labels(v.messages), ["进展", "已完成", "未汇报"])
        self.assertEqual([m.seq for m in v.messages], [22, 30, 31])
        self.assertEqual(v.messages[-1].tone, "unreported")

        # A fresh nonterminal progress after a prior terminal starts a new epoch:
        # old completed/unreported results are superseded (not shown forever),
        # then subsequent progress forms a rolling two-message queue again.
        p32 = {"seq": 32, "event_id": "p32", "source": "dsh.agent", "channel": "agent.activity", "kind": "event",
               "slot": "main", "title": "", "text": "新任务已开始，正在核对滚动队列。", "data": {"status": "in_progress", "origin": "explicit_report"},
               "received_wall_ms": 99_960, "ttl_ms": 60000, "expires_wall_ms": 160_000}
        base["recent"].append(p32)
        v = view_from_snapshot(base, now_wall_ms=100_000)
        self.assertEqual([m.seq for m in v.messages], [30, 31, 32])
        self.assertEqual(self._labels(v.messages), ["已完成", "未汇报", "进展"])
        p33 = {**p32, "seq": 33, "event_id": "p33", "text": "已定位原因，正在修复滚动窗口。", "received_wall_ms": 99_970}
        base["recent"].append(p33)
        v = view_from_snapshot(base, now_wall_ms=100_000)
        self.assertEqual([m.seq for m in v.messages], [31, 32, 33])
        self.assertEqual(self._labels(v.messages), ["未汇报", "进展", "进展"])
        self.assertNotIn("已完成", " ".join(m.label for m in v.messages))
        p34 = {**p32, "seq": 34, "event_id": "p34", "text": "修复已通过测试，正在验收。", "received_wall_ms": 99_980}
        base["recent"].append(p34)
        v = view_from_snapshot(base, now_wall_ms=100_000)
        self.assertEqual([m.seq for m in v.messages], [32, 33, 34])
        final35 = {**final, "seq": 35, "event_id": "done35", "text": "已完成：滚动队列修复完成。", "data": {"status": "completed", "origin": "explicit_report"}, "received_wall_ms": 99_990}
        base["states"].append(final35)
        v = view_from_snapshot(base, now_wall_ms=100_000)
        self.assertEqual([m.seq for m in v.messages], [33, 34, 35])
        self.assertEqual(self._labels(v.messages), ["进展", "进展", "已完成"])

    def test_multiline_condensation_and_paragraph_schedule(self):
        long_text = ("第一段先说明发现：旧面板把焦点、固定栏位和占位内容重复展示，反而看不到真正的进展。"
                     "第二段说明改法：只保留真实到达的公开消息，按先后顺序排布，并给摘要更多行。"
                     "第三段说明验证：检查压缩后的长度、逐段生成的节奏以及较新事件覆盖旧状态的行为，确保阅读自然而且不遮挡关键信息。"
                     "这一段可能会超过显示上限，因此应该在自然标点处被收短，而不应该把一长串文字全部挤进一行。")
        event = {"seq": 1, "event_id": "long", "source": "dsh.agent", "channel": "agent.activity", "kind": "state",
                 "slot": "main", "title": "", "text": long_text, "data": {"status": "in_progress", "origin": "explicit_report"},
                 "received_wall_ms": 100_000, "ttl_ms": None}
        snap = {"seq": 1, "states": [event], "recent": [], "sources": {"dsh.agent": {"online": True}}}
        v = view_from_snapshot(snap, now_wall_ms=100_000)
        m = v.messages[0]
        self.assertLessEqual(len(m.text), 160)
        self.assertLess(len(m.text), len(long_text))
        self.assertTrue(m.text.endswith(("。", "…")))
        self.assertGreaterEqual(len(m.paragraphs), 2)
        self.assertEqual("".join(m.paragraphs), m.text)
        schedule = paragraph_schedule(m.paragraphs)
        self.assertEqual(len(schedule), len(m.paragraphs))
        self.assertEqual(schedule[0][0], 60)
        for i, (start, duration) in enumerate(schedule):
            self.assertGreaterEqual(duration, 0)
            self.assertLessEqual(duration, 260)
            if i:
                self.assertGreaterEqual(start, schedule[i - 1][0] + schedule[i - 1][1])
                self.assertLessEqual(start, 60 + 1500)
        self.assertEqual(message_animation_ms(m), schedule[-1][0] + schedule[-1][1])
        self.assertGreater(message_animation_ms(m), 600)
        self.assertLessEqual(message_animation_ms(m), 60 + 1500)
        img = render_panel(v, width=1320, height=610, alpha=205)
        img.save(ROOT / "results" / "agent_panel" / "panel_multiline_test.png")

    def test_concise_single_headline_latest_substantive_and_stays_readable(self):
        now = 100_000
        snap = self._snapshot(now)
        v = view_from_snapshot(snap, now_wall_ms=now, mode_override="concise")
        self.assertEqual(len(v.messages), 1)
        self.assertEqual([m.seq for m in v.messages], [8])
        self.assertEqual([m.label for m in v.messages], ["已完成"])
        self.assertEqual(len(v.messages[0].paragraphs), 2)
        self.assertEqual(v.messages[0].age_ms, 100)
        # One compact card without the regular meta row: the whole visible
        # alpha footprint stays well inside the top strip, unlike the full feed.
        compact = render_panel(v, width=1320, height=610, alpha=205)
        compact_bottom = compact.getchannel("A").getbbox()[3]
        full = render_panel(view_from_snapshot(snap, now_wall_ms=now), width=1320, height=610, alpha=205)
        full_bottom = full.getchannel("A").getbbox()[3]
        self.assertLessEqual(compact_bottom, 140)
        self.assertGreater(full_bottom, compact_bottom + 40)
        later = view_from_snapshot(snap, now_wall_ms=now + 3000, mode_override="concise")
        self.assertEqual(later.messages[0].age_ms, 3100)
        aged = render_panel(later, width=1320, height=610, alpha=205)
        self.assertIsNone(ImageChops.difference(compact, aged).getbbox(),
                          "the concise card must keep full contrast; aging must not dim or hide it")
        self.assertGreaterEqual(aged.getchannel("A").getextrema()[1], 250)
        # Once voice is older than its freshness window it vanishes; only real current data remains.
        much_later = view_from_snapshot(snap, now_wall_ms=now + 50_000, mode_override="concise")
        self.assertNotIn("语音", [m.label for m in much_later.messages])
        self.assertIn("已完成", [m.label for m in much_later.messages])
        snap["states"].append({**snap["states"][7], "seq": 9, "event_id": "e9", "text": "最新进展", "received_wall_ms": now + 1000})
        newer = view_from_snapshot(snap, now_wall_ms=now + 1000, mode_override="concise")
        self.assertEqual(len(newer.messages), 1)
        self.assertEqual(newer.messages[-1].text, "最新进展")
        self.assertNotIn("W400ms", " ".join(m.text for m in newer.messages))
        # A generic liveness heartbeat never displaces the headline while any
        # substantive public message exists, even when its receipt is newer.
        heartbeat = {**snap["states"][7], "seq": 20, "event_id": "hb20", "kind": "state",
                     "channel": "agent.activity", "text": "正在处理当前任务。",
                     "data": {"status": "in_progress", "origin": "runtime_watchdog"},
                     "received_wall_ms": now + 2000, "ttl_ms": 15000}
        snap["states"].append(heartbeat)
        noisy = view_from_snapshot(snap, now_wall_ms=now + 2000, mode_override="concise")
        self.assertEqual([m.seq for m in noisy.messages], [9])
        # With no substantive message at all, the honest runtime fallback remains.
        heartbeat_only = {"seq": 20, "states": [heartbeat], "recent": [], "sources": {"dsh.agent": {"online": True}}}
        fallback = view_from_snapshot(heartbeat_only, now_wall_ms=now + 2000, mode_override="concise")
        self.assertEqual([m.seq for m in fallback.messages], [20])

    def test_animation_reveals_paragraphs_then_settles_and_old_messages_do_not_replay(self):
        received = 200_000
        event = {"seq": 1, "event_id": "anim", "source": "dsh.agent", "channel": "agent.activity", "kind": "state",
                 "slot": "main", "title": "", "text": "先确认消息顺序，再检查换行。每个句子逐段出现，完成后不再动画。",
                 "data": {"status": "in_progress", "origin": "explicit_report"}, "received_wall_ms": received, "ttl_ms": None}
        snap = {"seq": 1, "states": [event], "recent": [], "sources": {"dsh.agent": {"online": True}}}
        settled = view_from_snapshot(snap, now_wall_ms=received)
        self.assertEqual(settled.animation_ms, 0)
        total = message_animation_ms(settled.messages[0])
        self.assertGreater(total, 600)
        self.assertLessEqual(total, 1560)
        frames = []
        fractions = (0.05, 0.24, 0.55, 0.90, 1.01)
        for fraction in fractions:
            elapsed = int(total * fraction)
            base = view_from_snapshot(snap, now_wall_ms=received + elapsed)
            frame = animation_frame(base, received + elapsed)
            if elapsed < total:
                self.assertEqual(frame.animation_ms, received + elapsed)
            else:
                self.assertEqual(frame.animation_ms, 0)
            frames.append(render_panel(frame, width=1320, height=610, alpha=205))
        for i in range(len(frames) - 2):
            self.assertIsNotNone(ImageChops.difference(frames[i], frames[i + 1]).getbbox(), f"frame {i} should reveal more text")
        final_now = received + int(total * fractions[-1])
        settled_img = render_panel(view_from_snapshot(snap, now_wall_ms=final_now), width=1320, height=610, alpha=205)
        self.assertIsNone(ImageChops.difference(frames[-1], settled_img).getbbox())
        frames[1].save(ROOT / "results" / "agent_panel" / "panel_animation_mid_test.png")
        frames[-1].save(ROOT / "results" / "agent_panel" / "panel_animation_done_test.png")
        # Optimized layer: debug/collapsed and old messages never cause per-frame repaint churn.
        self.assertEqual(animation_frame(settled, received + 50_000).animation_ms, 0)
        debug_view = view_from_snapshot(snap, now_wall_ms=received, mode_override="debug")
        self.assertEqual(animation_frame(debug_view, received + 80).animation_ms, 0)
        collapsed = __import__("dataclasses").replace(settled, collapsed=True)
        self.assertEqual(animation_frame(collapsed, received + 80).animation_ms, 0)

    def test_raw_watchdog_snapshot_keys_refreshes_but_preserves_original_receipt_age(self):
        now = 300_000
        # The stateless snapshot keeps service receipt/age. It encodes last_seen
        # only in the occurrence key/entrance anchor; elapsed time never
        # restarts from a heartbeat refresh (see test_panel_motion).
        event = {"seq": 7, "event_id": "old-auto", "source": "dsh.agent", "channel": "agent.activity", "kind": "state",
                 "slot": "runtime", "title": "", "text": "正在处理当前任务。",
                 "data": {"status": "in_progress", "origin": "runtime_watchdog"},
                 "received_wall_ms": now - 12_000, "last_seen_wall_ms": now - 250, "duplicate_count": 9,
                 "ttl_ms": 15_000, "expires_wall_ms": now + 14_750}
        snap = {"seq": 7, "states": [event], "recent": [], "sources": {"dsh.agent": {"online": True, "presence": "running"}}}
        view = view_from_snapshot(snap, now_wall_ms=now)
        self.assertEqual(len(view.messages), 1)
        self.assertEqual(view.messages[0].seq, 7)
        self.assertEqual(view.messages[0].text, "正在处理当前任务。")
        self.assertEqual(view.messages[0].age_ms, 12_000)
        self.assertEqual(view.messages[0].key, f"watchdog:7:{now - 250}")
        self.assertEqual(view.messages[0].received_wall_ms, now - 12_000)
        self.assertEqual(view.messages[0].entrance_wall_ms, now - 250)
        self.assertEqual(animation_frame(view, now).animation_ms, now)
        later = view_from_snapshot(snap, now_wall_ms=now + 3000)
        self.assertEqual(later.messages[0].age_ms, 15_000)  # raw age advances from original receipt
        self.assertEqual(animation_frame(later, now + 3000).animation_ms, 0)

    def _agent_model(self):
        m = PanelUiModel(width=1320, height=610, screen_w=2560, screen_h=1440)
        snap = ModeRenderingAndShellTests()._snapshot(100_000)
        m.update_base(view_from_snapshot(snap, now_wall_ms=100_000))
        return m

    def test_interactive_shell(self):
        fresh = PanelUiModel(width=1320, height=610, screen_w=2560, screen_h=1440)
        self.assertEqual(fresh.view().messages, ())
        self.assertEqual(fresh.view().status, "○ 正在连接服务")
        m = self._agent_model()
        # Transparent backing is ignored for distance: only actual buttons count.
        self.assertEqual((m.x, m.y), (1215, 24))
        self.assertEqual(m.control_side, "right")
        self.assertEqual(m.control_position(), (2400, 45))
        self.assertEqual(m.window_positions(), ((2400, 45), (1215, 24)))
        closed = control_layout(CONTROL_WINDOW_WIDTH, CONTROL_WINDOW_HEIGHT, m.view())
        self.assertEqual(set(closed), {"mode_menu", "collapse_toggle"})
        menu_rect, collapse_rect = closed["mode_menu"], closed["collapse_toggle"]
        self.assertEqual(collapse_rect, (117, 5, 151, 35), "compact buttons keep original34px width")
        button_left = m.control_position()[0] + collapse_rect[0]
        button_right_last = m.control_position()[0] + collapse_rect[2]
        self.assertEqual(button_left - (m.x + m.width - FEED_CARD_SIDE_INSET), 14, "actual button to visible card14px")
        self.assertEqual(2560 - (button_right_last + 1), 8, "actual compact button margin from screen right")
        self.assertLess(collapse_rect[3], menu_rect[1], "v1.7: collapse is the TOP button, mode chooser below")
        mx, my = (menu_rect[0] + menu_rect[2]) // 2, (menu_rect[1] + menu_rect[3]) // 2
        cx, cy = (collapse_rect[0] + collapse_rect[2]) // 2, (collapse_rect[1] + collapse_rect[3]) // 2
        self.assertEqual(m.hit(mx, my), "mode_menu")
        self.assertEqual(m.hit(cx, cy), "collapse_toggle")
        self.assertTrue(m.control_region_hit(CONTROL_COLUMN_X + 2, 38))
        self.assertFalse(m.control_region_hit(30, 30))      # transparent room for dropdown only
        self.assertFalse(m.control_region_hit(134, 100))    # closed dropdown area passes through
        idle_controls = render_controls(m.view(), width=CONTROL_WINDOW_WIDTH, height=CONTROL_WINDOW_HEIGHT)
        self.assertEqual((idle_controls.mode, idle_controls.size), ("RGBA", (160, 264)))
        self.assertEqual(idle_controls.getpixel((30, 30))[3], 0)
        # v1.12: capsule backing/outline gone; only translucent buttons remain.
        self.assertEqual(idle_controls.getpixel((114, 38))[3], 0, "gap/backing no longer has opaque plate")
        self.assertEqual(idle_controls.getpixel((134, 37))[3], 0)
        self.assertEqual(idle_controls.getpixel((124, 11))[3], 166, "collapse button is semi-transparent dark glass")
        self.assertEqual(idle_controls.getpixel((124, 45))[3], 166, "mode button is semi-transparent dark glass")
        m.pointer_hover(mx, my)
        self.assertEqual(m.view().hover_action, "mode_menu")
        hover_pixel = render_controls(m.view()).getpixel((menu_rect[0] + 7, menu_rect[1] + 6))
        self.assertEqual(hover_pixel[:3], SKY_BLUE)
        self.assertEqual(hover_pixel[3], 198, "hover blue is also semi-transparent")
        self.assertEqual(m.pointer_down(mx, my), "mode_menu")
        self.assertEqual(m.view().pressed_action, "mode_menu")
        self.assertEqual(m.pointer_up(mx, my), {"type": "menu", "open": True})
        opened = control_layout(CONTROL_WINDOW_WIDTH, CONTROL_WINDOW_HEIGHT, m.view())
        self.assertEqual(set(k for k in opened if k.startswith("mode:")), {f"mode:{x}" for x in ("debug", "reasoning", "agent", "game", "concise")})
        game = opened["mode:game"]
        gx, gy = game[0] + 50, (game[1] + game[3]) // 2
        self.assertEqual(m.hit(gx, gy), "mode:game")
        self.assertTrue(m.control_region_hit(gx, gy))
        inactive_row = render_controls(m.view()).getpixel((game[0] + 8, gy))
        self.assertEqual(inactive_row[3], 174, "inactive mode row is semi-transparent dark glass")
        m.pointer_down(gx, gy)
        pressed_row = render_controls(m.view()).getpixel((game[0] + 8, gy))
        self.assertEqual(pressed_row[:3], SKY_BLUE)
        self.assertEqual(pressed_row[3], 204, "pressed mode row is translucent blue, never opaque")
        self.assertEqual(m.pointer_up(gx, gy), {"type": "mode_change", "mode": "game"})
        self.assertEqual((m.view().mode, m.view().menu_open), ("game", False))
        # Switch back to Agent through the same real pointer path.
        m.pointer_down(mx, my); m.pointer_up(mx, my)
        agent_rect = control_layout(CONTROL_WINDOW_WIDTH, CONTROL_WINDOW_HEIGHT, m.view())["mode:agent"]
        ax, ay = agent_rect[0] + 50, (agent_rect[1] + agent_rect[3]) // 2
        m.pointer_down(ax, ay); m.pointer_up(ax, ay)
        self.assertEqual(m.view().mode, "agent")
        # Collapse fades the ENTIRE feed quickly; the detached plus stays clickable.
        m.pointer_down(cx, cy); evt = m.pointer_up(cx, cy)
        self.assertEqual((evt["type"], m.view().collapsed), ("collapse", True))
        collapse_started = m._shell_anim_start
        m.tick_shell(collapse_started + SHELL_COLLAPSE_MS / 2.0)
        self.assertGreater(m.view().body_opacity, 0.0); self.assertLess(m.view().body_opacity, 1.0)
        mid_body = render_panel(m.view(), width=1320, height=640, alpha=232)
        self.assertGreater(mid_body.getpixel((700, 300))[3], 0)
        self.assertLess(mid_body.getpixel((700, 300))[3], 232)
        m.tick_shell(collapse_started + SHELL_COLLAPSE_MS + 1)
        self.assertEqual(m.view().body_opacity, 0.0)
        hidden_body = render_panel(m.view(), width=1320, height=640, alpha=232)
        self.assertEqual(max(p[3] for p in hidden_body.getdata()), 0)
        self.assertIsNotNone(ImageChops.difference(idle_controls, render_controls(m.view())).getbbox())
        plus_pixel = render_controls(m.view()).getpixel((124, 11))
        self.assertEqual((plus_pixel[:3], plus_pixel[3]), (SKY_BLUE, 198), "hovered plus glass remains visible and translucent")
        m.pointer_down(cx, cy); self.assertEqual(m.pointer_up(cx, cy)["type"], "expand")
        self.assertFalse(m.view().collapsed)
        expand_started = m._shell_anim_start
        m.tick_shell(expand_started + SHELL_EXPAND_MS / 2.0)
        self.assertGreater(m.view().body_opacity, 0.0); self.assertLess(m.view().body_opacity, 1.0)
        fade_in = render_panel(m.view(), width=1320, height=640, alpha=232)
        self.assertGreater(fade_in.getpixel((700, 300))[3], 0); self.assertLess(fade_in.getpixel((700, 300))[3], 232)
        m.tick_shell(expand_started + SHELL_EXPAND_MS + 1)
        self.assertEqual(m.view().body_opacity, 1.0)
        # Normal movement is rigid: same delta for control and body; fully on-screen.
        actual = m.move_control_to(1900, 200)
        self.assertEqual(actual, (1900, 200))
        self.assertEqual((m.x, m.y), (715, 179))
        self.assertEqual(m.control_position(), (1900, 200))
        # Right stays preferred while its canonical canvas fits; clamping far
        # left recomputes relative offsets and still keeps controls on-screen.
        self.assertEqual(m.move_control_to(-9999, -9999), (1185, 21))
        self.assertEqual((m.x, m.y), (0, 0))
        self.assertEqual(m.control_side, "right")
        self.assertEqual(m.view().control_side, "right")
        self.assertEqual(m.move_control_to(99999, 99999), (1070, 851))
        self.assertEqual((m.x, m.y), (1240, 830))
        self.assertEqual(m.control_side, "left")
        # Floating cards on a transparent window: no outer charcoal slab/outline.
        body_view = view_from_snapshot(ModeRenderingAndShellTests()._snapshot(100_000), now_wall_ms=100_000)
        normal_img = render_panel(body_view, width=1320, height=610, alpha=232)
        self.assertEqual(normal_img.getpixel((10, 10))[3], 0)
        self.assertEqual(normal_img.getpixel((100, 40))[3], 170, "older card fill is deliberately semi-transparent")
        alphas_present = set(normal_img.getchannel("A").getdata())
        self.assertTrue({0, 170, 190}.issubset(alphas_present), "transparent outer, old glass170, newest glass190 all present; text remains opaque")
        m.reset()
        self.assertEqual((m.x, m.y), (1215, 24))
        self.assertEqual(m.control_side, "right")
        self.assertFalse(m.collapsed)
        persisted = json.loads(json.dumps(m.persist()))
        clone = PanelUiModel(width=m.width, height=m.height, screen_w=m.screen_w, screen_h=m.screen_h, persisted=persisted)
        self.assertEqual(clone.control_position(), (2400, 45))

    def test_drag_to_edge_animates_hidden_peek_hover_reveal_and_drag_out_restores(self):
        # Right edge: detailed frame-by-frame tween + hover show + leave hide + drag out.
        m = PanelUiModel(width=1320, height=610, screen_w=2560, screen_h=1440)
        self.assertEqual(m.drag_control_to(2385, 400), (2385, 400))
        self.assertEqual((m.x, m.y), (1200, 379))  # right-attached: body_x = control_x - 1185
        evt = m.finish_control_drag()
        self.assertEqual((evt["type"], evt["edge"], m.docked_edge), ("docked", "right", "right"))
        self.assertAlmostEqual(m._dock_progress, 0.0)
        self.assertTrue(m.dock_tick(130.0, None))
        half = m.window_positions()
        self.assertGreater(half[0][0], 2385); self.assertLess(half[0][0], 2440)
        self.assertTrue(m.dock_tick(130.0, None))
        self.assertAlmostEqual(m._dock_progress, 1.0)
        (hc, hb) = m.window_positions()
        self.assertEqual(hc, (2440, 400))
        self.assertEqual(hb, (2570, 379))
        # Hidden right: exactly an 8 px sliver of the vertical column peeks on-screen.
        col_left, _, col_right, _ = m._column_screen_rect(*hc)
        self.assertEqual((col_left, 2560 - col_left), (2552, DOCK_PEEK_PX))
        self.assertTrue(m.dock_tick(50.0, (1000, 100)))  # docked; far-away cursor stays hidden
        self.assertEqual(m.control_position(), (2440, 400))
        # Cursor on the 8 px sliver => animate out ("peek") to the full capsule.
        cursor = (2556, 450)
        m.dock_tick(0.0, cursor)
        m.dock_tick(DOCK_REVEAL_MS / 2.0, cursor)
        mid = m.control_position()
        self.assertLess(mid[0], 2440); self.assertGreater(mid[0], 2400)
        m.dock_tick(DOCK_REVEAL_MS / 2.0, cursor)
        self.assertEqual(m.control_position(), (2400, 400))
        self.assertEqual(m.window_positions()[1], hb)  # body stays hidden while only controls peek
        self.assertGreater(render_controls(m.view()).getbbox()[2], 0)
        # Leaving with no open menu animates back to the sliver.
        m.dock_tick(0.0, (1000, 100))
        m.dock_tick(DOCK_REVEAL_MS, (1000, 100))
        self.assertEqual(m.control_position(), (2440, 400))
        # Hover out again, then drag the revealed control inward past the trigger.
        m.dock_tick(0.0, cursor); m.dock_tick(DOCK_REVEAL_MS, cursor)
        self.assertEqual(m.control_position(), (2400, 400))
        self.assertEqual(m.drag_control_to(2300, 360), (2300, 360))
        self.assertIsNone(m.docked_edge)
        self.assertTrue(m.dragging_controls)
        self.assertEqual((m.x, m.y), (1115, 339))
        arrived = m.drag_control_to(950, 300)
        self.assertEqual(arrived, (950, 300))
        evt = m.finish_control_drag()
        self.assertEqual(evt["type"], "dropped")
        self.assertIsNone(m.docked_edge)
        self.assertFalse(m.dragging_controls)
        self.assertEqual((m.x, m.y), (0, 279))
        self.assertEqual(m.control_position(), (1185, 300))

        # Every edge has a hidden peek pose and a hover-revealed pose; bottom menu stays onscreen.
        cases = {
            "left": ((-95, 400), (8, -148, 400)),       # expected peek px, hidden control x, anchor y
            "top": ((900, -12), (8, 900, -65)),
            "bottom": ((900, 1350), (8, 900, 1244)),
        }
        for edge, (start, (peek, hx, hy)) in cases.items():
            d = PanelUiModel(width=1320, height=610, screen_w=2560, screen_h=1440)
            d.drag_control_to(*start)
            evt = d.finish_control_drag()
            self.assertEqual((evt["type"], d.docked_edge), ("docked", edge), edge)
            d.dock_tick(400.0, None)
            self.assertEqual(d.control_position(), (hx, hy), edge)
            col = d._column_screen_rect(hx, hy)
            if edge == "left":
                self.assertEqual((d.dock_cx + CONTROL_COLUMN_RIGHT, DOCK_PEEK_PX), (8, 8))
                hover = (4, col[1] + 20)
            elif edge == "top":
                self.assertEqual((col[3], DOCK_PEEK_PX), (8, 8))
                hover = (col[0] + 20, 4)
            else:
                self.assertEqual((col[1], 1440 - col[1]), (1432, DOCK_PEEK_PX))
                self.assertEqual(col[1], hcy := 1244 + CONTROL_COLUMN_BOTTOM_TOP)
                hover = (col[0] + 20, col[1] + 6)
            d.dock_tick(0.0, hover); d.dock_tick(DOCK_REVEAL_MS, hover)
            ctrl = d.control_position()
            self.assertNotEqual(ctrl, (hx, hy), edge)
            col2 = d._column_screen_rect(*ctrl)
            self.assertTrue(min(col2[0], col2[2]) >= 0 and max(col2[0], col2[2]) <= 2560
                            and min(col2[1], col2[3]) >= 0 and max(col2[1], col2[3]) <= 1440, (edge, col2))
            if edge == "bottom":
                # Dropdown renders ABOVE the bottom-docked column, fully inside the canvas.
                d.menu_open = True
                rows = control_layout(CONTROL_WINDOW_WIDTH, CONTROL_WINDOW_HEIGHT, d.view())
                self.assertGreater(rows["mode:debug"][1], 0)
                self.assertLessEqual(rows["mode:concise"][3], CONTROL_COLUMN_BOTTOM_TOP)
                menu_img = render_controls(d.view())
                self.assertEqual(menu_img.getpixel((rows["mode:agent"][0] + 8, rows["mode:agent"][1] + 12))[3], 204,
                                 "active mode row is translucent blue glass")
                # menu_open keeps it revealed even if the cursor moves away
                d.dock_tick(0.0, (10, 10)); d.dock_tick(DOCK_REVEAL_MS, (10, 10))
                self.assertEqual(d.control_position(), ctrl)
                d.menu_open = False
                d.dock_tick(0.0, (10, 10)); d.dock_tick(DOCK_REVEAL_MS, (10, 10))
                self.assertEqual(d.control_position(), (hx, hy))
            else:
                d.dock_tick(0.0, (10, 10)); d.dock_tick(DOCK_REVEAL_MS, (10, 10))
                self.assertEqual(d.control_position(), (hx, hy), edge)
            expected_restore = {
                "left": ((0, 379), (1185, 400)),
                "top": ((0, 0), (1185, 21)),
                "bottom": ((0, 830), (1185, 851)),
            }[edge]
            restored = d.click("restore")
            self.assertIsNone(d.docked_edge)
            self.assertEqual((restored["type"], restored["x"], restored["y"]), ("restore", *expected_restore[0]))
            self.assertEqual((d.x, d.y, d.restore_xy), (*expected_restore[0], expected_restore[0]))
            self.assertEqual(d.control_position(), expected_restore[1])

    def _v14_interactive_reference(self):
        fresh = PanelUiModel(width=1320, height=610, screen_w=2560, screen_h=1440)
        self.assertEqual(fresh.view().messages, ())
        self.assertEqual(fresh.view().status, "○ 正在连接服务")
        m = self._agent_model()
        self.assertEqual((m.x, m.y), (1216, 24))
        self.assertEqual(m.control_position(), (2560 - 24 - 96 - 22, 40))
        self.assertEqual(m.view().mode, "agent")
        closed = control_layout(CONTROL_WINDOW_WIDTH, CONTROL_WINDOW_HEIGHT, m.view())
        self.assertEqual(set(closed), {"mode_menu", "collapse_toggle"})
        self.assertFalse(any(k.startswith("mode:") for k in closed))
        # Only the visible two-button pill is interactive; the body is not.
        self.assertTrue(m.control_region_hit(48, 20))       # gap between buttons = drag handle
        mc = closed["mode_menu"]
        mx, my = mc[0] + 16, mc[1] + 14
        self.assertTrue(m.control_region_hit(mx, my))
        self.assertFalse(m.control_region_hit(48, 80))      # closed menu canvas is pass-through
        self.assertFalse(m.control_region_hit(1000, 400))
        self.assertEqual(m.hit(mx, my), "mode_menu")
        idle_controls = render_controls(m.view(), width=CONTROL_WINDOW_WIDTH, height=CONTROL_WINDOW_HEIGHT)
        self.assertEqual((idle_controls.mode, idle_controls.size), ("RGBA", (96, 228)))
        self.assertEqual(idle_controls.getpixel((48, 100))[3], 0)
        m.pointer_hover(mx, my)
        self.assertEqual(m.view().hover_action, "mode_menu")
        hover_controls = render_controls(m.view())
        self.assertEqual(hover_controls.getpixel((mc[0] + 7, mc[1] + 6))[:3], SKY_BLUE)
        # Pointer down/up on the detached window produces a real click action.
        self.assertEqual(m.pointer_down(mx, my), "mode_menu")
        self.assertEqual(m.view().pressed_action, "mode_menu")
        evt = m.pointer_up(mx, my)
        self.assertEqual(evt, {"type": "menu", "open": True})
        self.assertTrue(m.view().menu_open)
        opened = control_layout(CONTROL_WINDOW_WIDTH, CONTROL_WINDOW_HEIGHT, m.view())
        self.assertEqual(set(k for k in opened if k.startswith("mode:")), {f"mode:{x}" for x in ("debug", "reasoning", "agent", "game", "concise")})
        game_rect = opened["mode:game"]
        gx, gy = game_rect[0] + 20, game_rect[1] + 14
        self.assertEqual(m.hit(gx, gy), "mode:game")
        self.assertTrue(m.control_region_hit(gx, gy))
        menu_image = render_controls(m.view())
        self.assertGreater(menu_image.getpixel((48, 210))[3], 200)
        m.pointer_down(gx, gy)
        evt = m.pointer_up(gx, gy)
        self.assertEqual(evt, {"type": "mode_change", "mode": "game"})
        self.assertFalse(m.view().menu_open)
        self.assertEqual(m.view().mode, "game")
        # Collapse hides the body, while the tiny detached control stays clickable.
        cc = closed["collapse_toggle"]
        cx, cy = cc[0] + 16, cc[1] + 14
        m.pointer_down(cx, cy)
        evt = m.pointer_up(cx, cy)
        self.assertEqual((evt["type"], m.view().collapsed), ("collapse", True))
        hidden_body = render_panel(m.view(), width=1320, height=610, alpha=232)
        self.assertEqual(max(p[3] for p in hidden_body.getdata()), 0)
        collapsed_controls = render_controls(m.view())
        self.assertGreater(collapsed_controls.getpixel((48, 20))[3], 240)
        self.assertIsNotNone(ImageChops.difference(idle_controls, collapsed_controls).getbbox())
        m.pointer_down(cx, cy)
        self.assertEqual(m.pointer_up(cx, cy)["type"], "expand")
        self.assertFalse(m.view().collapsed)
        self.assertEqual((m.x, m.y), (1216, 24))
        # Dragging the mini control moves the body by exactly the same delta.
        self.assertEqual(m.control_position(), (2418, 40))
        actual = m.move_control_to(2118, 180)
        self.assertEqual(actual, (2118, 180))
        self.assertEqual((m.x, m.y), (916, 164))
        self.assertEqual(m.control_position(), (2118, 180))
        # Both remain clamped together on screen.
        self.assertEqual(m.move_control_to(-9999, -9999), (1202, 16))
        self.assertEqual((m.x, m.y), (0, 0))
        self.assertEqual(m.move_control_to(99999, 99999), (2442, 846))
        self.assertEqual((m.x, m.y), (1240, 830))
        m.move_control_to(2118, 180)
        m.pointer_down(mx, my)
        m.pointer_cancel()
        self.assertIsNone(m.view().pressed_action)
        # Body palette is charcoal + Skydive action blue; no controls live there.
        body_view = view_from_snapshot(ModeRenderingAndShellTests()._snapshot(100_000), now_wall_ms=100_000)
        body_img = render_panel(body_view, width=1320, height=610, alpha=232)
        self.assertEqual(body_img.getpixel((40, 20))[:3], INK)
        self.assertNotIn("drag", control_layout(CONTROL_WINDOW_WIDTH, CONTROL_WINDOW_HEIGHT, m.view()))
        m.click("collapse_toggle")
        persisted = json.loads(json.dumps(m.persist()))
        clone = PanelUiModel(width=m.width, height=m.height, screen_w=m.screen_w, screen_h=m.screen_h, persisted=persisted)
        self.assertTrue(clone.view().collapsed)
        self.assertEqual(clone.click("collapse_toggle")["type"], "expand")
        self.assertFalse(clone.view().collapsed)

    def _legacy_interactive_shell_reference(self):
        fresh = PanelUiModel(width=1320, height=610, screen_w=2560, screen_h=1440)
        self.assertEqual(fresh.view().messages, ())
        self.assertEqual(fresh.view().status, "○ 正在连接服务")
        m = self._agent_model()
        self.assertEqual((m.x, m.y), (1216, 24))
        self.assertEqual(m.view().mode, "agent")
        closed = control_layout(m.width, m.height, m.view())
        self.assertIn("mode_menu", closed)
        self.assertIn("collapse_toggle", closed)
        self.assertFalse(any(k.startswith("mode:") for k in closed))
        self.assertIn("drag", closed)
        cx = closed["mode_menu"][0] + 10
        cy = closed["mode_menu"][1] + 10
        self.assertEqual(m.hit(cx, cy), "mode_menu")
        evt = m.click("mode_menu")
        self.assertTrue(evt["open"])
        opened = control_layout(m.width, m.height, m.view())
        self.assertEqual(set(k for k in opened if k.startswith("mode:")), {f"mode:{x}" for x in ("debug", "reasoning", "agent", "game", "concise")})
        game_rect = opened["mode:game"]
        self.assertEqual(m.hit(game_rect[0] + 2, game_rect[1] + 2), "mode:game")
        evt = m.click("mode:game")
        self.assertEqual(evt, {"type": "mode_change", "mode": "game"})
        self.assertFalse(m.view().menu_open)
        self.assertEqual(m.view().mode, "game")
        evt = m.click("collapse_toggle")
        self.assertEqual((evt["type"], m.view().collapsed), ("collapse", True))
        compact = control_layout(m.width, m.height, m.view())
        self.assertEqual(set(compact), {"collapse_toggle"})
        self.assertIsNone(hit_action(10, 10, m.width, m.height, m.view()))
        self.assertEqual(m.click("collapse_toggle")["type"], "expand")
        self.assertFalse(m.view().collapsed)
        self.assertEqual((m.x, m.y), (1216, 24))
        self.assertEqual(m.click("drag")["type"], "drag_started")
        m.drag_to(10, 333)
        evt = m.drop()
        self.assertEqual((evt["type"], evt["edge"], m.x, m.y), ("docked", "left", 0, 333))
        self.assertEqual(m.view().docked_edge, "left")
        dock = control_layout(m.width, m.height, m.view())
        self.assertEqual(set(dock), {"restore"})
        self.assertEqual(m.hit(dock["restore"][0] + 10, dock["restore"][1] + 10), "restore")
        self.assertIsNone(m.hit(1000, 400))
        evt = m.click("restore")
        self.assertEqual(evt["type"], "restore")
        self.assertIsNone(m.view().docked_edge)
        self.assertEqual((m.x, m.y), (1216, 24))
        self.assertEqual(m.persist()["ui_revision"], m.view().ui_revision)
        m.drag_to(1220, 500)
        self.assertEqual(m.drop()["edge"], "right")
        self.assertEqual(m.x, 2560 - 1320)
        m.click("restore")
        m.drag_to(500, 1340)
        self.assertEqual(m.drop()["edge"], "bottom")
        m.click("restore")
        m.click("collapse_toggle")
        persisted = json.loads(json.dumps(m.persist()))
        clone = PanelUiModel(width=m.width, height=m.height, screen_w=m.screen_w, screen_h=m.screen_h, persisted=persisted)
        self.assertTrue(clone.view().collapsed)
        self.assertEqual(clone.click("collapse_toggle")["type"], "expand")
        self.assertFalse(clone.view().collapsed)

    def test_agent_mode_in_progress_overrides_stale_completion(self):
        data = ModeRenderingAndShellTests()._snapshot(100_000)
        data["states"].append({"seq": 9, "event_id": "new", "source": "dsh.agent", "channel": "agent.activity", "kind": "state",
                               "slot": "main", "title": "DSH Agent", "text": "正在做新任务", "data": {"status": "in_progress", "origin": "explicit_report"},
                               "received_wall_ms": 99_900, "priority": "high"})
        v = view_from_snapshot(data, now_wall_ms=100_000)
        self.assertEqual([m.label for m in v.messages], ["语音", "已完成", "进展"])
        self.assertEqual([m.seq for m in v.messages], [7, 8, 9])
        self.assertIn("正在做新任务", v.messages[-1].text)
        self.assertNotIn("已完成：", v.messages[-1].text)
        self.assertNotIn("公开判断", " ".join(m.label for m in v.messages))
        self.assertNotIn("最近一次工作", " ".join(m.label for m in v.messages))


class TrayMenuTests(unittest.TestCase):
    def test_menu_population_accepts_win32_separator_and_builds_all_rows(self):
        import ctypes
        from ctypes import wintypes

        import win32con
        import win32gui
        from agent_live_panel.tray import TrayIcon

        menu = win32gui.CreatePopupMenu()
        try:
            # Regression: None was rejected by pywin32 for MF_SEPARATOR, which
            # made the right-click WNDPROC fail before TrackPopupMenu opened.
            TrayIcon._populate_menu(win32gui, win32con, menu)
            self.assertEqual(win32gui.GetMenuItemCount(menu), 9)
            user32 = ctypes.WinDLL("user32", use_last_error=True)
            user32.GetMenuStringW.argtypes = [wintypes.HMENU, wintypes.UINT, wintypes.LPWSTR, ctypes.c_int, wintypes.UINT]
            user32.GetMenuStringW.restype = ctypes.c_int
            labels = []
            for index in range(win32gui.GetMenuItemCount(menu)):
                buffer = ctypes.create_unicode_buffer(256)
                user32.GetMenuStringW(menu, index, buffer, 256, win32con.MF_BYPOSITION)
                labels.append(buffer.value)
            self.assertEqual(labels, [
                "显示 / 收起面板", "", "Debug 诊断", "推理视图", "Agent 视图",
                "游戏视图", "简洁视图", "", "停止服务并退出",
            ])
        finally:
            win32gui.DestroyMenu(menu)

    def test_removed_tray_exit_command_is_ignored_and_stop_still_maps(self):
        from agent_live_panel.tray import TrayIcon

        actions = []
        tray = TrayIcon("test", "unused.ico", actions.append)
        tray._dispatch(20)
        tray._dispatch(21)
        self.assertEqual(actions, ["stop_service"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
