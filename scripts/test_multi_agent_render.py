"""Windowless renderer/UI acceptance for multi-Agent identities and channels.

Covers contract section 4: identity in views, snapshot/event directory
fallback, parent/child menu, third button only for multi-channel Agent mode,
local selection/persistence, independent per-channel FeedMotion lanes,
hidden-channel time progression, per-channel watchdog cursors, v1 migration
and corrupt-entry isolation.  No service, renderer process or live API is used.
"""
from __future__ import annotations

import json
import os
import sys
import tempfile
import threading
import time
import unittest
from dataclasses import replace
from pathlib import Path

# This file covers the optional mode UI retained for local builds.
os.environ["AGENT_PANEL_ENABLE_EXTRA_MODES"] = "1"

from PIL import ImageChops

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from agent_live_panel.interactive import DOCK_HIDE_MS, DOCK_REVEAL_MS, PanelUiModel
from agent_live_panel.motion import ChannelMotion, FAST_EXIT_MS, QUEUE_TTL_MS, SLOW_EXIT_MS
from agent_live_panel.render import (
    ALL_AGENTS, ALL_CHANNEL_LABEL, CHANNEL_MENU_PAGE_SIZE, CONTROL_CHANNEL_MENU_WIDTH, CONTROL_COLUMN_HEIGHT, CONTROL_COLUMN_RIGHT,
    CONTROL_MULTI_MENU_TOP, CONTROL_WINDOW_HEIGHT, CONTROL_WINDOW_WIDTH, FEED_CARD_SIDE_INSET,
    LEGACY_AGENT_ID, PanelMessage, PanelView, _all_active_events, channel_button_visible, channel_menu_items,
    channel_views_from_snapshot, control_layout, hit_action, render_controls, render_panel,
    view_from_snapshot,
)
from agent_live_panel.win_overlay import load_font
from scripts.agent_panel_overlay import AtomicJsonFile, ViewState, flush_selection_dirty, save_ui_state

T = 2_000_000


def event(seq: int, agent_id: str | None = None, name: str | None = None,
          parent: str | None = None, *, text: str | None = None,
          source: str = "dsh.agent", channel: str = "agent.activity",
          status: str = "in_progress", origin: str | None = "explicit_report",
          received: int | None = None, kind: str = "state", slot: str = "main",
          last_seen: int | None = None, data: dict | None = None,
          event_id: str | None = None) -> dict:
    payload = {"status": status}
    if origin is not None:
        payload["origin"] = origin
    if data is not None:
        payload = dict(data)
    out = {
        "seq": seq, "event_id": event_id or f"ev{seq}", "source": source, "channel": channel,
        "kind": kind, "slot": slot, "title": "", "text": text or f"公开消息 {seq}",
        "data": payload, "received_wall_ms": T - 5_000 if received is None else int(received),
    }
    if agent_id is not None:
        out["agent_id"] = agent_id
    if name is not None:
        out["agent_name"] = name
    if parent is not None:
        out["parent_agent_id"] = parent
    if last_seen is not None:
        out["last_seen_wall_ms"] = int(last_seen)
    return out


def snapshot(events: list[dict], *, agents=None, seq: int | None = None) -> dict:
    out = {
        "protocol": "agent_panel.v1", "seq": seq if seq is not None else max((int(e["seq"]) for e in events), default=0),
        "states": list(events), "recent": [],
        "sources": {"dsh.agent": {"online": True}},
    }
    if agents is not None:
        out["agents"] = agents
    return out


def encoded_watchdog_key(agent_id: str, seq: int, seen: int) -> str:
    return json.dumps(["watchdog", agent_id, int(seq), int(seen)], ensure_ascii=False, separators=(",", ":"))


def ui_for(views: dict[str, PanelView]) -> PanelUiModel:
    # Existing control/menu tests exercise an explicitly pinned overview with
    # every branch already expanded. Collapsed-by-default and expansion
    # behavior have dedicated tests below.
    channels = (views.get(ALL_AGENTS) or next(iter(views.values()), PanelView("", 0))).agent_channels
    parents = sorted({c.agent_id for c in channels if any(x.parent_agent_id == c.agent_id for x in channels)})
    ui = PanelUiModel(width=1320, height=640, screen_w=2560, screen_h=1440,
                      persisted={"agent_channel": ALL_AGENTS, "agent_channel_explicit": True,
                                 "agent_tree_expanded": parents})
    ui.update_frames(views)
    return ui


class IdentityAndDirectoryTests(unittest.TestCase):
    def test_identity_enters_messages_and_default_call_stays_overview(self):
        a = event(1, "agent-alpha-1111", "甲", text="甲的工作")
        b = event(2, "agent-bravo-2222", "乙", text="乙的工作")
        snap = snapshot([a, b])  # no agents directory: fall back to visible events
        overview = view_from_snapshot(snap, now_wall_ms=T)
        self.assertEqual(overview.selected_agent_id, "*")
        self.assertEqual([c.agent_id for c in overview.agent_channels], ["agent-alpha-1111", "agent-bravo-2222"])
        self.assertTrue(overview.show_agent_names)
        self.assertEqual([m.agent_id for m in overview.messages], ["agent-alpha-1111", "agent-bravo-2222"])
        self.assertEqual([m.agent_name for m in overview.messages], ["甲", "乙"])
        for message in overview.messages:
            decoded = json.loads(message.key)
            self.assertEqual(decoded[:2], ["message", message.agent_id])
        # Old call shape remains the complete `*` overview.
        self.assertEqual(view_from_snapshot(snap, now_wall_ms=T).messages, overview.messages)
        bravo = view_from_snapshot(snap, now_wall_ms=T, selected_agent_id="agent-bravo-2222")
        self.assertEqual(bravo.selected_agent_id, "agent-bravo-2222")
        self.assertEqual([m.agent_id for m in bravo.messages], ["agent-bravo-2222"])
        self.assertEqual(view_from_snapshot(snap, now_wall_ms=T, selected_agent_id="missing").selected_agent_id, "*")

    def test_single_channel_legacy_or_one_real_agent_keeps_two_button_pixels(self):
        legacy_event = event(1, text="同一句公开进展")
        solo_event = event(1, "solo-agent-1234", "独行者", text="同一句公开进展")
        legacy = view_from_snapshot(snapshot([legacy_event]), now_wall_ms=T)
        solo = view_from_snapshot(snapshot([solo_event]), now_wall_ms=T)
        self.assertEqual([c.agent_id for c in legacy.agent_channels], [LEGACY_AGENT_ID])
        self.assertEqual([c.agent_id for c in solo.agent_channels], ["solo-agent-1234"])
        self.assertFalse(legacy.show_agent_names)
        self.assertFalse(solo.show_agent_names)
        for view in (legacy, solo):
            layout = control_layout(CONTROL_WINDOW_WIDTH, CONTROL_WINDOW_HEIGHT, view)
            self.assertEqual(set(layout), {"collapse_toggle", "mode_menu"})
            self.assertEqual(layout["collapse_toggle"], (117, 5, 151, 35))
            self.assertEqual(layout["mode_menu"], (117, 39, 151, 69))
            controls = render_controls(view)
            self.assertEqual(controls.getchannel("A").getbbox(), (117, 5, 152, 70))
        self.assertIsNone(ImageChops.difference(render_controls(legacy), render_controls(solo)).getbbox())
        self.assertIsNone(ImageChops.difference(
            render_panel(legacy, width=1080, height=640), render_panel(solo, width=1080, height=640)).getbbox(),
            "a single real identity must keep the identity-less legacy pixels")
        # Even an explicit selection cannot create a chooser when only one exists.
        forced = view_from_snapshot(snapshot([solo_event]), now_wall_ms=T, selected_agent_id="solo-agent-1234")
        self.assertEqual((forced.selected_agent_id, forced.messages), ("*", solo.messages))

    def test_directory_shapes_forward_parent_and_non_agent_sources(self):
        # List directory includes a parent with no event of its own (forward ref).
        agents_list = [
            {"id": "root-000001", "name": "总指挥", "parent_agent_id": None, "online": True, "last_wall_ms": 99},
            {"id": "child-000002", "name": "侦察员", "parent_agent_id": "root-000001",
             "online": False, "presence": "offline", "last_wall_ms": 98},
        ]
        events = [
            event(1, "child-000002", "侦察员", "root-000001", text="侦察中"),
            event(2, None, source="voice.stt", channel="voice.transcript", text="语音不该进入Agent频道", status=""),
            event(3, None, source="nitrogen.game", channel="game.action", text="游戏实况", status=""),
            event(4, None, source="agent.panel", channel="system.mode", text="模式事件", status=""),
        ]
        views = channel_views_from_snapshot(snapshot(events, agents=agents_list), now_wall_ms=T)
        overview = views["*"]
        self.assertEqual([c.agent_id for c in overview.agent_channels], ["root-000001", "child-000002"])
        root, child = overview.agent_channels
        self.assertEqual((root.depth, root.parent_agent_id, root.root_agent_id, root.online),
                         (0, None, "root-000001", True))
        self.assertEqual((child.depth, child.parent_agent_id, child.root_agent_id, child.online, child.presence),
                         (1, "root-000001", "root-000001", False, "offline"))
        self.assertEqual([m.seq for m in views["child-000002"].messages], [1])
        self.assertEqual(views["root-000001"].messages, ())
        self.assertNotIn(LEGACY_AGENT_ID, views)
        # Agent-mode overview keeps its old semantic+voice rule; game/system
        # events are not silently turned into Agent channel content.
        self.assertEqual([m.seq for m in overview.messages], [1, 2])

        # Mapping shape and an event-only child with a forward-referenced parent.
        mapping = {"kid-000003": {"agent_name": "子级", "parent": "parent-000009",
                                  "presence": "running", "online": True}}
        mapped = channel_views_from_snapshot(
            snapshot([event(5, "kid-000003", "子级", "parent-000009", text="子级报告")], agents=mapping),
            now_wall_ms=T)
        self.assertEqual([c.agent_id for c in mapped["*"].agent_channels], ["parent-000009", "kid-000003"])
        self.assertEqual(mapped["*"].agent_channels[0].name, "Agent parent-0")
        self.assertEqual(mapped["*"].agent_channels[1].depth, 1)
        self.assertEqual([m.seq for m in mapped["kid-000003"].messages], [5])
        # Even a directory-only child referencing an unregistered forward
        # parent still renders as an indented child of a root placeholder.
        directory_only = channel_views_from_snapshot(snapshot([], agents=[
            {"id": "kid-only", "name": "Kid", "parent_agent_id": "future-parent"}]))
        self.assertEqual([c.agent_id for c in directory_only["*"].agent_channels],
                         ["future-parent", "kid-only"])
        self.assertEqual([c.depth for c in directory_only["*"].agent_channels], [0, 1])

    def test_filter_before_capacity_gives_each_agent_its_own_newest_three(self):
        events = []
        for i in range(1, 5):  # older A reports
            events.append(event(i, "agent-A", "甲", received=T - 10_000 + i * 100, text=f"甲{i}"))
        for i in range(5, 9):  # newer B reports
            events.append(event(i, "agent-B", "乙", received=T - 3_000 + i * 100, text=f"乙{i}"))
        events.append(event(9, text="旧数据", received=T - 500))
        events.append(event(10, None, source="voice.stt", channel="voice.transcript",
                            text="新鲜语音", status="", received=T - 100))
        views = channel_views_from_snapshot(snapshot(events), now_wall_ms=T)
        self.assertEqual([m.seq for m in views["agent-A"].messages], [2, 3, 4])
        self.assertEqual([m.seq for m in views["agent-B"].messages], [6, 7, 8])
        self.assertEqual([m.seq for m in views[LEGACY_AGENT_ID].messages], [9])
        self.assertEqual([m.seq for m in views["*"].messages], [8, 9, 10])
        self.assertTrue(all(m.agent_id == "agent-A" for m in views["agent-A"].messages))
        self.assertTrue(all(m.agent_id == "agent-B" for m in views["agent-B"].messages))
        self.assertNotIn("新鲜语音", " ".join(m.text for m in views["agent-A"].messages))
        self.assertIn("新鲜语音", " ".join(m.text for m in views["*"].messages))

    def test_game_hides_watchdog_pulses_even_when_empty_but_keeps_terminal_reports(self):
        pulses = [
            event(6, "A", origin="runtime_watchdog", slot="runtime", last_seen=T),
            event(7, "B", channel="agent.plan", origin="runtime_watchdog"),
            event(8, source="nitrogen.game", channel="game.action", origin="runtime_watchdog"),
        ]
        empty = view_from_snapshot(snapshot(pulses), now_wall_ms=T, mode_override="game")
        self.assertEqual(empty.messages, ())
        self.assertIsNone(empty.watchdog)

        reports = [
            event(1, "A", origin="explicit_report"),
            event(2, "B", channel="agent.result", origin="runtime_watchdog", status="unreported"),
            event(3, "A", channel="agent.result", origin="runtime_watchdog", status=""),
            event(4, "B", origin="runtime_watchdog", status="blocked"),
            event(5, "A", channel="agent.plan", origin="explicit_report"),
        ]
        game = view_from_snapshot(snapshot(reports + pulses), now_wall_ms=T, mode_override="game")
        self.assertEqual([m.seq for m in game.messages], [1, 2, 3, 4, 5])
        self.assertEqual(game.messages[1].status, "unreported")
        self.assertIsNone(game.watchdog)

    def test_overview_fallback_and_watchdog_share_one_last_seen_seq_winner(self):
        base = T
        # A has the newer receipt/seq but older last_seen; B has older receipt
        # yet the newer accepted heartbeat. Both selectors must choose B.
        pulse_a = event(101, "agent-A", "甲", text="正在处理当前任务。",
                        origin="runtime_watchdog", received=base - 5_000,
                        last_seen=base - 500, slot="runtime")
        pulse_b = event(102, "agent-B", "乙", text="正在处理当前任务。",
                        origin="runtime_watchdog", received=base - 9_000,
                        last_seen=base - 100, slot="runtime")
        snap = snapshot([pulse_a, pulse_b])
        views = channel_views_from_snapshot(snap, now_wall_ms=base)
        overview = views["*"]
        self.assertEqual([message.seq for message in overview.messages], [102])
        self.assertEqual(overview.watchdog.seq, 102)
        self.assertEqual(overview.watchdog.key, overview.messages[0].key)
        self.assertEqual([message.seq for message in views["agent-A"].messages], [101])
        self.assertEqual(views["agent-A"].watchdog.seq, 101)
        self.assertEqual([message.seq for message in views["agent-B"].messages], [102])
        self.assertEqual(views["agent-B"].watchdog.seq, 102)

        # A later accepted refresh for A wins by last_seen; in the shared
        # overview lane B's generic is replaced rather than refreshed.
        pulse_a2 = event(103, "agent-A", "甲", text="正在处理当前任务。",
                         origin="runtime_watchdog", received=base - 5_000,
                         last_seen=base + 1_000, slot="runtime")
        views2 = channel_views_from_snapshot(snapshot([pulse_a, pulse_b, pulse_a2]), now_wall_ms=base + 1_000)
        self.assertEqual([message.seq for message in views2["*"].messages], [103])
        self.assertEqual(views2["*"].watchdog.seq, 103)
        cm = ChannelMotion()
        frames = cm.update_views(views, base)
        for lane in ("*", "agent-A", "agent-B"):
            self.assertEqual(cm.lane(lane).total_arrivals, 1, lane)
            self.assertEqual(frames[lane].messages[-1].seq, views[lane].messages[-1].seq)
        overview_lane = cm.lane("*")
        frames2 = cm.update_views(views2, base + 1_000)
        self.assertEqual([message.seq for message in frames2["*"].messages], [103])
        self.assertEqual(overview_lane.total_arrivals, 2)
        self.assertEqual(overview_lane.total_pushed, 1)
        old_b = next(entry for entry in overview_lane.entries if entry.message.seq == 102)
        self.assertEqual(old_b.phase, "pushed")
        self.assertEqual(cm.watchdog_resume_states()["*"],
                         {"seq": 103, "received_wall_ms": base - 5_000,
                          "age_anchor_ms": base + 1_000})
        self.assertEqual([message.seq for message in frames2["agent-A"].messages], [103])
        self.assertEqual([message.seq for message in frames2["agent-B"].messages], [102])

        # Equal last_seen is broken deterministically by seq in both selectors.
        pulse_a_tie = event(105, "agent-A", "甲", text="正在处理当前任务。",
                            origin="runtime_watchdog", received=base - 7_000,
                            last_seen=base - 100, slot="runtime")
        tied = channel_views_from_snapshot(snapshot([pulse_a, pulse_b, pulse_a_tie]),
                                           now_wall_ms=base)
        self.assertEqual([message.seq for message in tied["*"].messages], [105])
        self.assertEqual(tied["*"].watchdog.seq, 105)
        self.assertEqual([message.seq for message in tied["agent-A"].messages], [105])
        self.assertEqual(tied["agent-A"].watchdog.seq, 105)

    def test_reserved_all_channel_label_disambiguates_real_agent_name(self):
        agents = [{"id": "root-all-1234", "name": "全部", "online": True}]
        events = [event(1, "root-all-1234", "全部", text="真实 Agent 的消息")]
        overview = channel_views_from_snapshot(snapshot(events, agents=agents),
                                               now_wall_ms=T)["*"]
        items = channel_menu_items(overview)
        self.assertEqual((items[0].key, items[0].label), ("*", ALL_CHANNEL_LABEL))
        real = items[1]
        self.assertEqual(real.key, "root-all-1234")
        self.assertNotEqual(real.label, items[0].label)
        self.assertIn("全部", real.label)
        self.assertTrue(real.label.startswith("root"))
        self.assertEqual(len({item.label for item in items}), len(items))
        # A non-conflicting real name keeps its plain label.
        normal_agents = [{"id": "root-normal-1", "name": "普通成员", "online": True}]
        normal = channel_views_from_snapshot(snapshot(events, agents=normal_agents),
                                             now_wall_ms=T)["*"]
        self.assertEqual(channel_menu_items(normal)[1].label, "普通成员")

    def test_message_and_watchdog_keys_are_unambiguous_when_agent_ids_contain_colons(self):
        first = event(1, "a:b", "甲", text="第一条", event_id="c")
        second = event(2, "a", "乙", text="第二条", event_id="b:c")
        overview = view_from_snapshot(snapshot([first, second]), now_wall_ms=T)
        keys = [message.key for message in overview.messages]
        self.assertEqual(len(set(keys)), 2)
        self.assertNotIn("a:b:c", keys)
        self.assertEqual([json.loads(key) for key in keys],
                         [["message", "a:b", "c"], ["message", "a", "b:c"]])

        legacy = event(3, None, text="旧事件", event_id="legacy:raw")
        legacy_view = view_from_snapshot(snapshot([legacy]), now_wall_ms=T)
        self.assertEqual(legacy_view.messages[0].key, "legacy:raw")

        pulse = event(4, "agent:colon", "带冒号", text="正在处理当前任务。",
                      origin="runtime_watchdog", received=T - 5_000,
                      last_seen=T - 200, slot="runtime")
        pulse_view = view_from_snapshot(snapshot([pulse]), now_wall_ms=T)
        self.assertEqual(pulse_view.messages[0].key, encoded_watchdog_key("agent:colon", 4, T - 200))
        self.assertFalse(pulse_view.messages[0].key.startswith("watchdog:"))

        legacy_pulse = event(5, None, text="正在处理当前任务。", origin="runtime_watchdog",
                             received=T - 5_000, last_seen=T - 100, slot="runtime")
        legacy_pulse_view = view_from_snapshot(snapshot([legacy_pulse]), now_wall_ms=T)
        self.assertEqual(legacy_pulse_view.messages[0].key, f"watchdog:5:{T - 100}")

    def test_all_active_events_merges_agent_recent_buckets_and_dedups_by_id_or_seq(self):
        a_events = [event(i, "agent-A", "甲", kind="event", received=T - 5_000 + i,
                          text=f"甲{i}") for i in (1, 2, 3)]
        b_events = [event(i, "agent-B", "乙", kind="event", received=T - 5_000 + i,
                          text=f"乙{i}") for i in (4, 5, 6)]
        duplicate_without_id = {key: value for key, value in a_events[0].items() if key != "event_id"}
        duplicate_same_seq = dict(b_events[-1], event_id="copy-with-another-id")
        snap = {
            "protocol": "agent_panel.v1", "seq": 6, "sources": {},
            "states": [],
            "recent": a_events + [duplicate_without_id],
            "agent_recent": {
                "agent-A": a_events,
                "agent-B": b_events + [duplicate_same_seq],
            },
        }
        merged = _all_active_events(snap)
        self.assertEqual([item["seq"] for item in merged], [1, 2, 3, 4, 5, 6])
        views = channel_views_from_snapshot(snap, now_wall_ms=T)
        self.assertEqual([message.seq for message in views["agent-A"].messages], [1, 2, 3])
        self.assertEqual([message.seq for message in views["agent-B"].messages], [4, 5, 6])

        # Flat list shape and absent/None old-backend shape are tolerated.
        flat = dict(snap, states=[], recent=[], agent_recent=b_events)
        flat_views = channel_views_from_snapshot(flat, now_wall_ms=T)
        self.assertEqual([message.seq for message in flat_views["agent-B"].messages], [4, 5, 6])
        absent = dict(snap)
        absent["agent_recent"] = None
        absent_views = channel_views_from_snapshot(absent, now_wall_ms=T)
        self.assertEqual([message.seq for message in absent_views["agent-A"].messages], [1, 2, 3])
        self.assertNotIn("agent-B", absent_views)

    def test_explicit_identity_from_other_adapters_enters_agent_feed_and_watchdog(self):
        report = event(1, "agent-C", "丙", source="other.adapter", text="外部适配器报告")
        pulse = event(2, "agent-C", "丙", source="other.adapter", text="正在处理当前任务。",
                      origin="runtime_watchdog", received=T - 5_000,
                      last_seen=T - 1_000, slot="runtime")
        orphan = event(3, None, source="other.adapter", text="匿名外部消息")
        malformed = event(4, "bad id!", source="other.adapter", text="非法身份消息")
        views = channel_views_from_snapshot(snapshot([report, pulse, orphan, malformed]),
                                            now_wall_ms=T)
        self.assertIn("agent-C", views)
        self.assertEqual([message.seq for message in views["agent-C"].messages], [1])
        self.assertEqual(views["agent-C"].watchdog.seq, 2)
        self.assertNotIn("匿名外部消息", " ".join(message.text for message in views["*"].messages))
        self.assertNotIn("非法身份消息", " ".join(message.text for message in views["*"].messages))
        only_pulse = channel_views_from_snapshot(snapshot([pulse]), now_wall_ms=T)
        self.assertEqual([message.seq for message in only_pulse["agent-C"].messages], [2])
        self.assertEqual(only_pulse["agent-C"].watchdog.seq, 2)
        legacy = event(5, None, text="旧 dsh.agent 仍进入 legacy")
        legacy_views = channel_views_from_snapshot(snapshot([legacy]), now_wall_ms=T)
        self.assertEqual([message.seq for message in legacy_views[LEGACY_AGENT_ID].messages], [5])


class ControlMenuTests(unittest.TestCase):
    def _multi_views(self):
        agents = [
            {"id": "root-000001", "name": "总指挥", "parent_agent_id": None, "online": True},
            {"id": "child-shared-aaaa", "name": "侦察员", "parent_agent_id": "root-000001", "online": True},
            {"id": "child-shared-bbbb", "name": "侦察员", "parent_agent_id": "root-000001", "online": False},
            {"id": "root-000002", "name": "分析员", "parent_agent_id": None, "online": True},
        ]
        for i in range(1, 10):
            agents.append({"id": f"extra-{i:04d}-xxxx", "name": f"成员{i}", "parent_agent_id": None,
                           "online": bool(i % 2)})
        events = [event(1, agents[0]["id"], "总指挥", text="根报告"),
                  event(2, agents[1]["id"], "侦察员", "root-000001", text="甲报告"),
                  event(3, agents[2]["id"], "侦察员", "root-000001", text="乙报告"),
                  event(4, agents[3]["id"], "分析员", text="分析报告")]
        return channel_views_from_snapshot(snapshot(events, agents=agents), now_wall_ms=T)

    def test_third_button_only_in_multi_agent_mode_and_menus_are_mutually_exclusive(self):
        views = self._multi_views()
        ui = ui_for(views)
        view = ui.view()
        self.assertTrue(channel_button_visible(view))
        layout = control_layout(CONTROL_WINDOW_WIDTH, CONTROL_WINDOW_HEIGHT, view)
        self.assertEqual(layout["collapse_toggle"], (117, 5, 151, 35))
        self.assertEqual(layout["mode_menu"], (117, 39, 151, 69))
        self.assertEqual(layout["channel_menu"], (117, 73, 151, 103))
        self.assertFalse(any(k.startswith(("mode:", "channel:")) for k in layout))
        self.assertEqual(ui.click("channel_menu"), {"type": "channel_menu", "open": True})
        self.assertTrue(ui.view().channel_menu_open)
        self.assertFalse(ui.view().menu_open)
        channel_open = control_layout(CONTROL_WINDOW_WIDTH, CONTROL_WINDOW_HEIGHT, ui.view())
        self.assertTrue(any(k.startswith("channel:") for k in channel_open))
        self.assertFalse(any(k.startswith("mode:") for k in channel_open))
        # Opening mode closes channel menu; reopening channel closes mode menu.
        self.assertEqual(ui.click("mode_menu"), {"type": "menu", "open": True})
        self.assertTrue(ui.view().menu_open)
        self.assertFalse(ui.view().channel_menu_open)
        mode_open = control_layout(CONTROL_WINDOW_WIDTH, CONTROL_WINDOW_HEIGHT, ui.view())
        self.assertEqual(set(k for k in mode_open if k.startswith("mode:")),
                         {f"mode:{m}" for m in ("debug", "reasoning", "agent", "game", "concise")})
        self.assertFalse(any(k.startswith("channel:") for k in mode_open))
        for action, rect in mode_open.items():
            self.assertTrue(0 <= rect[0] < rect[2] <= CONTROL_WINDOW_WIDTH, (action, rect))
            self.assertTrue(0 <= rect[1] < rect[3] <= CONTROL_WINDOW_HEIGHT, (action, rect))
        self.assertGreaterEqual(mode_open["mode:debug"][1], layout["channel_menu"][3] + 4,
                                "multi-channel mode menu clears the third button")
        self.assertEqual(ui.click("channel_menu"), {"type": "channel_menu", "open": True})
        self.assertFalse(ui.view().menu_open)
        self.assertTrue(ui.view().channel_menu_open)
        # Local slice selection never changes mode or returns a mode lease event.
        before_mode = ui.view().mode
        point = self._center(control_layout(CONTROL_WINDOW_WIDTH, CONTROL_WINDOW_HEIGHT, ui.view())["channel:child-shared-aaaa"])
        self.assertEqual(ui.pointer_down(*point), "channel:child-shared-aaaa")
        selected = ui.pointer_up(*point)
        self.assertEqual(selected, {"type": "channel_change", "channel": "child-shared-aaaa"})
        self.assertEqual(ui.view().mode, before_mode)
        self.assertIsNone(ui.mode_override)
        self.assertEqual(ui.view().selected_agent_id, "child-shared-aaaa")
        self.assertEqual([m.seq for m in ui.view().messages], [2])
        self.assertFalse(ui.view().channel_menu_open)
        # Reasoning mode hides the channel button and ignores channel clicks.
        self.assertEqual(ui.click("mode:reasoning"), {"type": "mode_change", "mode": "reasoning"})
        self.assertFalse(channel_button_visible(ui.view()))
        self.assertNotIn("channel_menu", control_layout(CONTROL_WINDOW_WIDTH, CONTROL_WINDOW_HEIGHT, ui.view()))
        self.assertIsNone(ui.click("channel_menu"))
        self.assertEqual(ui.view().selected_agent_id, "child-shared-aaaa")
        for other_mode in ("game", "concise", "debug"):
            self.assertEqual(ui.click(f"mode:{other_mode}")["type"], "mode_change")
            self.assertFalse(channel_button_visible(ui.view()), other_mode)
            self.assertNotIn("channel_menu", control_layout(CONTROL_WINDOW_WIDTH, CONTROL_WINDOW_HEIGHT, ui.view()))
        self.assertEqual(ui.click("mode:agent"), {"type": "mode_change", "mode": "agent"})
        self.assertIn("channel_menu", control_layout(CONTROL_WINDOW_WIDTH, CONTROL_WINDOW_HEIGHT, ui.view()))
        self.assertEqual(ui.view().selected_agent_id, "child-shared-aaaa")

    @staticmethod
    def _center(rect):
        return (rect[0] + rect[2]) // 2, (rect[1] + rect[3]) // 2

    def test_tree_order_duplicate_name_short_ids_status_dots_and_hit_pixels(self):
        views = self._multi_views()
        ui = ui_for(views)
        view = ui.view()
        items = channel_menu_items(view)
        self.assertEqual(items[0].key, "*")
        keys = [item.key for item in items]
        root_index = keys.index("root-000001")
        a_index = keys.index("child-shared-aaaa")
        b_index = keys.index("child-shared-bbbb")
        self.assertLess(root_index, a_index)
        self.assertLess(a_index, b_index)
        self.assertEqual((items[root_index].depth, items[a_index].depth, items[b_index].depth), (0, 1, 1))
        label_a, label_b = items[a_index].label, items[b_index].label
        self.assertNotEqual(label_a, label_b, "duplicate display names must be disambiguated by short id")
        self.assertIn("侦察员", label_a)
        self.assertIn("侦察员", label_b)
        self.assertNotIn("child-shared-aaaa", label_a)
        self.assertEqual(items[root_index].online, True)
        self.assertEqual(items[b_index].online, False)
        self.assertEqual(ui.click("channel_menu"), {"type": "channel_menu", "open": True})
        layout = control_layout(CONTROL_WINDOW_WIDTH, CONTROL_WINDOW_HEIGHT, ui.view())
        for action, rect in layout.items():
            self.assertTrue(0 <= rect[0] < rect[2] <= CONTROL_WINDOW_WIDTH, (action, rect))
            self.assertTrue(0 <= rect[1] < rect[3] <= CONTROL_WINDOW_HEIGHT, (action, rect))
        root_rect = layout["channel:root-000001"]
        a_rect = layout["channel:child-shared-aaaa"]
        b_rect = layout["channel:child-shared-bbbb"]
        self.assertEqual(a_rect[0], root_rect[0])
        img = render_controls(ui.view())
        self.assertEqual(img.size, (160, 264))
        # Status dots are painted at the left of each row with different colors.
        cy_root = (root_rect[1] + root_rect[3]) // 2
        cy_b = (b_rect[1] + b_rect[3]) // 2
        online_px = img.getpixel((root_rect[0] + 9, cy_root))
        offline_px = img.getpixel((b_rect[0] + 9, cy_b))
        self.assertEqual(online_px[:3], (126, 234, 170))
        self.assertEqual(offline_px[:3], (116, 126, 143))
        self.assertGreater(online_px[3], 200)
        self.assertGreater(offline_px[3], 200)
        # Indented child starts to the right of its root's text origin.
        controls_box = img.getchannel("A").getbbox()
        self.assertGreaterEqual(controls_box[0], 0)
        self.assertLessEqual(controls_box[2], CONTROL_WINDOW_WIDTH)
        self.assertLessEqual(controls_box[3], CONTROL_WINDOW_HEIGHT)

    def test_tree_collapses_subagents_by_default_and_toggles_level_by_level(self):
        agents = [
            {"id": "root-busy", "name": "活跃会话", "parent_agent_id": None, "online": True, "last_wall_ms": T + 100},
            {"id": "root-recent", "name": "最近会话", "parent_agent_id": None, "online": False, "last_wall_ms": T + 50},
            {"id": "child-one", "name": "子代理一", "parent_agent_id": "root-busy", "online": True, "last_wall_ms": T + 90},
            {"id": "grand-one", "name": "孙代理", "parent_agent_id": "child-one", "online": False, "last_wall_ms": T + 80},
            {"id": "child-two", "name": "子代理二", "parent_agent_id": "root-busy", "online": False, "last_wall_ms": T + 40},
            {"id": "root-old", "name": "过期会话", "parent_agent_id": None, "online": False, "last_wall_ms": T - 100},
        ]
        events = [event(i + 1, a["id"], a["name"], a.get("parent_agent_id"), text=a["name"] + "消息")
                  for i, a in enumerate(agents)]
        views = channel_views_from_snapshot(snapshot(events, agents=agents), now_wall_ms=T + 200)
        ui = PanelUiModel(width=1320, height=640, screen_w=2560, screen_h=1440,
                          persisted={"agent_channel": ALL_AGENTS, "agent_channel_explicit": True})
        ui.update_frames(views)
        items = channel_menu_items(ui.view())
        self.assertEqual([i.key for i in items], ["*", "root-busy", "root-recent", "root-old"])
        parent = items[1]
        self.assertEqual((parent.has_children, parent.expanded), (True, False))
        self.assertEqual((items[2].has_children, items[3].has_children), (False, False))

        self.assertEqual(ui.click("channel_menu"), {"type": "channel_menu", "open": True})
        first_page = control_layout(CONTROL_WINDOW_WIDTH, CONTROL_WINDOW_HEIGHT, ui.view())
        self.assertIn("tree_toggle:root-busy", first_page)
        self.assertIn("channel:root-busy", first_page)
        self.assertNotIn("channel:child-one", first_page)
        self.assertNotIn("channel:grand-one", first_page)
        # The arrow sub-zone wins hit-testing over the row body but stays small.
        toggle = first_page["tree_toggle:root-busy"]
        row = first_page["channel:root-busy"]
        self.assertEqual((toggle[1], toggle[3]), (row[1], row[3]))
        self.assertEqual(hit_action((toggle[0] + toggle[2]) // 2, (toggle[1] + toggle[3]) // 2,
                                    CONTROL_WINDOW_WIDTH, CONTROL_WINDOW_HEIGHT, ui.view()),
                         "tree_toggle:root-busy")
        self.assertEqual(hit_action(row[0] + 8, (row[1] + row[3]) // 2,
                                    CONTROL_WINDOW_WIDTH, CONTROL_WINDOW_HEIGHT, ui.view()),
                         "channel:root-busy")

        # Expand only the first level: immediate children appear, grandchildren stay out.
        self.assertEqual(ui.click("tree_toggle:root-busy"),
                         {"type": "channel_tree_toggle", "channel": "root-busy", "expanded": True})
        items = channel_menu_items(ui.view())
        keys = [item.key for item in items]
        self.assertEqual(keys, ["*", "root-busy", "child-one", "child-two", "root-recent", "root-old"])
        child = next(item for item in items if item.key == "child-one")
        self.assertEqual((child.depth, child.has_children, child.expanded), (1, True, False))
        self.assertNotIn("grand-one", keys)
        self.assertTrue(ui.view().channel_menu_open)
        self.assertIn("tree_toggle:child-one", control_layout(
            CONTROL_WINDOW_WIDTH, CONTROL_WINDOW_HEIGHT, ui.view()))

        # Expand the next level independently; grandchildren now take rows.
        self.assertEqual(ui.click("tree_toggle:child-one")["expanded"], True)
        keys = [item.key for item in channel_menu_items(ui.view())]
        self.assertEqual(keys, ["*", "root-busy", "child-one", "grand-one", "child-two", "root-recent", "root-old"])
        self.assertEqual(ui.persist()["agent_tree_expanded"], ["child-one", "root-busy"])
        # Expansion state survives a restart while the ancestor path is still open.
        saved = json.loads(json.dumps(ui.persist()))
        clone = PanelUiModel(width=1320, height=640, screen_w=2560, screen_h=1440, persisted=saved)
        clone.update_frames(views)
        clone.click("channel_menu")
        self.assertIn("grand-one", [item.key for item in channel_menu_items(clone.view())])
        # Collapsing the root hides every descendant row without touching selection.
        self.assertEqual(ui.click("tree_toggle:root-busy"),
                         {"type": "channel_tree_toggle", "channel": "root-busy", "expanded": False})
        self.assertEqual([item.key for item in channel_menu_items(ui.view())],
                         ["*", "root-busy", "root-recent", "root-old"])
        self.assertTrue(ui.view().channel_menu_open)

        # A selected subagent auto-reveals its ancestor path even if collapsed.
        selected_child = PanelUiModel(width=1320, height=640, screen_w=2560, screen_h=1440,
                                      persisted={"agent_channel": "child-one", "agent_channel_explicit": True,
                                                 "agent_tree_expanded": []})
        selected_child.update_frames(views)
        selected_child.click("channel_menu")
        self.assertIn("child-one", [item.key for item in channel_menu_items(selected_child.view())])
        self.assertEqual(selected_child.view().channel_menu_expanded, ("root-busy",))

    def test_active_and_recent_roots_lead_first_page_for_quick_session_switching(self):
        agents = [
            {"id": "old-a", "name": "旧会话甲", "parent_agent_id": None, "online": False, "last_wall_ms": T - 900_000},
            {"id": "old-b", "name": "旧会话乙", "parent_agent_id": None, "online": False, "last_wall_ms": T - 800_000},
            {"id": "old-c", "name": "旧会话丙", "parent_agent_id": None, "online": False, "last_wall_ms": T - 700_000},
            {"id": "old-d", "name": "旧会话丁", "parent_agent_id": None, "online": False, "last_wall_ms": T - 600_000},
            {"id": "recent-y", "name": "最近活跃", "parent_agent_id": None, "online": False, "last_wall_ms": T + 50},
            {"id": "recent-x", "name": "次近活跃", "parent_agent_id": None, "online": False, "last_wall_ms": T + 10},
            {"id": "active-z", "name": "当前活跃", "parent_agent_id": None, "online": True, "last_wall_ms": T + 100},
        ]
        events = [event(i + 1, a["id"], a["name"], text=a["name"] + "消息") for i, a in enumerate(agents)]
        views = channel_views_from_snapshot(snapshot(events, agents=agents), now_wall_ms=T + 200)
        ui = PanelUiModel(width=1320, height=640, screen_w=2560, screen_h=1440)
        ui.update_frames(views)
        view = ui.view()
        self.assertEqual(view.selected_agent_id, "active-z")
        items = channel_menu_items(view)
        self.assertEqual([item.key for item in items[:5]], ["*", "active-z", "recent-y", "recent-x", "old-d"])
        self.assertEqual(items[1].online, True)
        self.assertEqual(ui.click("channel_menu"), {"type": "channel_menu", "open": True})
        view = ui.view()
        self.assertEqual(view.channel_page, 0)
        first_page = control_layout(CONTROL_WINDOW_WIDTH, CONTROL_WINDOW_HEIGHT, view)
        self.assertIn("channel:active-z", first_page)
        self.assertIn("channel:recent-y", first_page)
        self.assertNotIn("channel:old-c", first_page)

    def test_channel_menu_pages_long_trees_inside_canvas_and_reopens_on_selected_page(self):
        views = self._multi_views()
        ui = ui_for(views)
        total_items = len(channel_menu_items(ui.view()))
        pages = (total_items + CHANNEL_MENU_PAGE_SIZE - 1) // CHANNEL_MENU_PAGE_SIZE
        self.assertGreater(pages, 1)
        self.assertEqual(ui.click("channel_menu")["open"], True)
        seen: list[str] = []
        visited_pages = []
        for page in range(pages):
            view = ui.view()
            self.assertEqual(view.channel_page, page)
            layout = control_layout(CONTROL_WINDOW_WIDTH, CONTROL_WINDOW_HEIGHT, view)
            rows = [k for k in layout if k.startswith("channel:")]
            self.assertLessEqual(len(rows), CHANNEL_MENU_PAGE_SIZE)
            self.assertGreaterEqual(len(rows), 1)
            for action, rect in layout.items():
                self.assertTrue(0 <= rect[0] < rect[2] <= CONTROL_WINDOW_WIDTH, (action, rect))
                self.assertTrue(0 <= rect[1] < rect[3] <= CONTROL_WINDOW_HEIGHT, (action, rect))
            # Menu expands left of the column and stays below the third button.
            for row in rows:
                self.assertLessEqual(layout[row][2], CONTROL_COLUMN_RIGHT)
                self.assertGreaterEqual(layout[row][0], CONTROL_COLUMN_RIGHT - CONTROL_CHANNEL_MENU_WIDTH)
                self.assertGreaterEqual(layout[row][1], CONTROL_MULTI_MENU_TOP)
            seen.extend(row[len("channel:"):] for row in rows)
            visited_pages.append(page)
            if page < pages - 1:
                self.assertIn("channel_page:next", layout)
                self.assertIn("channel_page:prev", layout)
                self.assertEqual(ui.click("channel_page:next"), {"type": "channel_page", "page": page + 1})
            else:
                # Boundary controls are drawn muted and clamp the page.
                self.assertIn("channel_page:next", layout)
                self.assertIn("channel_page:prev", layout)
        self.assertEqual(visited_pages, list(range(pages)))
        self.assertEqual(seen, [item.key for item in channel_menu_items(ui.view())])
        self.assertEqual(ui.click("channel_page:next")["page"], pages - 1, "next clamps at last page")
        last_key = seen[-1]
        self.assertNotEqual(last_key, "*")
        self.assertEqual(ui.click(f"channel:{last_key}")["channel"], last_key)
        self.assertEqual(ui.view().selected_agent_id, last_key)
        self.assertFalse(ui.view().channel_menu_open)
        # Reopening jumps to the page containing the selected stable id.
        ui.click("channel_menu")
        self.assertEqual(ui.view().channel_page, (total_items - 1) // CHANNEL_MENU_PAGE_SIZE)
        opened = control_layout(CONTROL_WINDOW_WIDTH, CONTROL_WINDOW_HEIGHT, ui.view())
        self.assertIn(f"channel:{last_key}", opened)
        rendered = render_controls(ui.view())
        self.assertEqual(rendered.size, (CONTROL_WINDOW_WIDTH, CONTROL_WINDOW_HEIGHT))
        self.assertIsNotNone(rendered.getbbox())
        self.assertLessEqual(rendered.getchannel("A").getbbox()[3], CONTROL_WINDOW_HEIGHT)


class PersistenceAndViewStateTests(unittest.TestCase):
    @staticmethod
    def _views(names=None, ids=("agent-A", "agent-B")):
        names = names or {aid: aid[-1] for aid in ids}
        events = [event(1, ids[0], names[ids[0]], text="甲的进展"),
                  event(2, ids[1], names[ids[1]], text="乙的进展")]
        return channel_views_from_snapshot(snapshot(events), now_wall_ms=T)

    def test_ui_selection_persists_across_rename_and_falls_back_when_invalid(self):
        views = self._views()
        ui = ui_for(views)
        self.assertEqual(ui.click("channel:agent-A")["type"], "channel_change")
        persisted = json.loads(json.dumps(ui.persist()))
        self.assertEqual(persisted["agent_channel"], "agent-A")
        clone = PanelUiModel(width=1320, height=640, screen_w=2560, screen_h=1440, persisted=persisted)
        renamed = self._views({"agent-A": "甲的新名字", "agent-B": "B"})
        clone.update_frames(renamed)
        self.assertEqual(clone.view().selected_agent_id, "agent-A", "rename keeps stable-id selection")
        self.assertEqual([m.text for m in clone.view().messages], ["甲的进展"])
        self.assertIn("甲的新名字", [c.name for c in clone.view().agent_channels])
        # Disappearance while another channel still exists falls back to overview.
        only_b = channel_views_from_snapshot(snapshot([event(2, "agent-B", "B", text="乙的进展")]), now_wall_ms=T)
        clone.update_frames(only_b)
        self.assertEqual(clone.view().selected_agent_id, "*")
        self.assertEqual(clone.persist()["agent_channel"], "*")
        self.assertFalse(clone.channel_selection_explicit)
        self.assertTrue(clone.consume_selection_dirty())
        self.assertFalse(clone.consume_selection_dirty())
        self.assertFalse(channel_button_visible(clone.view()))
        # Old missing/corrupt values and the legacy implicit "*" now auto-follow
        # the active root Agent. An explicitly pinned "*" remains the overview.
        for saved in ({}, {"agent_channel": "*"}, {"agent_channel": "../bad"},
                      {"agent_channel": 3}, {"agent_channel": "@legacy-other"}):
            fresh = PanelUiModel(width=1320, height=640, screen_w=2560, screen_h=1440, persisted=saved)
            fresh.update_frames(views)
            self.assertEqual(fresh.view().selected_agent_id, "agent-A", saved)
            self.assertFalse(fresh.channel_selection_explicit, saved)
        explicit_all = PanelUiModel(width=1320, height=640, screen_w=2560, screen_h=1440,
                                    persisted={"agent_channel": ALL_AGENTS, "agent_channel_explicit": True})
        explicit_all.update_frames(views)
        self.assertEqual(explicit_all.view().selected_agent_id, "*")
        self.assertTrue(explicit_all.channel_selection_explicit)
        legacy_selection = PanelUiModel(width=1320, height=640, screen_w=2560, screen_h=1440,
                                        persisted={"agent_channel": LEGACY_AGENT_ID})
        legacy_views = channel_views_from_snapshot(
            snapshot([event(1, text="旧一"), event(2, "agent-B", "B", text="新B")]), now_wall_ms=T)
        legacy_selection.update_frames(legacy_views)
        self.assertEqual(legacy_selection.view().selected_agent_id, LEGACY_AGENT_ID)
        self.assertIn("旧一", " ".join(m.text for m in legacy_selection.view().messages))

    def test_auto_default_follows_active_root_channel_until_user_pins_a_channel(self):
        events = [event(1, "root-old", "旧会话", text="旧会话的消息"),
                  event(2, "root-now", "当前会话", text="当前会话的消息"),
                  event(3, "child-now", "子代理", "root-now", text="子代理的消息")]
        agents_a = [
            {"id": "root-old", "name": "旧会话", "parent_agent_id": None, "online": False, "last_wall_ms": T - 90_000},
            {"id": "root-now", "name": "当前会话", "parent_agent_id": None, "online": True, "last_wall_ms": T - 1_000},
            {"id": "child-now", "name": "子代理", "parent_agent_id": "root-now", "online": True, "last_wall_ms": T},
        ]
        views_a = channel_views_from_snapshot(snapshot(events, agents=agents_a), now_wall_ms=T)
        ui = PanelUiModel(width=1320, height=640, screen_w=2560, screen_h=1440)
        ui.update_frames(views_a)
        # The active root wins over its newer subagent; "all" is no longer the
        # silent default just because the selector has multiple channels.
        self.assertEqual(ui.view().selected_agent_id, "root-now")
        self.assertFalse(ui.channel_selection_explicit)
        self.assertEqual([m.text for m in ui.view().messages], ["当前会话的消息"])
        auto_saved = json.loads(json.dumps(ui.persist()))
        self.assertEqual((auto_saved["agent_channel"], auto_saved["agent_channel_explicit"]), ("root-now", False))

        # Automatic mode follows a different root becoming active, including
        # across a restart that saved the prior auto-selected stable id.
        agents_b = [
            {"id": "root-old", "name": "旧会话", "parent_agent_id": None, "online": True, "last_wall_ms": T + 5_000},
            {"id": "root-now", "name": "当前会话", "parent_agent_id": None, "online": True, "last_wall_ms": T - 1_000},
            {"id": "child-now", "name": "子代理", "parent_agent_id": "root-now", "online": True, "last_wall_ms": T + 4_000},
        ]
        views_b = channel_views_from_snapshot(snapshot(events, agents=agents_b), now_wall_ms=T + 5_000)
        ui.update_frames(views_b)
        self.assertEqual(ui.view().selected_agent_id, "root-old")
        restarted = PanelUiModel(width=1320, height=640, screen_w=2560, screen_h=1440,
                                 persisted=json.loads(json.dumps(ui.persist())))
        restarted.update_frames(views_b)
        self.assertEqual(restarted.view().selected_agent_id, "root-old")
        self.assertFalse(restarted.channel_selection_explicit)

        # Clicking any real channel pins it; further root activity must not steal it.
        restarted.update_frames(views_a)
        self.assertEqual(restarted.click("channel:child-now")["type"], "channel_change")
        self.assertTrue(restarted.channel_selection_explicit)
        ui.update_frames(views_a)
        ui.update_frames(views_b)
        ui.click("channel:root-now")
        ui.update_frames(views_a)
        self.assertEqual(ui.view().selected_agent_id, "root-now")
        picked = json.loads(json.dumps(ui.persist()))
        self.assertEqual((picked["agent_channel"], picked["agent_channel_explicit"]), ("root-now", True))
        reloaded = PanelUiModel(width=1320, height=640, screen_w=2560, screen_h=1440, persisted=picked)
        reloaded.update_frames(views_b)
        self.assertEqual(reloaded.view().selected_agent_id, "root-now")

        # Clicking the now clearly-labelled aggregate pins "*" as an explicit choice.
        self.assertEqual(reloaded.click("channel:*")["channel"], "*")
        reloaded.update_frames(views_a)
        reloaded.update_frames(views_b)
        self.assertEqual(reloaded.view().selected_agent_id, "*")
        self.assertTrue(reloaded.channel_selection_explicit)
        self.assertTrue(reloaded.persist()["agent_channel_explicit"])

    def test_renderer_ui_atomic_writer_is_mutex_serialized_and_always_valid_json(self):
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "renderer_ui.json"
            writer = AtomicJsonFile(path)
            payloads = [
                {"agent_channel": f"agent-{i:02d}", "version": i,
                 "blob": f"{i}:" + ("x" * (4_000 + i))}
                for i in range(12)
            ]
            barrier = threading.Barrier(len(payloads))
            failures: list[int] = []

            def publish(payload: dict) -> None:
                barrier.wait(timeout=5)
                if not writer.write(payload):
                    failures.append(payload["version"])

            threads = [threading.Thread(target=publish, args=(payload,)) for payload in payloads]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join(timeout=5)
                self.assertFalse(thread.is_alive())
            self.assertEqual(failures, [])
            saved = json.loads(path.read_text(encoding="utf-8"))
            self.assertIn(saved, payloads)
            self.assertFalse(path.with_name(path.name + ".tmp").exists())

    def test_selection_dirty_is_retried_on_failure_and_keeps_newer_selection_dirty(self):
        ui = ui_for(self._views())
        self.assertEqual(ui.click("channel:agent-A")["type"], "channel_change")
        with tempfile.TemporaryDirectory() as td:
            state_lock = threading.Lock()
            save_lock = threading.Lock()
            failed_writer = AtomicJsonFile(Path(td) / "missing-dir" / "renderer_ui.json")
            self.assertFalse(flush_selection_dirty(ui, failed_writer, state_lock, save_lock))
            self.assertTrue(ui.consume_selection_dirty(),
                            "failed disk write must re-arm the selection dirty flag")
            ui.mark_selection_dirty()
            writer = AtomicJsonFile(Path(td) / "renderer_ui.json")
            self.assertTrue(flush_selection_dirty(ui, writer, state_lock, save_lock))
            self.assertFalse(ui.consume_selection_dirty())
            saved = json.loads(writer.path.read_text(encoding="utf-8"))
            self.assertEqual(saved["agent_channel"], "agent-A")

            class BlockingWriter:
                def __init__(self) -> None:
                    self.started = threading.Event()
                    self.release = threading.Event()

                def write(self, payload: dict) -> bool:
                    self.started.set()
                    return self.release.wait(timeout=3)

            self.assertEqual(ui.click("channel:agent-B")["type"], "channel_change")
            blocking = BlockingWriter()
            outcome: dict[str, bool] = {}

            def flush_in_background() -> None:
                outcome["ok"] = flush_selection_dirty(ui, blocking, state_lock, save_lock)

            thread = threading.Thread(target=flush_in_background)
            thread.start()
            self.assertTrue(blocking.started.wait(timeout=2))
            # A newer local selection happens while the previous snapshot is
            # still being written; it must remain dirty after that write ends.
            self.assertEqual(ui.click("channel:agent-A")["type"], "channel_change")
            blocking.release.set()
            thread.join(timeout=3)
            self.assertFalse(thread.is_alive())
            self.assertTrue(outcome.get("ok"))
            self.assertTrue(ui.consume_selection_dirty())
            self.assertTrue(save_ui_state(ui, writer, state_lock, save_lock))
            self.assertEqual(json.loads(writer.path.read_text(encoding="utf-8"))["agent_channel"],
                             "agent-A")
            self.assertTrue(flush_selection_dirty(ui, writer, state_lock, save_lock))
            self.assertFalse(ui.consume_selection_dirty())
            self.assertEqual(json.loads(writer.path.read_text(encoding="utf-8"))["agent_channel"],
                             "agent-A")

    @staticmethod
    def _pulse(agent_id: str, name: str, seq: int, received: int, last_seen: int) -> dict:
        return event(seq, agent_id, name, text="正在处理当前任务。", channel="agent.activity",
                     status="in_progress", origin="runtime_watchdog", received=received,
                     last_seen=last_seen, slot="runtime")

    def test_per_channel_watchdog_cursors_save_v2_and_migrate_v1(self):
        base = int(time.time() * 1000)
        a_real = [event(i, "agent-A", "甲", received=base - 30_000 + i * 1000, event_id=f"a{i}") for i in (1, 2, 3)]
        b_real = [event(i, "agent-B", "乙", received=base - 29_000 + i * 1000, event_id=f"b{i}") for i in (4, 5, 6)]
        snap0 = snapshot(a_real + b_real)
        state_views = channel_views_from_snapshot(snap0, now_wall_ms=base - 500)
        pulse_a = self._pulse("agent-A", "甲", 101, base - 60_000, base - 5_000)
        pulse_b = self._pulse("agent-B", "乙", 102, base - 55_000, base - 1_000)
        snap1 = snapshot(a_real + b_real + [pulse_a, pulse_b])
        views = channel_views_from_snapshot(snap1, now_wall_ms=base)
        self.assertEqual(views["agent-A"].watchdog.seq, 101)
        self.assertEqual(views["agent-B"].watchdog.seq, 102)
        self.assertEqual(views["*"].watchdog.seq, 102, "overview keeps its own latest-pulse rule")
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "renderer_motion.json"
            ui = PanelUiModel(width=1320, height=640, screen_w=2560, screen_h=1440)
            view_state = ViewState(ui, motion_state_path=path)
            view_state.update_views(state_views)
            view_state.update_views(views)
            states = view_state.motion.watchdog_resume_states()
            self.assertEqual(states["agent-A"], {"seq": 101, "received_wall_ms": base - 60_000,
                                                "age_anchor_ms": base - 5_000})
            self.assertEqual(states["agent-B"], {"seq": 102, "received_wall_ms": base - 55_000,
                                                "age_anchor_ms": base - 1_000})
            saved = json.loads(path.read_text(encoding="utf-8"))
            self.assertEqual(saved["version"], 2)
            self.assertEqual(saved["channels"]["agent-A"], states["agent-A"])
            self.assertEqual(saved["channels"]["agent-B"], states["agent-B"])
            self.assertEqual(saved["watchdog_resume"], states["*"])
            restarted = ViewState(PanelUiModel(width=1320, height=640, screen_w=2560, screen_h=1440),
                                  motion_state_path=path)
            self.assertEqual(restarted.motion.watchdog_resume_states(), states)

            # v1 single cursor migrates to both the overview and @legacy channel.
            v1_state = {"seq": 170, "received_wall_ms": base - 60_000, "age_anchor_ms": base - 1_000}
            path.write_text(json.dumps({"version": 1, "watchdog_resume": v1_state}), encoding="utf-8")
            migrated = ViewState(PanelUiModel(width=1320, height=640, screen_w=2560, screen_h=1440),
                                 motion_state_path=path)
            moved_states = migrated.motion.watchdog_resume_states()
            self.assertEqual(moved_states.get("*"), v1_state)
            self.assertEqual(moved_states.get(LEGACY_AGENT_ID), v1_state)

            # Corrupt entries are isolated per channel; valid siblings survive.
            bad_payload = {
                "version": 2, "watchdog_resume": v1_state,
                "channels": {
                    "agent-A": states["agent-A"],
                    "agent-B": {"seq": "not-an-int", "received_wall_ms": 1, "age_anchor_ms": 1},
                    "agent-C": {"seq": 0, "received_wall_ms": -5, "age_anchor_ms": 2},
                    "bad id!": states["agent-B"],
                    "*": v1_state,
                },
            }
            path.write_text(json.dumps(bad_payload), encoding="utf-8")
            isolated = ViewState(PanelUiModel(width=1320, height=640, screen_w=2560, screen_h=1440),
                                 motion_state_path=path)
            loaded = isolated.motion.watchdog_resume_states()
            self.assertEqual(loaded.get("agent-A"), states["agent-A"])
            self.assertEqual(loaded.get("*"), v1_state)
            self.assertNotIn("agent-B", loaded)
            self.assertNotIn("agent-C", loaded)
            self.assertNotIn("bad id!", loaded)

    def test_v1_legacy_cursor_behaviorally_resumes_hidden_legacy_channel(self):
        base = int(time.time() * 1000)
        row_received = base - 60_000
        anchor = base - 1_000
        cm = ChannelMotion()
        cm.restore_persisted({"version": 1, "watchdog_resume": {
            "seq": 170, "received_wall_ms": row_received, "age_anchor_ms": anchor}})
        real = [event(i, received=base - 30_000 + i * 1000, event_id=f"l{i}") for i in (1, 2, 3)]
        pulse = event(170, text="正在处理当前任务。", origin="runtime_watchdog", received=row_received,
                      last_seen=base + 500, slot="runtime")
        frames = cm.update_views(channel_views_from_snapshot(snapshot(real + [pulse]), now_wall_ms=base + 4000),
                                 base + 4000)
        for lane in ("*", LEGACY_AGENT_ID):
            watchdog = next(m for m in frames[lane].messages if m.seq == 170)
            self.assertEqual(watchdog.age_ms, 5_000, lane)
            self.assertEqual(cm.watchdog_resume_states()[lane]["age_anchor_ms"], anchor)


class MultiChannelMotionTests(unittest.TestCase):
    @staticmethod
    def _views(events: list[dict], now: int):
        return channel_views_from_snapshot(snapshot(events), now_wall_ms=now)

    @staticmethod
    def _real_events(agent_id: str, name: str, seqs: list[int], received: list[int]) -> list[dict]:
        return [event(seq, agent_id, name, received=recv, text=f"{name}报告{seq}")
                for seq, recv in zip(seqs, received)]

    def test_overview_and_channel_queues_are_independent_three_slot_lanes(self):
        base = T
        a = self._real_events("agent-A", "甲", [1, 2, 3], [base - 3000, base - 2000, base - 1000])
        b = self._real_events("agent-B", "乙", [4, 5, 6], [base - 2500, base - 1500, base - 500])
        cm = ChannelMotion()
        frames = cm.update_views(self._views(a + b, base), base)
        self.assertEqual([m.seq for m in frames["*"].messages], [5, 3, 6])
        self.assertEqual([m.seq for m in frames["agent-A"].messages], [1, 2, 3])
        self.assertEqual([m.seq for m in frames["agent-B"].messages], [4, 5, 6])
        for lane in ("*", "agent-A", "agent-B"):
            self.assertEqual(len(cm.lane(lane).entries), 3)
        lane_a = cm.lane("agent-A")
        lane_b = cm.lane("agent-B")
        # One new A report evicts only A's own oldest card.
        a.append(event(7, "agent-A", "甲", received=base + 100, text="甲报告7"))
        frames = cm.update_views(self._views(a + b, base + 100), base + 100)
        self.assertEqual([m.seq for m in frames["agent-A"].messages], [2, 3, 7])
        self.assertEqual([(c.message.seq, c.phase) for c in frames["agent-A"].motion_cards][:2],
                         [(1, "pushed"), (2, "holding")])
        self.assertEqual([m.seq for m in frames["agent-B"].messages], [4, 5, 6])
        self.assertEqual((lane_a.total_arrivals, lane_a.total_pushed), (4, 1))
        self.assertEqual((lane_b.total_arrivals, lane_b.total_pushed), (3, 0))
        self.assertIs(cm.lane("agent-B"), lane_b, "B's resident lane was never rebuilt")
        self.assertEqual(frames["agent-B"].motion_cards, ())
        # And one new B report only affects B's lane; A's cards stay put.
        b.append(event(8, "agent-B", "乙", received=base + 200, text="乙报告8"))
        frames = cm.update_views(self._views(a + b, base + 200), base + 200)
        self.assertEqual([m.seq for m in frames["agent-A"].messages], [2, 3, 7])
        self.assertEqual([m.seq for m in frames["agent-B"].messages], [5, 6, 8])
        self.assertEqual((lane_b.total_arrivals, lane_b.total_pushed), (4, 1))
        self.assertEqual([m.seq for m in frames["*"].messages], [6, 7, 8],
                         "overview is its own complete newest-three queue")
        self.assertGreaterEqual(len(frames["*"].motion_cards), 4)

    def test_game_overview_hydrates_five_settles_to_three_and_restores_agent_queues(self):
        events = [
            event(1, "A"),
            event(2, "B", channel="agent.plan"),
            event(3, source="nitrogen.game", channel="game.action", origin=None),
            event(4, "A"),
            event(5, source="nitrogen.game", channel="game.control", origin=None),
            event(6, "B", channel="agent.result", status="completed"),
            event(7, source="agent.panel", channel="system.mode"),
        ]
        snap = snapshot(events[::-1])
        agent = channel_views_from_snapshot(snap, now_wall_ms=T)
        cm = ChannelMotion()
        cm.update_views(agent, T)
        start = T + 100
        game = channel_views_from_snapshot(snap, now_wall_ms=start, mode_override="game")
        self.assertEqual(set(game), {"*"})
        frames = cm.update_views(game, start)
        self.assertEqual(set(frames), {"*"})
        self.assertEqual([m.seq for m in frames["*"].messages], [2, 3, 4, 5, 6])
        self.assertEqual(cm.snapshot_diagnostics(start)["capacity"], 5)

        # A long gap between frames still counts toward both the TTL and the fade.
        end = start + int(QUEUE_TTL_MS + SLOW_EXIT_MS)
        self.assertEqual([m.seq for m in cm.frame_views(end)["*"].messages], [4, 5, 6])
        self.assertEqual([m.seq for m in cm.update_views(game, end)["*"].messages], [4, 5, 6])

        back = cm.update_views(agent, end + 1)
        self.assertEqual([m.seq for m in back["*"].messages], [2, 4, 6])
        self.assertEqual([m.seq for m in back["A"].messages], [1, 4])
        self.assertEqual([m.seq for m in back["B"].messages], [2, 6])
        diag = cm.snapshot_diagnostics(end + 1)
        self.assertEqual(diag["capacity"], 3)
        self.assertEqual([row["ttl_remaining_ms"] for row in diag["entries"]], [QUEUE_TTL_MS, None, None])

    def test_hidden_channel_ttl_ghost_and_entrance_advance_then_switch_never_replays(self):
        base = T
        a = self._real_events("agent-A", "甲", [1, 2, 3], [base - 20_000, base - 19_000, base - 18_000])
        b = self._real_events("agent-B", "乙", [4, 5, 6], [base - 17_000, base - 16_000, base - 15_000])
        cm = ChannelMotion()
        frames = cm.update_views(self._views(a + b, base), base)
        ui = ui_for(frames)
        self.assertEqual(ui.click("channel:agent-A")["channel"], "agent-A")
        b_lane = cm.lane("agent-B")
        first_state = frames["agent-B"]
        self.assertEqual([m.seq for m in first_state.messages], [4, 5, 6])
        self.assertEqual(first_state.animation_ms, 0)
        # B is hidden while real time advances; no update/poll is needed to age it.
        mid_frames = cm.frame_views(base + 5_000)
        self.assertEqual([m.seq for m in mid_frames["agent-A"].messages], [1, 2, 3])
        self.assertEqual([m.seq for m in mid_frames["agent-B"].messages], [4, 5, 6])
        self.assertEqual([m.age_ms for m in mid_frames["agent-B"].messages], [22_000, 21_000, 20_000])
        self.assertIs(cm.lane("agent-B"), b_lane)
        self.assertEqual((b_lane.total_arrivals, b_lane.total_pushed), (3, 0))
        # At the real deadline B enters slow fade while still hidden.
        deadline = base + int(QUEUE_TTL_MS)
        fading = cm.frame_views(deadline)
        self.assertEqual((fading["agent-B"].motion_cards[0].message.seq,
                          fading["agent-B"].motion_cards[0].phase), (4, "ttl_fading"))
        self.assertEqual([m.seq for m in fading["agent-B"].messages], [4, 5, 6])
        ui.update_frames(fading)
        self.assertEqual(ui.click("channel:agent-B")["channel"], "agent-B")
        resumed = ui.view()
        self.assertEqual(resumed.selected_agent_id, "agent-B")
        self.assertEqual(resumed.animation_ms, fading["agent-B"].animation_ms)
        self.assertEqual(resumed.motion_cards, fading["agent-B"].motion_cards)
        self.assertEqual((b_lane.total_arrivals, b_lane.total_pushed), (3, 0),
                         "switch back does not reset, rebuild or replay the lane")
        # A new report arriving while hidden starts its entrance there; switching
        # to B simply shows the already-running timeline without restarting it.
        b.append(event(7, "agent-B", "乙", received=base + 13_000, text="乙报告7"))
        refreshed = self._views(a + b, base + 13_100)
        arrived = cm.update_views(refreshed, base + 13_100)
        self.assertGreater(arrived["agent-B"].animation_ms, 0)
        frame_mid = cm.frame_views(base + 13_300)
        ui.update_frames(frame_mid)
        shown = ui.view()
        self.assertEqual(shown.selected_agent_id, "agent-B")
        self.assertEqual(shown.animation_ms, frame_mid["agent-B"].animation_ms)
        self.assertGreater(shown.animation_ms, 0)
        self.assertEqual([c.message.seq for c in shown.motion_cards if c.phase == "holding"][-1], 7)
        # TTL/expiry completed earlier: seq4 is gone and never revived by the old snapshot.
        self.assertNotIn(4, [m.seq for m in shown.messages])
        old_snapshot_again = self._views(a + b[:-1], base + 16_000)
        self.assertIn(4, [m.seq for m in old_snapshot_again["agent-B"].messages])
        old_frames = cm.update_views(old_snapshot_again, base + 16_000)
        self.assertNotIn(4, [m.seq for m in old_frames["agent-B"].messages],
                         "an evicted/expired key cannot be revived from a stale snapshot")
        settled = cm.frame_views(base + 20_000)
        self.assertEqual(settled["agent-B"].animation_ms, 0)
        self.assertEqual(settled["agent-B"].motion_cards, ())
        self.assertEqual(b_lane.total_arrivals, 4)

    def test_watchdog_is_per_channel_and_eviction_forgets_only_that_resume(self):
        base = T
        a = self._real_events("agent-A", "甲", [1, 2, 3], [base - 30_000, base - 20_000, base - 10_000])
        b = self._real_events("agent-B", "乙", [4, 5, 6], [base - 29_000, base - 19_000, base - 9_000])
        cm = ChannelMotion()
        cm.update_views(self._views(a + b, base - 500), base - 500)
        pulse_a = PersistenceAndViewStateTests._pulse("agent-A", "甲", 101, base - 60_000, base - 5_000)
        pulse_b = PersistenceAndViewStateTests._pulse("agent-B", "乙", 102, base - 55_000, base - 1_000)
        views = self._views(a + b + [pulse_a, pulse_b], base)
        frames = cm.update_views(views, base)
        self.assertIn(101, [m.seq for m in frames["agent-A"].messages])
        self.assertIn(102, [m.seq for m in frames["agent-B"].messages])
        states = cm.watchdog_resume_states()
        self.assertEqual(states["agent-A"], {"seq": 101, "received_wall_ms": base - 60_000,
                                            "age_anchor_ms": base - 5_000})
        self.assertEqual(states["agent-B"], {"seq": 102, "received_wall_ms": base - 55_000,
                                            "age_anchor_ms": base - 1_000})
        arrivals_a = cm.lane("agent-A").total_arrivals
        arrivals_b = cm.lane("agent-B").total_arrivals
        # A heartbeat refresh while A's watchdog is visible: in-place liveness only.
        pulse_a2 = PersistenceAndViewStateTests._pulse("agent-A", "甲", 101, base - 60_000, base + 2_000)
        refreshed = cm.update_views(self._views(a + b + [pulse_a2, pulse_b], base + 2_000), base + 2_000)
        visible_a = next(m for m in refreshed["agent-A"].messages if m.seq == 101)
        self.assertEqual(visible_a.age_ms, 7_000, "refresh must not rewind the visible occurrence")
        self.assertEqual(visible_a.key, encoded_watchdog_key("agent-A", 101, base - 5_000))
        self.assertEqual((cm.lane("agent-A").total_arrivals, cm.lane("agent-B").total_arrivals),
                         (arrivals_a, arrivals_b))
        self.assertEqual(cm.watchdog_resume_states()["agent-A"]["age_anchor_ms"], base - 5_000)
        self.assertEqual(cm.watchdog_resume_states()["agent-B"]["age_anchor_ms"], base - 1_000)
        # Three newer A reports push out A's watchdog; B's watchdog/cursor is untouched.
        a_new = a + [event(7 + i, "agent-A", "甲", received=base + 3_000 + i * 1000, text=f"甲新{i}")
                     for i in range(3)]
        out = cm.update_views(self._views(a_new + b + [pulse_a2, pulse_b], base + 5_000), base + 5_000)
        self.assertNotIn(101, [m.seq for m in out["agent-A"].messages])
        self.assertIn(102, [m.seq for m in out["agent-B"].messages])
        states = cm.watchdog_resume_states()
        self.assertNotIn("agent-A", states)
        self.assertEqual(states["agent-B"]["age_anchor_ms"], base - 1_000)
        ghost_a = next((c for c in out["agent-A"].motion_cards if c.message.seq == 101), None)
        if ghost_a is not None:
            self.assertEqual(ghost_a.phase, "pushed")
        # Next accepted A refresh is a brand-new occurrence anchored at last_seen.
        pulse_a3 = PersistenceAndViewStateTests._pulse("agent-A", "甲", 101, base - 60_000, base + 6_000)
        reborn = cm.update_views(self._views(a_new + b + [pulse_a3, pulse_b], base + 6_000), base + 6_000)
        wd = next(m for m in reborn["agent-A"].messages if m.seq == 101)
        self.assertEqual((wd.key, wd.age_ms), (encoded_watchdog_key("agent-A", 101, base + 6_000), 0))
        self.assertGreater(reborn["agent-A"].animation_ms, 0)
        self.assertEqual(cm.watchdog_resume_states()["agent-A"]["age_anchor_ms"], base + 6_000)
        self.assertEqual(cm.watchdog_resume_states()["agent-B"]["age_anchor_ms"], base - 1_000)
        b_wd = next(m for m in reborn["agent-B"].messages if m.seq == 102)
        self.assertEqual(b_wd.age_ms, 7_000)

    def test_rename_and_parent_changes_refresh_resident_metadata_without_new_arrival(self):
        base = T
        agents = [
            {"id": "child-shared-aaaa", "name": "同名"},
            {"id": "child-shared-bbbb", "name": "同名"},
        ]
        events = [
            event(1, "child-shared-aaaa", "同名", text="甲的公开报告"),
            event(2, "child-shared-bbbb", "同名", text="乙的公开报告"),
        ]
        initial = channel_views_from_snapshot(snapshot(events, agents=agents), now_wall_ms=base)
        cm = ChannelMotion()
        frames = cm.update_views(initial, base)
        overview_lane = cm.lane("*")
        arrivals = overview_lane.total_arrivals
        entries = {entry.message.seq: entry for entry in overview_lane.entries}
        self.assertEqual(arrivals, 2)
        self.assertIn("child-shared-a", entries[1].message.agent_name)
        self.assertIn("child-shared-b", entries[2].message.agent_name)
        self.assertIsNone(entries[2].message.parent_agent_id)
        timing = {
            seq: (entry.age_anchor_ms, entry.entered_ms, entry.phase,
                  entry.exit_start_ms, entry.exit_duration_ms, entry.ttl_deadline_ms,
                  entry.message.key, entry.message.received_wall_ms,
                  entry.message.entrance_wall_ms)
            for seq, entry in entries.items()
        }

        renamed_agents = [
            {"id": "child-shared-aaaa", "name": "甲的新名字"},
            {"id": "child-shared-bbbb", "name": "同名", "parent_agent_id": "child-shared-aaaa"},
        ]
        renamed_events = [
            event(1, "child-shared-aaaa", "甲的新名字", text="甲的公开报告"),
            event(2, "child-shared-bbbb", "同名", "child-shared-aaaa", text="乙的公开报告"),
        ]
        updated = channel_views_from_snapshot(snapshot(renamed_events, agents=renamed_agents),
                                              now_wall_ms=base + 100)
        frames = cm.update_views(updated, base + 100)
        self.assertIs(cm.lane("*"), overview_lane)
        self.assertEqual(overview_lane.total_arrivals, arrivals)
        self.assertEqual(overview_lane.total_pushed, 0)
        self.assertEqual(frames["*"].animation_ms, 0, "metadata refresh must not replay entrance")
        for seq, expected in timing.items():
            entry = next(item for item in overview_lane.entries if item.message.seq == seq)
            self.assertEqual((entry.age_anchor_ms, entry.entered_ms, entry.phase,
                              entry.exit_start_ms, entry.exit_duration_ms, entry.ttl_deadline_ms,
                              entry.message.key, entry.message.received_wall_ms,
                              entry.message.entrance_wall_ms), expected, seq)
        entry_a = next(item for item in overview_lane.entries if item.message.seq == 1)
        entry_b = next(item for item in overview_lane.entries if item.message.seq == 2)
        self.assertEqual((entry_a.message.agent_name, entry_a.message.parent_agent_id),
                         ("甲的新名字", None))
        self.assertEqual((entry_b.message.agent_name, entry_b.message.parent_agent_id),
                         ("同名", "child-shared-aaaa"))
        self.assertEqual([message.agent_name for message in frames["*"].messages],
                         ["甲的新名字", "同名"])
        self.assertEqual(frames["child-shared-bbbb"].messages[0].parent_agent_id,
                         "child-shared-aaaa")
        self.assertEqual(frames["child-shared-aaaa"].messages[0].agent_name, "甲的新名字")

    def test_ttl_fading_watchdog_in_channel_stays_fading_until_next_occurrence(self):
        base = T
        durable_row = base - 30_000
        a = self._real_events("agent-A", "甲", [1, 2], [base - 20_000, base - 10_000])
        pulse = PersistenceAndViewStateTests._pulse("agent-A", "甲", 170, durable_row, base - 200)
        cm = ChannelMotion()
        frames = cm.update_views(self._views(a + [pulse], base), base)
        self.assertIn(170, [message.seq for message in frames["agent-A"].messages])
        deadline = base + int(QUEUE_TTL_MS)
        fading = cm.frame_views(deadline)
        self.assertEqual((fading["agent-A"].motion_cards[0].message.seq,
                          fading["agent-A"].motion_cards[0].phase), (170, "ttl_fading"))
        lane = cm.lane("agent-A")
        entry = next(item for item in lane.entries if item.message.seq == 170)
        original = (entry.age_anchor_ms, entry.exit_start_ms, entry.exit_duration_ms, entry.exit_from)
        refreshed_pulse = PersistenceAndViewStateTests._pulse(
            "agent-A", "甲", 170, durable_row, deadline + 100)
        refreshed = cm.update_views(self._views(a + [refreshed_pulse], deadline + 100), deadline + 100)
        entry = next(item for item in lane.entries if item.message.seq == 170)
        self.assertEqual((entry.age_anchor_ms, entry.exit_start_ms,
                          entry.exit_duration_ms, entry.exit_from), original)
        self.assertIsNone(entry.ttl_deadline_ms)
        self.assertNotIn("agent-A", cm.watchdog_resume_states(),
                         "a fading occurrence is retired, never resurrected as a resume cursor")
        self.assertIn("agent-A", cm.watchdog_retired_states())
        card = next(card for card in refreshed["agent-A"].motion_cards if card.message.seq == 170)
        self.assertEqual(card.phase, "ttl_fading")
        self.assertLess(card.opacity, 1.0)
        expired = cm.frame_views(deadline + SLOW_EXIT_MS + 1)
        self.assertNotIn(170, [message.seq for message in expired["agent-A"].messages])
        self.assertNotIn("agent-A", cm.watchdog_resume_states())
        reborn_pulse = PersistenceAndViewStateTests._pulse(
            "agent-A", "甲", 170, deadline + 2_500, deadline + 2_500)
        reborn = cm.update_views(self._views(a + [reborn_pulse], deadline + 2_500), deadline + 2_500)
        wd = next(message for message in reborn["agent-A"].messages if message.seq == 170)
        self.assertEqual(wd.age_ms, 0)
        self.assertGreater(reborn["agent-A"].animation_ms, 0)
        self.assertEqual(cm.watchdog_resume_states()["agent-A"]["age_anchor_ms"], deadline + 2_500)
        self.assertNotIn("agent-A", cm.watchdog_retired_states())

    def test_retired_watchdog_does_not_rehydrate_after_mode_switch_or_restart(self):
        base = T
        a = self._real_events("agent-A", "甲", [1, 2], [base - 20_000, base - 10_000])
        durable_row = base - 30_000
        pulse = PersistenceAndViewStateTests._pulse("agent-A", "甲", 170, durable_row, base - 200)
        cm = ChannelMotion()
        cm.update_views(self._views(a + [pulse], base), base)
        deadline = base + int(QUEUE_TTL_MS)
        fading = cm.frame_views(deadline)
        self.assertEqual((fading["agent-A"].motion_cards[0].message.seq,
                          fading["agent-A"].motion_cards[0].phase), (170, "ttl_fading"))
        self.assertNotIn("agent-A", cm.watchdog_resume_states())
        self.assertIn("agent-A", cm.watchdog_retired_states())

        # Switching mode in the middle of the fade must not cancel the fade or
        # hydrate the same watchdog row as a fresh holding card.
        reasoning = channel_views_from_snapshot(snapshot(a + [pulse]), now_wall_ms=deadline + 100,
                                                mode_override="reasoning")
        cm.update_views(reasoning, deadline + 100)
        back = cm.update_views(self._views(a + [pulse], deadline + 200), deadline + 200)
        self.assertNotIn(170, [message.seq for message in back["agent-A"].messages])
        self.assertNotIn(170, [message.seq for message in back["*"].messages])
        self.assertEqual(back["agent-A"].animation_ms, 0)
        self.assertEqual(back["*"].animation_ms, 0)
        self.assertIn("agent-A", cm.watchdog_retired_states())

        # A renderer restart restores the retirement watermark; the still
        # active store row (same last_seen) cannot return as a fresh card.
        saved = json.loads(json.dumps(cm.persisted_payload()))
        restarted = ChannelMotion()
        restarted.restore_persisted(saved)
        restored = restarted.update_views(self._views(a + [pulse], deadline + 300), deadline + 300)
        self.assertNotIn(170, [message.seq for message in restored["agent-A"].messages])
        self.assertNotIn(170, [message.seq for message in restored["*"].messages])
        self.assertEqual(restarted.watchdog_resume_states(), {})
        self.assertIn("agent-A", restarted.watchdog_retired_states())

        # Only a strictly newer accepted last_seen can enter again, as a new
        # animated occurrence anchored to that refresh.
        fresh = PersistenceAndViewStateTests._pulse("agent-A", "甲", 170, durable_row, deadline + 2_500)
        reborn = restarted.update_views(self._views(a + [fresh], deadline + 2_500), deadline + 2_500)
        wd = next(message for message in reborn["agent-A"].messages if message.seq == 170)
        self.assertEqual(wd.age_ms, 0)
        self.assertGreater(reborn["agent-A"].animation_ms, 0)
        self.assertEqual(restarted.watchdog_resume_states()["agent-A"]["age_anchor_ms"],
                         deadline + 2_500)
        self.assertNotIn("agent-A", restarted.watchdog_retired_states())

    def test_mode_switch_keeps_channel_resume_anchor_but_hidden_channel_selection_does_not_reset(self):
        base = T
        a = self._real_events("agent-A", "甲", [1, 2, 3], [base - 30_000, base - 20_000, base - 10_000])
        b = self._real_events("agent-B", "乙", [4, 5, 6], [base - 29_000, base - 19_000, base - 9_000])
        cm = ChannelMotion()
        cm.update_views(self._views(a + b, base - 500), base - 500)
        pulse_a = PersistenceAndViewStateTests._pulse("agent-A", "甲", 101, base - 60_000, base - 5_000)
        pulse_b = PersistenceAndViewStateTests._pulse("agent-B", "乙", 102, base - 55_000, base - 1_000)
        cm.update_views(self._views(a + b + [pulse_a, pulse_b], base), base)
        self.assertEqual(cm.watchdog_resume_states()["agent-A"]["age_anchor_ms"], base - 5_000)
        # Switching the local slice (UI-only) leaves both lanes running untouched.
        frames = cm.frame_views(base + 1_000)
        ui = ui_for(frames)
        lane_a = cm.lane("agent-A")
        arrivals = lane_a.total_arrivals
        ui.click("channel:agent-A"); ui.click("channel:agent-B"); ui.click("channel:*")
        self.assertIs(cm.lane("agent-A"), lane_a)
        self.assertEqual(lane_a.total_arrivals, arrivals)
        self.assertEqual(frames["agent-A"].animation_ms, 0)
        # A real mode switch keeps the legacy reset/hydrate flow and resume cursor.
        reasoning = channel_views_from_snapshot(snapshot(a + b + [pulse_a, pulse_b]), now_wall_ms=base + 2_000,
                                                mode_override="reasoning")
        self.assertEqual(list(reasoning), ["*"])
        in_reasoning = cm.update_views(reasoning, base + 2_000)
        self.assertEqual(list(in_reasoning), ["*"])
        self.assertEqual(cm.watchdog_resume_states()["agent-A"]["age_anchor_ms"], base - 5_000)
        # A newer heartbeat arrived before switching back: hydrate with the old
        # occurrence anchor, not the newer last_seen and not a replay.
        pulse_a_latest = PersistenceAndViewStateTests._pulse("agent-A", "甲", 101, base - 60_000, base + 2_500)
        back_views = channel_views_from_snapshot(
            snapshot(a + b + [pulse_a_latest, pulse_b]), now_wall_ms=base + 3_000)
        back = cm.update_views(back_views, base + 3_000)
        wd = next(m for m in back["agent-A"].messages if m.seq == 101)
        self.assertEqual((wd.key, wd.age_ms), (encoded_watchdog_key("agent-A", 101, base + 2_500), 8_000))
        self.assertEqual(back["agent-A"].animation_ms, 0)
        self.assertEqual(cm.watchdog_resume_states()["agent-A"]["age_anchor_ms"], base - 5_000)
        self.assertEqual(cm.watchdog_resume_states()["agent-B"]["age_anchor_ms"], base - 1_000)


class DockGeometryTests(unittest.TestCase):
    @staticmethod
    def _views(count: int) -> dict[str, PanelView]:
        agents = [{"id": f"agent-{i}", "name": f"成员{i}", "online": True}
                  for i in range(1, count + 1)]
        events = [event(i, f"agent-{i}", f"成员{i}", text=f"进展{i}")
                  for i in range(1, count + 1)]
        return channel_views_from_snapshot(snapshot(events, agents=agents), now_wall_ms=T)

    def _assert_hidden_handle(self, ui: PanelUiModel, edge: str, buttons: int) -> None:
        control = ui.control_position()
        rect = ui._column_screen_rect(*control)
        height = CONTROL_COLUMN_HEIGHT + (30 if buttons == 3 else 0)
        self.assertEqual(rect[3] - rect[1], height)
        if edge == "top":
            self.assertEqual((rect[1], rect[3]), (8 - height, 8))
        else:
            self.assertEqual((rect[1], rect[3]), (1432, 1432 + height))
        self.assertEqual(ui.window_positions()[0], ui._dock_hidden_control)
        self.assertEqual(ui.window_positions()[1], ui._dock_hidden_body)

    def _assert_shown_on_screen(self, ui: PanelUiModel, edge: str, buttons: int) -> None:
        rect = ui._column_screen_rect(*ui.control_position())
        self.assertEqual(rect[3] - rect[1], CONTROL_COLUMN_HEIGHT + (30 if buttons == 3 else 0))
        self.assertTrue(0 <= rect[1] < rect[3] <= 1440, (edge, buttons, rect))
        self.assertTrue(0 <= rect[0] < rect[2] <= 2560, (edge, buttons, rect))
        self.assertEqual(ui.window_positions()[0], ui._dock_shown_control)
        self.assertEqual(ui.window_positions()[1], ui._dock_hidden_body)

    def test_top_bottom_dock_geometry_tracks_three_button_mode_and_channel_count(self):
        for edge in ("top", "bottom"):
            ui = PanelUiModel(width=1320, height=640, screen_w=2560, screen_h=1440)
            ui.update_frames(self._views(1))
            ui.dock_to(edge, anchor=900)
            ui.dock_tick(DOCK_HIDE_MS + 1, None)
            self.assertEqual(ui._dock_anchor, 900)
            self.assertFalse(ui._dock_desired_shown)
            self._assert_hidden_handle(ui, edge, 2)
            body_x = ui.dock_bx

            ui.update_frames(self._views(2))
            self.assertTrue(ui._dock_button_available)
            self.assertEqual(ui._dock_anchor, 900)
            self.assertFalse(ui._dock_desired_shown)
            self._assert_hidden_handle(ui, edge, 3)
            self.assertEqual(ui.dock_bx, body_x)
            self.assertEqual(ui.dock_by, -656 if edge == "top" else 1456)

            # Availability also follows the local mode override.
            ui.click("mode:reasoning")
            self.assertFalse(ui._dock_button_available)
            self.assertFalse(ui._dock_desired_shown)
            self._assert_hidden_handle(ui, edge, 2)
            self.assertEqual(ui._dock_anchor, 900)
            ui.click("mode:agent")
            self.assertTrue(ui._dock_button_available)
            self._assert_hidden_handle(ui, edge, 3)
            self.assertEqual(ui._dock_anchor, 900)

            ui.menu_open = True
            ui.dock_tick(0.0, None)
            ui.dock_tick(DOCK_REVEAL_MS + 1, None)
            self.assertTrue(ui._dock_desired_shown)
            self._assert_shown_on_screen(ui, edge, 3)

            ui.update_frames(self._views(1))
            self.assertFalse(ui._dock_button_available)
            self.assertTrue(ui._dock_desired_shown)
            self.assertEqual(ui._dock_anchor, 900)
            self._assert_shown_on_screen(ui, edge, 2)

            ui.menu_open = False
            ui.dock_tick(0.0, (5, 5))
            ui.dock_tick(DOCK_REVEAL_MS + 1, (5, 5))
            self.assertFalse(ui._dock_desired_shown)
            self._assert_hidden_handle(ui, edge, 2)
            self.assertEqual(ui._dock_anchor, 900)

    def test_dock_retargets_inflight_tweens_and_restores_three_button_geometry(self):
        for edge in ("top", "bottom"):
            ui = PanelUiModel(width=1320, height=640, screen_w=2560, screen_h=1440)
            ui.update_frames(self._views(1))
            ui.dock_to(edge, anchor=900)
            ui.dock_tick(DOCK_HIDE_MS / 2.0, None)
            before_hide = ui.window_positions()
            self.assertGreater(ui._dock_progress, 0.0)
            self.assertLess(ui._dock_progress, 1.0)
            ui.update_frames(self._views(2))
            self.assertEqual(ui.window_positions(), before_hide,
                             "availability sync retargets from current position without snapping")
            self.assertEqual(ui._dock_progress, 0.0)
            self.assertAlmostEqual(ui._dock_duration_ms, DOCK_HIDE_MS / 2.0, delta=1.0)
            self.assertFalse(ui._dock_desired_shown)
            self.assertEqual(ui._dock_anchor, 900)
            ui.dock_tick(ui._dock_duration_ms + 1, None)
            self._assert_hidden_handle(ui, edge, 3)
            self.assertEqual(ui.dock_by, -656 if edge == "top" else 1456)

            ui.menu_open = True
            ui.dock_tick(0.0, None)
            ui.dock_tick(DOCK_REVEAL_MS / 2.0, None)
            before_show = ui.window_positions()
            ui.update_frames(self._views(1))
            self.assertTrue(ui._dock_desired_shown)
            self.assertEqual(ui.window_positions(), before_show)
            self.assertAlmostEqual(ui._dock_duration_ms, DOCK_REVEAL_MS / 2.0, delta=1.0)
            ui.dock_tick(ui._dock_duration_ms + 1, None)
            self._assert_shown_on_screen(ui, edge, 2)

            persisted = {"x": 900, "y": 120, "restore_x": 900, "restore_y": 120,
                         "docked_edge": edge}
            restored = PanelUiModel(width=1320, height=640, screen_w=2560, screen_h=1440,
                                    persisted=persisted)
            anchor = restored._dock_anchor
            self.assertFalse(restored._dock_button_available)
            restored.update_frames(self._views(2))
            self.assertTrue(restored._dock_button_available)
            self.assertEqual(restored._dock_anchor, anchor)
            self.assertFalse(restored._dock_desired_shown)
            self._assert_hidden_handle(restored, edge, 3)
            self.assertEqual(restored.dock_bx, 900)
            restored.update_frames(self._views(1))
            self.assertFalse(restored._dock_button_available)
            self.assertEqual(restored._dock_anchor, anchor)
            self._assert_hidden_handle(restored, edge, 2)


class CardIdentityLayoutTests(unittest.TestCase):
    def test_multi_channel_card_identity_never_squeezes_age_or_body(self):
        long_name = "超长身份名称" * 12
        single_event = event(1, text="正文保持完全相同的位置与像素。")
        multi_a = event(1, "agent-A", long_name, text="正文保持完全相同的位置与像素。")
        multi_b = event(2, "agent-B", "乙", text="另一条消息", received=T - 5_000)
        single = view_from_snapshot(snapshot([single_event]), now_wall_ms=T)
        multi = view_from_snapshot(snapshot([multi_a, multi_b]), now_wall_ms=T)
        self.assertFalse(single.show_agent_names)
        self.assertTrue(multi.show_agent_names)
        # Only the first card is present in the overview slot for the single feed;
        # use one-card views of the exact same message for a clean layout compare.
        base_view = multi
        solo_agent = view_from_snapshot(snapshot([multi_a, multi_b], agents=[
            {"id": "agent-A", "name": long_name}, {"id": "agent-B", "name": "乙"}]), now_wall_ms=T,
            selected_agent_id="agent-A")
        self.assertEqual([m.seq for m in solo_agent.messages], [1])
        multi_only = replace(base_view, messages=(solo_agent.messages[0],), motion_cards=())
        single_only = replace(single)
        multi_img = render_panel(multi_only, width=1080, height=640)
        single_img = render_panel(single_only, width=1080, height=640)
        diff = ImageChops.difference(multi_img, single_img)
        bbox = diff.getbbox()
        self.assertIsNotNone(bbox, "multi-channel card must actually show the identity label")
        # Card top is FEED_TOP_PADDING=22; body begins after 14 pad +21 meta +6 gap.
        self.assertGreaterEqual(bbox[1], 22)
        self.assertLess(bbox[3], 22 + 14 + 21 + 6, "identity drawing stays inside the meta row")
        body_box = (70, 22 + 14 + 21 + 6, 1080 - 50, 640 - 20)
        self.assertIsNone(ImageChops.difference(multi_img.crop(body_box), single_img.crop(body_box)).getbbox(),
                          "body text position/pixels must be unaffected by the long Agent name")
        # Freshness age is drawn right-aligned at x1-26 and is pixel-identical.
        age_font = load_font("msyh.ttc", 18)
        from PIL import ImageDraw
        age_w = int(ImageDraw.Draw(single_img).textlength("刚刚", font=age_font)) + 2
        age_right = 1080 - FEED_CARD_SIDE_INSET - 26
        meta_box = (age_right - age_w, 22 + 14, age_right + 3, 22 + 14 + 21)
        self.assertIsNone(ImageChops.difference(multi_img.crop(meta_box), single_img.crop(meta_box)).getbbox(),
                          "age must not move or be covered by a long identity name")

    def test_multi_channel_animation_and_motion_ghost_keep_identity_meta(self):
        base = T
        a = [event(i, "agent-A", "甲", received=base - 10_000 + i * 100, text=f"甲报告{i}") for i in (1, 2, 3)]
        b = [event(i, "agent-B", "乙", received=base - 10_000 + i * 100, text=f"乙报告{i}") for i in (4, 5, 6)]
        cm = ChannelMotion()
        frames = cm.update_views(channel_views_from_snapshot(snapshot(a + b), now_wall_ms=base), base)
        ui = ui_for(frames)
        ui.click("channel:agent-A")
        shown = ui.view()
        self.assertTrue(shown.show_agent_names)
        self.assertEqual({m.agent_name for m in shown.messages}, {"甲"})
        img = render_panel(shown, width=1080, height=640)
        self.assertEqual(img.size, (1080, 640))
        # A new arrival drives the motion-card compositor; baked/entrance layers
        # must carry identities as well (no cache cross-contamination by name).
        a.append(event(7, "agent-A", "甲", received=base + 100, text="甲报告7"))
        out = cm.update_views(channel_views_from_snapshot(snapshot(a + b), now_wall_ms=base + 100), base + 100)
        ui.update_frames(out)
        animated = ui.view()
        self.assertTrue(animated.motion_cards)
        self.assertGreater(animated.animation_ms, 0)
        frame_img = render_panel(animated, width=1080, height=640)
        self.assertEqual(frame_img.size, (1080, 640))
        # Once settled, the static view is not accidentally identical to a
        # single-channel render of the same card (identity meta was drawn).
        settled = cm.frame_views(base + 5_000)
        ui.update_frames(settled)
        self.assertEqual(ui.view().animation_ms, 0)
        settled_img = render_panel(ui.view(), width=1080, height=640)
        self.assertIsNotNone(settled_img.getbbox())
        legacy_only = replace(ui.view(), show_agent_names=False)
        diff = ImageChops.difference(settled_img, render_panel(legacy_only, width=1080, height=640))
        self.assertIsNotNone(diff.getbbox(), "identity cache/layer must differ from the legacy single-channel pixels")


class DshSessionFollowTests(unittest.TestCase):
    @staticmethod
    def _snapshot(current_id: str | None, revision: int, *, title_a="修复登录重试",
                  title_b="更新构建脚本"):
        events = [
            event(1, "root-A", "lead", text="A 的进展"),
            event(2, "root-B", "lead", text="B 的进展"),
        ]
        agents = [
            {"id": "root-A", "name": "lead", "title": title_a,
             "fallback_title": "AgentPanel", "parent_agent_id": None,
             "online": False, "last_wall_ms": T - 50_000},
            {"id": "root-B", "name": "lead", "title": title_b,
             "fallback_title": "Codex 子智能体运行与调用机制", "parent_agent_id": None,
             "online": True, "last_wall_ms": T - 1_000},
        ]
        snap = snapshot(events, agents=agents)
        if current_id is not None:
            snap["current_session"] = {"agent_id": current_id, "revision": revision,
                                       "observed_wall_ms": T, "name": "lead",
                                       "title": title_a if current_id == "root-A" else title_b}
        return channel_views_from_snapshot(snap, now_wall_ms=T)

    def test_dsh_titles_replace_raw_agent_names_and_have_human_fallback(self):
        events = [
            event(1, "root-A", "lead", text="A 的进展"),
            event(2, "root-B", "lead", text="B 的进展"),
            event(3, "root-C", "lead", text="C 的进展"),
        ]
        agents = [
            {"id": "root-A", "name": "lead", "title": "修复登录重试", "fallback_title": "AgentPanel"},
            {"id": "root-B", "name": "lead", "title": None, "fallback_title": "新会话"},
            {"id": "root-C", "name": "lead", "fallback_title": "Codex 子智能体运行与调用机制"},
        ]
        views = channel_views_from_snapshot(snapshot(events, agents=agents), now_wall_ms=T)
        names = {channel.agent_id: channel.name for channel in views["*"].agent_channels}
        self.assertEqual(names["root-A"], "修复登录重试")
        self.assertEqual(names["root-B"], "新会话")
        self.assertEqual(names["root-C"], "Codex 子智能体运行与调用机制")
        self.assertTrue(all(" · " not in name for name in names.values()),
                        "unique DSH titles must not get raw-id disambiguation prefixes")
        self.assertEqual(views["root-A"].messages[0].agent_name, "修复登录重试")
        self.assertEqual(views["root-A"].dsh_current_agent_id, None)

        # Without a title or DSH fallback, the existing runtime display name
        # remains the compatibility fallback (old snapshots keep old labels).
        plain = channel_views_from_snapshot(
            snapshot([event(1, "root-A", "甲子代理", text="甲")],
                     agents=[{"id": "root-A", "name": "甲子代理"}]), now_wall_ms=T)
        self.assertEqual(plain["*"].agent_channels[0].name, "甲子代理")

    def test_current_session_follows_dsh_switch_and_overrides_only_stale_manual_pin(self):
        views_a1 = self._snapshot("root-A", 1)
        self.assertEqual(views_a1["*"].dsh_current_agent_id, "root-A")
        self.assertEqual(views_a1["*"].dsh_current_revision, 1)

        # Upgrade case: an old manually pinned channel has no DSH marker yet.
        # The first DSH current selection takes over and retires that old pin.
        ui = PanelUiModel(width=1320, height=640, screen_w=2560, screen_h=1440,
                          persisted={"agent_channel": "root-B", "agent_channel_explicit": True})
        ui.update_frames(views_a1)
        self.assertEqual(ui.view().selected_agent_id, "root-A")
        self.assertFalse(ui.channel_selection_explicit)
        self.assertEqual(ui.view().messages[0].text, "A 的进展")
        saved = json.loads(json.dumps(ui.persist()))
        self.assertEqual((saved["dsh_current_agent_id"], saved["dsh_current_revision"]),
                         ("root-A", 1))

        # A local channel choice remains pinned while DSH stays on rev 1,
        # even when the current Session's title or activity changes.
        self.assertEqual(ui.click("channel:root-B")["type"], "channel_change")
        self.assertTrue(ui.channel_selection_explicit)
        ui.update_frames(views_a1)
        ui.update_frames(self._snapshot("root-A", 1, title_a="修复登录重试（新标题）"))
        self.assertEqual(ui.view().selected_agent_id, "root-B")
        self.assertTrue(ui.channel_selection_explicit)
        self.assertIn("修复登录重试（新标题）", [c.name for c in ui.view().agent_channels])

        # The next actual DSH switch (A→B, revision 2) follows even though B
        # was pinned; the marker now records B, so a subsequent local pin can
        # again override the unchanged DSH selection.
        ui.update_frames(self._snapshot("root-B", 2))
        self.assertEqual(ui.view().selected_agent_id, "root-B")
        self.assertFalse(ui.channel_selection_explicit)
        self.assertEqual(ui.persist()["dsh_current_revision"], 2)
        ui.click("channel:root-A")
        self.assertTrue(ui.channel_selection_explicit)
        pinned = json.loads(json.dumps(ui.persist()))
        reloaded = PanelUiModel(width=1320, height=640, screen_w=2560, screen_h=1440,
                                persisted=pinned)
        reloaded.update_frames(self._snapshot("root-B", 2))
        self.assertEqual(reloaded.view().selected_agent_id, "root-A",
                         "manual pin survives renderer restart while DSH selection is unchanged")
        self.assertTrue(reloaded.channel_selection_explicit)

        # A genuine switch while the renderer was down is picked up on the
        # first snapshot after restart; title-only metadata does not count.
        reloaded.update_frames(self._snapshot("root-A", 3))
        self.assertEqual(reloaded.view().selected_agent_id, "root-A")
        self.assertFalse(reloaded.channel_selection_explicit)
        self.assertEqual(reloaded.persist()["dsh_current_revision"], 3)
        self.assertTrue(reloaded.consume_selection_dirty())
        self.assertFalse(reloaded.consume_selection_dirty())

        # The DSH selector is allowed to point at a subagent channel too.
        sub_events = [event(1, "root-A", "根", text="根消息"),
                      event(2, "child-A", "子代理", "root-A", text="子消息")]
        sub_agents = [{"id": "root-A", "name": "根"},
                      {"id": "child-A", "name": "子代理", "parent_agent_id": "root-A"}]
        sub_snap = snapshot(sub_events, agents=sub_agents)
        sub_snap["current_session"] = {"agent_id": "child-A", "revision": 7}
        sub_views = channel_views_from_snapshot(sub_snap, now_wall_ms=T)
        fresh = PanelUiModel(width=1320, height=640, screen_w=2560, screen_h=1440)
        fresh.update_frames(sub_views)
        self.assertEqual(fresh.view().selected_agent_id, "child-A")
        self.assertEqual(fresh.view().messages[0].text, "子消息")
        fresh.click("channel_menu")
        child_channel = next(c for c in fresh.view().agent_channels if c.agent_id == "child-A")
        self.assertEqual(child_channel.parent_agent_id, "root-A")
        self.assertIn("root-A", fresh.expanded_agent_ids,
                      "opening the menu auto-expands the selected child's ancestors")


if __name__ == "__main__":
    unittest.main(verbosity=2)
