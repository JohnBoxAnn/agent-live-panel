"""Queue motion, real TTL/eviction exits, watchdog reappearance, adaptive side."""
from __future__ import annotations

import json
import os
import sys
import tempfile
import time
import unittest
from dataclasses import replace
from pathlib import Path

# This file exercises the full optional-mode rendering retained for local builds.
os.environ["AGENT_PANEL_ENABLE_EXTRA_MODES"] = "1"

from PIL import ImageChops, ImageStat

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from agent_live_panel.interactive import DOCK_REVEAL_MS, PanelUiModel
from agent_live_panel.motion import CAPACITY, CONCISE_RETENTION_MS, FAST_EXIT_MS, QUEUE_TTL_MS, SLOW_EXIT_MS, FeedMotion
from agent_live_panel.render import (
    AgentChannel, CONTROL_WINDOW_HEIGHT, CONTROL_WINDOW_WIDTH, DEFAULT_OVERLAY_HEIGHT, DEFAULT_OVERLAY_WIDTH, FEED_CARD_SIDE_INSET, FEED_TOP_PADDING, MotionCard, SKY_BLUE, PanelMessage, PanelView,
    control_layout, message_animation_ms, panel_visual_key, render_controls, render_panel,
)

T = 1_000_000


def msg(index: int, received: int | None = None, *, text: str | None = None, origin: str = "explicit_report",
        channel: str = "agent.activity", status: str = "in_progress", key: str | None = None) -> PanelMessage:
    received = T - 5000 if received is None else int(received)
    text = text or f"消息{index}，三格滚动队列中的真实报告。"
    return PanelMessage(key=key or f"k{index}", seq=index, source="dsh.agent", channel=channel, label="进展" if channel == "agent.activity" else "已完成",
                        text=text, paragraphs=(text,), received_wall_ms=received,
                        age_ms=max(0, T - received), tone="activity" if channel == "agent.activity" else "result",
                        status=status, origin=origin, entrance_wall_ms=received)


def view(messages, watchdog=None, seq=10) -> PanelView:
    return PanelView("● 1 源", seq, mode="agent", messages=tuple(messages), watchdog=watchdog)


class MotionQueueTests(unittest.TestCase):
    def test_relative_age_ticks_live_from_original_receipt_per_entry(self):
        m = FeedMotion()
        # Both messages were received before this queue existed. Admission
        # must not rewind them to zero; each keeps its own durable receipt.
        first = m.update(view([msg(1, T - 5000), msg(2, T - 3000)]), T)
        self.assertEqual([x.age_ms for x in first.messages], [5000, 3000])
        self.assertEqual([e.entered_ms for e in m.entries], [T, T])
        self.assertEqual(m.snapshot_diagnostics(T)["entries"][0]["age_anchor_ms"], T - 5000)
        self.assertEqual([x.age_ms for x in m.frame(view([], seq=3), T + 999).messages], [5000, 3000])
        self.assertEqual([x.age_ms for x in m.frame(view([], seq=3), T + 1000).messages], [6000, 4000])
        just_under = m.frame(view([], seq=3), T + 3999)
        self.assertEqual([x.age_ms for x in just_under.messages], [8000, 6000])
        self.assertEqual(just_under.animation_ms, 0, "settled feed stays static between one-second label ticks")
        # A later arrival starts its own clock at zero; older entries keep ticking independently.
        m3 = msg(3, T + 4200)
        arriving = m.update(view([msg(1, T - 5000), msg(2, T - 3000), m3], seq=13), T + 4200)
        self.assertEqual([x.age_ms for x in arriving.messages], [9000, 7000, 0])
        self.assertEqual([c.message.age_ms for c in arriving.motion_cards], [9000, 7000, 0])
        self.assertEqual([e.entered_ms for e in m.entries], [T, T, T + 4200])
        later = m.frame(view([], seq=13), T + 5200)
        self.assertEqual([x.age_ms for x in later.messages], [10000, 8000, 1000])
        # Once settled, the static low-frequency path still carries the new age text.
        self.assertEqual(later.animation_ms, 0)
        self.assertEqual(later.motion_cards, ())
        img = render_panel(later, width=1320, height=640)
        self.assertEqual(img.size, (1320, 640))
        # No continuous idle churn: the same wall millisecond produces equal view, and age changes only on a second boundary.
        again = m.frame(view([], seq=13), T + 5200)
        self.assertEqual(again.messages, later.messages)
        self.assertNotEqual([x.age_ms for x in m.frame(view([], seq=13), T + 6199).messages], [x.age_ms for x in later.messages])
        aged = m.frame(view([], seq=13), T + 6200)
        self.assertEqual([x.age_ms for x in aged.messages], [11000, 9000, 2000])
        self.assertIsNotNone(ImageChops.difference(img, render_panel(aged, width=1320, height=640)).getbbox(),
                             "static rendered pixels must visibly refresh relative-time text")

    def test_age_survives_renderer_restart_and_mode_round_trip(self):
        old_agent = msg(1, T - 10_000, text="旧消息的年龄应继续增长，而不是重新归零。")
        reasoning = msg(2, T - 4_000, channel="game.strategy", text="保持距离，先观察敌人起手。")

        # Mode switches clear and rebuild the presentation queue for the newly
        # selected view. The same source message must keep its real receipt age.
        m = FeedMotion()
        initial = m.update(view([old_agent]), T)
        self.assertEqual([x.age_ms for x in initial.messages], [10_000])
        switched = m.update(replace(view([reasoning]), mode="reasoning"), T + 3000)
        self.assertEqual([x.seq for x in switched.messages], [2])
        self.assertEqual([x.age_ms for x in switched.messages], [7000])
        back = m.update(view([old_agent]), T + 5000)
        self.assertEqual([x.age_ms for x in back.messages], [15_000])
        self.assertEqual(back.animation_ms, 0, "an old message must not replay its entrance after switching back")

        # A fresh renderer process after a service/panel restart has no
        # in-memory queue, but the snapshot still carries the durable receipt.
        restarted = FeedMotion()
        resumed = restarted.update(view([old_agent]), T + 8000)
        self.assertEqual([x.age_ms for x in resumed.messages], [18_000])
        self.assertEqual(resumed.motion_cards, ())
        self.assertEqual(resumed.animation_ms, 0)
        diagnostics = restarted.snapshot_diagnostics(T + 8000)["entries"][0]
        self.assertEqual(diagnostics["age_anchor_ms"], T - 10_000)
        self.assertEqual(diagnostics["queued_at_ms"], T + 8000,
                         "TTL/presentation admission is distinct from the durable age anchor")

    def test_capacity_three_ttl_only_when_full_and_fast_push_excludes_ghost(self):
        m = FeedMotion()
        raw2 = view([msg(1), msg(2)])
        out = m.update(raw2, T)
        self.assertEqual([x.seq for x in out.messages], [1, 2])
        self.assertEqual(out.motion_cards, ())
        d = m.snapshot_diagnostics(T)
        self.assertEqual((d["capacity"], d["ttl_ms"], d["slow_exit_ms"], d["fast_exit_ms"]), (3, QUEUE_TTL_MS, SLOW_EXIT_MS, FAST_EXIT_MS))
        self.assertTrue(all(row["ttl_remaining_ms"] is None for row in d["entries"]))

        m3 = msg(3, T)
        out = m.update(view([msg(1), msg(2), m3], seq=13), T + 20)
        self.assertEqual([x.seq for x in out.messages], [1, 2, 3])
        self.assertEqual(len(out.motion_cards), 3)
        self.assertGreater(out.animation_ms, 0)
        self.assertEqual([x.phase for x in out.motion_cards], ["holding", "holding", "holding"])
        d = m.snapshot_diagnostics(T + 20)
        self.assertEqual(d["entries"][0]["ttl_remaining_ms"], QUEUE_TTL_MS)
        self.assertIsNone(d["entries"][1]["ttl_remaining_ms"])
        self.assertIsNone(d["entries"][2]["ttl_remaining_ms"])

        # A fourth real report pushes only the oldest; it becomes a fast ghost
        # excluded from the logical 3-message queue, while remaining opacity is real.
        m4 = msg(4, T + 420)
        out = m.update(view([msg(2), m3, m4], seq=14), T + 420)
        self.assertEqual([x.seq for x in out.messages], [2, 3, 4])
        self.assertEqual([(c.message.seq, c.phase) for c in out.motion_cards],
                         [(1, "pushed"), (2, "holding"), (3, "holding"), (4, "holding")])
        self.assertEqual((m.total_pushed, m.total_arrivals), (1, 4))
        d = m.snapshot_diagnostics(T + 420)
        self.assertIsNone(d["entries"][0]["ttl_remaining_ms"])
        self.assertEqual(d["entries"][1]["ttl_remaining_ms"], QUEUE_TTL_MS)  # new oldest gets fresh TTL
        self.assertTrue(all(row["ttl_remaining_ms"] is None for row in d["entries"][2:]))

        start_img = render_panel(out, width=1320, height=720)
        mid = m.frame(view([], seq=14), T + 420 + FAST_EXIT_MS / 2)
        ghost = mid.motion_cards[0]
        self.assertAlmostEqual(ghost.opacity, 0.5 ** 1.25, places=2)
        self.assertAlmostEqual(ghost.collapse, 0.5, places=2)
        self.assertEqual([x.seq for x in mid.messages], [2, 3, 4])
        mid_img = render_panel(mid, width=1320, height=720)
        self.assertIsNotNone(ImageChops.difference(start_img, mid_img).getbbox())
        # Top ghost area visibly fades toward charcoal as opacity/collapse fall.
        start_luma = sum(ImageStat.Stat(start_img.crop((32, 82, 1288, 185))).mean[:3]) / 3
        mid_luma = sum(ImageStat.Stat(mid_img.crop((32, 82, 1288, 185))).mean[:3]) / 3
        self.assertLess(mid_luma, start_luma)
        ended = m.frame(view([], seq=14), T + 420 + FAST_EXIT_MS + 1)
        self.assertEqual([c.message.seq for c in ended.motion_cards], [2, 3, 4], "entrance of new card is still active")
        self.assertTrue(all(c.phase == "holding" for c in ended.motion_cards))
        settled = m.frame(view([], seq=14), T + 420 + FAST_EXIT_MS + 2000)
        self.assertEqual(settled.motion_cards, ())
        self.assertEqual(settled.animation_ms, 0)
        self.assertEqual([x.seq for x in settled.messages], [2, 3, 4])
        self.assertEqual(render_panel(settled, width=1320, height=720).size, (1320, 720))

    def test_game_times_only_cards_older_than_the_newest_three_and_pushes_at_five(self):
        m = FeedMotion()
        cards = [msg(i) for i in range(1, 7)]
        game = replace(view(cards[:3]), mode="game")
        m.update(game, T)
        self.assertEqual(m.snapshot_diagnostics(T)["capacity"], 5)
        self.assertTrue(all(e.ttl_deadline_ms is None for e in m.entries))

        m.update(replace(game, messages=tuple(cards[:4])), T + 100)
        self.assertEqual([e.ttl_deadline_ms for e in m.entries],
                         [T + 100 + QUEUE_TTL_MS, None, None, None])
        full = m.update(replace(game, messages=tuple(cards[:5])), T + 500)
        self.assertEqual([x.seq for x in full.messages], [1, 2, 3, 4, 5])
        self.assertEqual([e.ttl_deadline_ms for e in m.entries],
                         [T + 100 + QUEUE_TTL_MS, T + 500 + QUEUE_TTL_MS, None, None, None])

        pushed = m.update(replace(game, messages=tuple(cards[1:])), T + 700)
        self.assertEqual([x.seq for x in pushed.messages], [2, 3, 4, 5, 6])
        self.assertEqual([(c.message.seq, c.phase) for c in pushed.motion_cards if c.phase != "holding"],
                         [(1, "pushed")])
        m.frame(game, T + 700 + int(FAST_EXIT_MS))
        self.assertEqual([e.message.seq for e in m.entries], [2, 3, 4, 5, 6])
        self.assertEqual([e.ttl_deadline_ms for e in m.entries],
                         [T + 500 + QUEUE_TTL_MS, T + 700 + QUEUE_TTL_MS, None, None, None])

    def test_game_excess_cards_fade_together_then_leave_three_without_deadlines(self):
        m = FeedMotion()
        game = replace(view([msg(i) for i in range(1, 6)]), mode="game")
        m.update(game, T)
        deadline = T + int(QUEUE_TTL_MS)
        self.assertEqual(m.frame(game, deadline - 1).motion_cards, ())
        fading = m.frame(game, deadline)
        self.assertEqual([c.phase for c in fading.motion_cards],
                         ["ttl_fading", "ttl_fading", "holding", "holding", "holding"])
        midway = m.frame(game, deadline + int(SLOW_EXIT_MS / 2))
        self.assertEqual([c.opacity for c in midway.motion_cards], [0.5, 0.5, 1.0, 1.0, 1.0])
        settled = m.frame(game, deadline + int(SLOW_EXIT_MS))
        self.assertEqual([x.seq for x in settled.messages], [3, 4, 5])
        self.assertTrue(all(e.ttl_deadline_ms is None for e in m.entries))
        self.assertEqual((m.total_expired, m.total_pushed), (2, 0))

    def test_game_burst_keeps_newest_cards_visible_when_wrapped_text_limits_space(self):
        for lines, visible in ((1, 5), (2, 4)):
            with self.subTest(lines=lines):
                cards = [msg(i, text="\n".join([f"Report {i}"] * lines)) for i in range(1, 6)]
                game = replace(view(cards), mode="game")
                motion = FeedMotion()
                motion.update(game, T)
                fading = motion.frame(game, T + int(QUEUE_TTL_MS))
                # At the first fade frame all five are still fully opaque.
                expected = replace(fading, messages=fading.messages[-visible:], motion_cards=(), animation_ms=0)
                actual_img = render_panel(fading, width=DEFAULT_OVERLAY_WIDTH, height=DEFAULT_OVERLAY_HEIGHT)
                expected_img = render_panel(expected, width=DEFAULT_OVERLAY_WIDTH, height=DEFAULT_OVERLAY_HEIGHT)
                self.assertIsNone(ImageChops.difference(actual_img, expected_img).convert("RGB").getbbox())

    def test_oldest_ttl_slow_fade_then_removal_and_next_fill_rearms_ttl(self):
        m = FeedMotion()
        m.update(view([msg(1), msg(2)]), T)
        m3, m4 = msg(3, T + 10), msg(4, T + 500)
        m.update(view([msg(1), msg(2), m3], seq=13), T + 10)
        out = m.update(view([msg(2), m3, m4], seq=14), T + 500)
        # Oldest m2 deadline is based on the time it became oldest while full.
        deadline = T + 500 + QUEUE_TTL_MS
        self.assertEqual(m.snapshot_diagnostics(T + 500)["entries"][1]["ttl_remaining_ms"], QUEUE_TTL_MS)
        ghost_gone = m.frame(view([], seq=14), T + 500 + FAST_EXIT_MS + 2000)
        self.assertTrue(all(c.phase == "holding" for c in ghost_gone.motion_cards))
        before = m.frame(view([], seq=14), deadline - 1)
        self.assertEqual(before.motion_cards, (), "settled holding cards use the static low-frequency path")
        self.assertEqual(before.animation_ms, 0)
        expired = m.frame(view([], seq=14), deadline)
        self.assertEqual([(c.message.seq, c.phase) for c in expired.motion_cards],
                         [(2, "ttl_fading"), (3, "holding"), (4, "holding")])
        self.assertEqual([x.seq for x in expired.messages], [2, 3, 4])
        self.assertEqual((m.total_expired, m.total_pushed), (1, 1))
        half = m.frame(view([], seq=14), deadline + SLOW_EXIT_MS / 2)
        g = half.motion_cards[0]
        self.assertEqual(g.phase, "ttl_fading")
        self.assertGreater(g.opacity, 0.0)
        self.assertLess(g.opacity, 1.0)
        self.assertAlmostEqual(g.opacity, 0.5, places=2)
        self.assertEqual(g.collapse, 1.0, "slow TTL fade keeps the card intact while its ink fades")
        early_img, half_img = render_panel(expired, width=1320, height=720), render_panel(half, width=1320, height=720)
        self.assertIsNotNone(ImageChops.difference(early_img, half_img).getbbox())
        # Slow exit lasts far longer than the 240 ms eviction: at +400 ms still visible/fading.
        later = m.frame(view([], seq=14), deadline + 400)
        self.assertEqual(later.motion_cards[0].phase, "ttl_fading")
        self.assertLess(later.motion_cards[0].opacity, 0.6)
        late = m.frame(view([], seq=14), deadline + SLOW_EXIT_MS * 0.84)
        self.assertLess(late.motion_cards[0].collapse, 1.0, "space folds away only near the end")
        gone = m.frame(view([], seq=14), deadline + SLOW_EXIT_MS + 1)
        self.assertEqual([x.seq for x in gone.messages], [3, 4])
        self.assertEqual(gone.motion_cards, ())
        d = m.snapshot_diagnostics(deadline + SLOW_EXIT_MS + 1)
        self.assertEqual(len(d["entries"]), 2)
        self.assertTrue(all(row["ttl_remaining_ms"] is None for row in d["entries"]))
        self.assertGreater(ImageStat.Stat(render_panel(half, width=1320, height=720)).stddev[0], 0)

        m5 = msg(5, int(deadline + SLOW_EXIT_MS + 100))
        now5 = int(deadline + SLOW_EXIT_MS + 100)
        out = m.update(view([m3, m4, m5], seq=15), now5)
        self.assertEqual([x.seq for x in out.messages], [3, 4, 5])
        self.assertEqual(m.snapshot_diagnostics(now5)["entries"][0]["ttl_remaining_ms"], QUEUE_TTL_MS)

    def test_new_arrival_accelerates_already_fading_ghost_without_opacity_jump(self):
        m = FeedMotion()
        m.update(view([msg(1), msg(2)]), T)
        m3, m4 = msg(3, T + 10), msg(4, T + 500)
        m.update(view([msg(1), msg(2), m3], seq=13), T + 10)
        m.update(view([msg(2), m3, m4], seq=14), T + 500)
        m.frame(view([], seq=14), T + 500 + FAST_EXIT_MS + 2000)
        deadline = T + 500 + QUEUE_TTL_MS
        m.frame(view([], seq=14), deadline + SLOW_EXIT_MS * 0.5)
        old_entry = next(e for e in m.entries if e.message.seq == 2)
        current_before = m._opacity(old_entry, deadline + SLOW_EXIT_MS * 0.5)
        m5 = msg(5, int(deadline + SLOW_EXIT_MS * 0.5 + 5))
        now5 = int(deadline + SLOW_EXIT_MS * 0.5 + 5)
        out = m.update(view([m3, m4, m5], seq=15), now5)
        ghost = next(c for c in out.motion_cards if c.message.seq == 2)
        self.assertEqual(ghost.phase, "pushed")
        self.assertAlmostEqual(ghost.opacity, current_before, delta=0.03, msg="accelerating exit must not flash back to full opacity")
        self.assertEqual([x.seq for x in out.messages], [3, 4, 5])
        done = m.frame(view([], seq=15), now5 + FAST_EXIT_MS + 1)
        self.assertNotIn(2, [c.message.seq for c in done.motion_cards])
        self.assertNotIn(1, [c.message.seq for c in done.motion_cards])

    def test_catchup_multiple_arrivals_keeps_exactly_newest_three_and_burst_ghosts_fade(self):
        m = FeedMotion()
        m.update(view([msg(1), msg(2)]), T)
        arrivals = [msg(i, T + i * 10) for i in range(3, 7)]
        out = m.update(view(arrivals[-3:], seq=16), T + 70)
        self.assertEqual([x.seq for x in out.messages], [4, 5, 6])
        self.assertTrue(all(c.message.seq in (4, 5, 6) for c in out.motion_cards if c.phase == "holding"))
        self.assertGreaterEqual(len([c for c in out.motion_cards if c.phase == "pushed"]), 1)
        img = render_panel(out, width=1320, height=720)  # burst stays bounded, never >3 real cards plus fast dust
        self.assertEqual(img.size, (1320, 720))
        done = m.frame(view([], seq=16), T + 70 + FAST_EXIT_MS + 1)
        self.assertEqual([c.message.seq for c in done.motion_cards], [4, 5, 6])

    def test_deduped_watchdog_reappears_only_after_rotated_out_and_not_duplicated_while_visible(self):
        m = FeedMotion()
        row_received = T

        def watch(last_seen: int) -> PanelMessage:
            return replace(msg(170, row_received, text="正在处理当前任务。", origin="runtime_watchdog",
                               key=f"watchdog:170:{last_seen}"), entrance_wall_ms=last_seen)

        r1, r2, r3 = msg(1), msg(2), msg(3)
        m.update(view([r1, r2, r3]), T + 50)
        w1 = watch(T + 100)
        out = m.update(view([r2, r3], watchdog=w1, seq=13), T + 100)
        self.assertEqual([x.seq for x in out.messages], [2, 3, 170])
        self.assertEqual([x.phase for x in out.motion_cards], ["pushed", "holding", "holding", "holding"])
        arrivals = m.total_arrivals
        # Same occurrence seen again in snapshot: no append, no push, no animation from heartbeat.
        out = m.update(view([r2, r3], watchdog=w1, seq=13), T + 150)
        self.assertEqual(m.total_arrivals, arrivals)
        self.assertEqual([x.seq for x in out.messages], [2, 3, 170])
        # New last_seen while the pulse is still visible: refresh age in place, no duplicate slot.
        w2 = watch(T + 200)
        out = m.update(view([r2, r3], watchdog=w2, seq=13), T + 200)
        self.assertEqual([x.seq for x in out.messages], [2, 3, 170])
        self.assertEqual(m.total_arrivals, arrivals)
        visible_wd = next(e for e in m.entries if e.message.origin == "runtime_watchdog")
        self.assertEqual(visible_wd.message.key, w1.key, "in-place refresh keeps the original queued occurrence, not a new age occurrence")
        self.assertEqual(visible_wd.message.received_wall_ms, w1.received_wall_ms)
        self.assertEqual(visible_wd.message.entrance_wall_ms, w1.entrance_wall_ms)
        self.assertEqual(visible_wd.entered_ms, T + 100, "queue admission remains the presentation timeline origin")
        m._advance(T + 1_250)  # clears the earlier fast ghost; does not advance last_now
        ticked = m._frame(view([], seq=13), T + 1_250)
        wd_live = next(e for e in ticked.messages if e.origin == "runtime_watchdog")
        self.assertEqual(wd_live.age_ms, 1_000)
        self.assertEqual(ticked.animation_ms, 0, "a later deduped heartbeat must not replay an already visible card")

        # Three newer real reports rotate the watchdog occurrence out completely.
        for seq, (recv, base) in zip((4, 5, 6), ((T + 300, [r3, w2]), (T + 400, [w2, msg(4, T + 300)]), (T + 500, [msg(4, T + 300), msg(5, T + 400)]))):
            out = m.update(view(base + [msg(seq, recv)], seq=seq + 10), recv + 5)
        self.assertEqual([x.seq for x in out.messages], [4, 5, 6])
        out = m.frame(view([], seq=16), T + 500 + FAST_EXIT_MS + 1)
        self.assertNotIn(170, [x.seq for x in out.messages])

        # Next accepted refresh (new last_seen, same seq/content) must roll back in as new occurrence.
        w3 = watch(T + 1000)
        before_reappear = m.total_arrivals
        out = m.update(view([msg(4, T + 300), msg(5, T + 400), msg(6, T + 500)], watchdog=w3, seq=16), T + 1000)
        self.assertEqual([x.seq for x in out.messages], [5, 6, 170])
        self.assertEqual(out.messages[-1].key, w3.key)
        self.assertIn("正在处理当前任务", out.messages[-1].text)
        self.assertEqual(m.total_arrivals, before_reappear + 1)
        self.assertGreater(out.animation_ms, 0)

    def test_static_fallback_watchdog_not_duplicated_on_motion_init(self):
        m = FeedMotion()
        row_received = T
        w = msg(170, T, text="正在处理当前任务。", origin="runtime_watchdog", key=f"watchdog:170:{T}")
        out = m.update(view([w], watchdog=w), T + 10)
        self.assertEqual(len(m.entries), 1)
        self.assertEqual([x.seq for x in out.messages], [170])
        self.assertEqual(m.total_arrivals, 1)
        # No real reports: view_from_snapshot fallback puts the newest pulse in
        # messages too. A dedupe refresh with new last_seen must update that
        # one occurrence in place, never append a second watchdog entry.
        w2 = replace(msg(170, row_received, text="正在处理当前任务。", origin="runtime_watchdog",
                         key=f"watchdog:170:{T + 500}"), entrance_wall_ms=T + 500)
        out = m.update(view([w2], watchdog=w2), T + 510)
        self.assertEqual(len(m.entries), 1)
        self.assertEqual(m.total_arrivals, 1)
        self.assertEqual(out.messages[0].key, w.key)
        self.assertEqual(out.messages[0].age_ms, 0)
        later = m.frame(view([], seq=170), T + 1_110)
        self.assertEqual(len(later.messages), 1)
        self.assertEqual(later.messages[0].age_ms, 1000)  # 1.1 seconds since original receipt at T
        # A heartbeat arriving after more than one second while still visible
        # advances liveness only; the card keeps counting from T.
        w_late = replace(msg(170, row_received, text="正在处理当前任务。", origin="runtime_watchdog",
                             key=f"watchdog:170:{T + 1_200}"), entrance_wall_ms=T + 1_200)
        out = m.update(view([w_late], watchdog=w_late), T + 1_210)
        self.assertEqual(len(m.entries), 1)
        self.assertEqual(out.messages[0].key, w.key)
        self.assertEqual(out.messages[0].age_ms, 1000)  # 1.2 s since original receipt, still "1 秒前", not reset to 刚刚
        self.assertEqual(out.animation_ms, 0)
        # Rebuilding the motion queue after a restart keeps the same anchor:
        # the refreshed last_seen must not make the watchdog look brand new.
        restarted = FeedMotion()
        latest = replace(w_late, received_wall_ms=T, entrance_wall_ms=T + 1_200)
        resumed = restarted.update(view([latest], watchdog=latest), T + 10_000)
        self.assertEqual(len(resumed.messages), 1)
        self.assertEqual(resumed.messages[0].age_ms, 10_000)
        self.assertEqual(restarted.snapshot_diagnostics(T + 10_000)["entries"][0]["age_anchor_ms"], T)

    def test_watchdog_reentry_starts_fresh_occurrence_but_mode_reset_resumes_active_anchor(self):
        m = FeedMotion()
        row_received = T - 5_000

        def pulse(seen: int) -> PanelMessage:
            return replace(msg(170, row_received, text="正在处理当前任务。",
                               origin="runtime_watchdog", key=f"watchdog:170:{seen}"),
                           entrance_wall_ms=seen)

        r1, r2, r3 = msg(1, T - 30_000), msg(2, T - 20_000), msg(3, T - 10_000)
        w0 = pulse(T - 5_000)
        out = m.update(view([r1, r2, r3], watchdog=w0), T)
        wd = next(x for x in out.messages if x.seq == 170)
        self.assertEqual(wd.age_ms, 5_000, "restart-style hydration uses the watchdog row's original receipt")
        self.assertEqual(m._watchdog_resume, ((170, row_received), row_received))

        # A heartbeat for the still-visible watchdog refreshes in place even
        # though last_seen is newer. Neither anchor nor card moves.
        w0b = pulse(T + 1_000)
        out = m.update(view([r2, r3], watchdog=w0b), T + 1_000)
        wd = next(x for x in out.messages if x.seq == 170)
        self.assertEqual((wd.key, wd.age_ms), (w0.key, 6_000))
        self.assertEqual(m.total_arrivals, 4)

        # Three newer real reports push the watchdog out; its resume cursor
        # is cleared so the next accepted refresh is a genuinely new arrival.
        r4, r5 = msg(4, T + 2_000, text="新的真实消息4"), msg(5, T + 3_000, text="新的真实消息5")
        r6 = msg(6, T + 4_000, text="新的真实消息6")
        for batch, current, now in (([r2, r3, r4], r4, T + 2_000), ([r3, r4, r5], r5, T + 3_000),
                                    ([r4, r5, r6], r6, T + 4_000)):
            out = m.update(view(batch, seq=10 + current.seq), now)
        self.assertEqual([x.seq for x in out.messages], [4, 5, 6])
        old_wd = next(entry for entry in m.entries if entry.message.seq == 170)
        self.assertEqual(old_wd.phase, "pushed")
        self.assertIsNone(m._watchdog_resume)
        gone = m.frame(view([], seq=16), T + 4_000 + FAST_EXIT_MS + 1)
        self.assertNotIn(170, [x.seq for x in gone.messages])

        # The next refresh must age from its accepted server occurrence time
        # (last_seen), not from the stale row receipt fifteen seconds earlier.
        w1 = pulse(T + 10_000)
        out = m.update(view([r4, r5, r6], watchdog=w1, seq=16), T + 10_000)
        wd = next(x for x in out.messages if x.seq == 170)
        self.assertEqual((wd.key, wd.age_ms), (w1.key, 0))
        self.assertEqual(wd.received_wall_ms, row_received)
        self.assertGreater(out.animation_ms, 0)
        self.assertEqual(m._watchdog_resume, ((170, row_received), T + 10_000))
        later = m.frame(view([], seq=16), T + 12_500)
        wd = next(x for x in later.messages if x.seq == 170)
        self.assertEqual(wd.age_ms, 2_000, "the new occurrence continues ticking on its refresh anchor")

        # A mode round trip while that occurrence is visible resumes the same
        # anchor. Switching modes must neither reset to "刚刚" nor jump back
        # to the original row receipt.
        reasoning = msg(9, T - 2_000, channel="game.strategy", text="保持距离，先观察敌人起手。")
        m.update(replace(view([reasoning]), mode="reasoning"), T + 13_000)
        self.assertEqual(m._watchdog_resume, ((170, row_received), T + 10_000))
        # A fresh heartbeat arrived just before switching back. Its new key
        # must not replay the entrance or rewind the resumed visible timer.
        w_latest = pulse(T + 14_900)
        back = m.update(view([r5, r6], watchdog=w_latest, seq=16), T + 15_000)
        wd = next(x for x in back.messages if x.seq == 170)
        self.assertEqual((wd.key, wd.age_ms), (w_latest.key, 5_000))
        self.assertEqual(back.animation_ms, 0)
        w2 = pulse(T + 16_000)
        refreshed = m.update(view([r5, r6], watchdog=w2, seq=16), T + 16_000)
        wd = next(x for x in refreshed.messages if x.seq == 170)
        self.assertEqual((wd.key, wd.age_ms), (w_latest.key, 6_000),
                         "after resuming, in-place heartbeat still preserves the new occurrence anchor")

    def test_viewstate_persists_watchdog_resume_anchor_across_renderer_restart(self):
        from scripts.agent_panel_overlay import ViewState

        base = int(time.time() * 1000)
        row_received, anchor = base - 60_000, base - 1_000
        pulse_text = "正在处理当前任务。"

        def pulse(seen: int) -> PanelMessage:
            return replace(msg(170, row_received, text=pulse_text, origin="runtime_watchdog",
                               key=f"watchdog:170:{seen}"), entrance_wall_ms=seen)

        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "renderer_motion.json"
            first_ui = PanelUiModel(width=1320, height=640, screen_w=2560, screen_h=1440)
            first = ViewState(first_ui, motion_state_path=path)
            # Simulate the active re-admitted occurrence anchor surviving from
            # an earlier in-process refresh, then let ViewState update/persist.
            first.motion.restore_watchdog_resume({"seq": 170, "received_wall_ms": row_received,
                                                  "age_anchor_ms": anchor})
            w0 = pulse(base - 500)
            first.update(view([w0], watchdog=w0))
            saved = json.loads(path.read_text(encoding="utf-8"))
            self.assertEqual(saved["version"], 2)
            self.assertEqual(saved["watchdog_resume"], {"seq": 170, "received_wall_ms": row_received,
                                                        "age_anchor_ms": anchor})
            self.assertEqual(saved["channels"]["*"], saved["watchdog_resume"])

            # A brand-new ViewState simulates a full renderer process restart.
            second_ui = PanelUiModel(width=1320, height=640, screen_w=2560, screen_h=1440)
            second = ViewState(second_ui, motion_state_path=path)
            self.assertEqual(second.motion.watchdog_resume_state(),
                             {"seq": 170, "received_wall_ms": row_received, "age_anchor_ms": anchor})
            w1 = pulse(base + 500)
            resumed = second.motion.update(view([w1], watchdog=w1), base + 4_000)
            wd = next(x for x in resumed.messages if x.seq == 170)
            self.assertEqual((wd.key, wd.age_ms), (w1.key, 5_000),
                             "persisted occurrence anchor survives renderer restart and newer heartbeat key")
            self.assertEqual(second.motion.snapshot_diagnostics(base + 4_000)["entries"][0]["age_anchor_ms"], anchor)

    def test_hydrated_old_watchdog_is_queued_oldest_and_pushed_by_next_report(self):
        m = FeedMotion()
        row_received = T - 60_000

        def heartbeat(seen: int) -> PanelMessage:
            return replace(msg(170, row_received, text="正在处理当前任务。", origin="runtime_watchdog",
                               key=f"watchdog:170:{seen}"), entrance_wall_ms=seen)

        r1, r2 = msg(1, T - 20_000), msg(2, T - 10_000)
        wd = heartbeat(T - 500)
        # Hydration after a restart: the watchdog's heartbeat is recent but
        # its original receipt is older than both real reports. Internal queue
        # order, display order and TTL/eviction order must all agree with age.
        out = m.update(view([r1, r2], watchdog=wd), T)
        self.assertEqual([entry.message.seq for entry in m.entries], [170, 1, 2])
        self.assertEqual([message.seq for message in out.messages], [170, 1, 2])
        self.assertEqual([message.age_ms for message in out.messages], [60_000, 20_000, 10_000])
        self.assertEqual(m.snapshot_diagnostics(T)["entries"][0]["ttl_remaining_ms"], QUEUE_TTL_MS)

        # Round-trip through a mode that clears the motion queue. The active
        # watchdog occurrence resumes its old anchor and must stay first.
        reasoning = msg(9, T - 2_000, channel="game.strategy", text="保持距离，先观察敌人起手。")
        m.update(replace(view([reasoning]), mode="reasoning"), T + 1_000)
        wd_resumed = heartbeat(T + 2_500)
        back = m.update(view([r1, r2], watchdog=wd_resumed), T + 3_000)
        self.assertEqual([entry.message.seq for entry in m.entries], [170, 1, 2])
        self.assertEqual([message.seq for message in back.messages], [170, 1, 2])
        wd_entry = m.entries[0]
        self.assertEqual((wd_entry.message.key, wd_entry.age_anchor_ms), (wd_resumed.key, row_received))
        self.assertEqual(next(x for x in back.messages if x.seq == 170).age_ms, 63_000)
        self.assertEqual(m.snapshot_diagnostics(T + 3_000)["entries"][0]["ttl_remaining_ms"], QUEUE_TTL_MS)

        # An in-place heartbeat does not extend the already-armed TTL deadline.
        wd_live = heartbeat(T + 4_000)
        holding = m.update(view([r1, r2], watchdog=wd_live), T + 4_000)
        wd_entry = m.entries[0]
        self.assertEqual((wd_entry.message.key, wd_entry.age_anchor_ms), (wd_resumed.key, row_received))
        self.assertEqual(next(x for x in holding.messages if x.seq == 170).age_ms, 64_000)
        self.assertEqual(m.snapshot_diagnostics(T + 4_000)["entries"][0]["ttl_remaining_ms"], 11_000.0)

        # The very next real report must push the oldest VISIBLE card: the
        # watchdog. It must not silently push r1 while leaving the watchdog on
        # screen. Its resume cursor is cleared with the eviction.
        r3 = msg(3, T + 5_000, text="新的真实进展，应当挤掉看门狗。")
        pushed = m.update(view([r1, r2, r3], seq=16), T + 5_000)
        self.assertEqual([message.seq for message in pushed.messages], [1, 2, 3])
        old_wd = next(entry for entry in m.entries if entry.message.seq == 170)
        self.assertEqual(old_wd.phase, "pushed")
        self.assertEqual(m.total_pushed, 1)
        self.assertIsNone(m._watchdog_resume)
        self.assertEqual([entry.message.seq for entry in m._live()], [1, 2, 3])

        # After the ghost is gone, only a genuinely newer accepted heartbeat
        # re-admits the watchdog as a fresh newest card with a refresh anchor.
        wd_reborn = heartbeat(T + 6_000)
        reborn = m.update(view([r1, r2, r3], watchdog=wd_reborn, seq=16), T + 6_000)
        self.assertEqual([message.seq for message in reborn.messages], [2, 3, 170])
        self.assertEqual(next(x for x in reborn.messages if x.seq == 170).age_ms, 0)
        self.assertEqual(m._watchdog_resume, ((170, row_received), T + 6_000))
        self.assertGreater(reborn.animation_ms, 0)

    def test_hydrated_full_queue_watchdog_ttl_expires_unless_pushed_or_genuinely_reentered(self):
        m = FeedMotion()
        row_received = T - 30_000

        def heartbeat(seen: int) -> PanelMessage:
            return replace(msg(170, row_received, text="正在处理当前任务。", origin="runtime_watchdog",
                               key=f"watchdog:170:{seen}"), entrance_wall_ms=seen)

        out = m.update(view([msg(1, T - 20_000), msg(2, T - 10_000)], watchdog=heartbeat(T - 200)), T)
        self.assertEqual([message.seq for message in out.messages], [170, 1, 2])
        m.update(view([], seq=10), T + 8_000)
        wd = next(entry for entry in m.entries if entry.message.seq == 170)
        self.assertEqual(wd.ttl_deadline_ms, T + QUEUE_TTL_MS, "heartbeat keeps the armed deadline")
        self.assertEqual(wd.phase, "holding")
        # Nothing arrives after the heartbeat: TTL really enters slow exit at
        # its original deadline and releases the slot after SLOW_EXIT_MS.
        fading = m.frame(view([], seq=10), T + QUEUE_TTL_MS)
        self.assertEqual([(card.message.seq, card.phase) for card in fading.motion_cards][:1],
                         [(170, "ttl_fading")])
        self.assertEqual(m.total_expired, 1)
        gone = m.frame(view([], seq=10), T + QUEUE_TTL_MS + SLOW_EXIT_MS + 1)
        self.assertEqual([message.seq for message in gone.messages], [1, 2])
        self.assertIsNone(m._watchdog_resume)
        self.assertTrue(all(entry.message.seq != 170 for entry in m.entries))

    def test_watchdog_in_place_refresh_requires_same_owner_and_durable_row(self):
        m = FeedMotion()
        durable_row = T - 5_000

        def pulse(owner: str, seq: int, received: int, seen: int, name: str) -> PanelMessage:
            key = json.dumps(["watchdog", owner, seq, seen], ensure_ascii=False, separators=(",", ":"))
            return replace(msg(seq, received, text="正在处理当前任务。", origin="runtime_watchdog",
                               key=key), agent_id=owner, agent_name=name, entrance_wall_ms=seen)

        a1 = pulse("agent:A", 170, durable_row, T + 100, "甲")
        out = m.update(view([a1], watchdog=a1), T + 100)
        self.assertEqual([entry.message.agent_id for entry in m.entries], ["agent:A"])
        self.assertEqual(m.total_arrivals, 1)
        self.assertEqual(m._last_watchdog_key, a1.key)
        self.assertEqual(m._watchdog_resume, ((170, durable_row), durable_row))
        a2 = pulse("agent:A", 170, durable_row, T + 500, "甲")
        out = m.update(view([a2], watchdog=a2), T + 500)
        self.assertEqual(m.total_arrivals, 1)
        self.assertEqual(out.messages[0].key, a1.key,
                         "same owner+seq+received refreshes in place and keeps its occurrence key")
        self.assertEqual(m._last_watchdog_key, a2.key)
        self.assertEqual(m._watchdog_resume, ((170, durable_row), durable_row))

        # Same seq and received time but another owner is a different occurrence.
        b1 = pulse("agent:B", 170, durable_row, T + 800, "乙")
        out = m.update(view([b1], watchdog=b1), T + 800)
        old_a = next(entry for entry in m.entries if entry.message.agent_id == "agent:A")
        live_b = [entry for entry in m._live() if entry.message.agent_id == "agent:B"]
        self.assertEqual(old_a.phase, "pushed")
        self.assertEqual([entry.message.key for entry in live_b], [b1.key])
        self.assertEqual(m.total_arrivals, 2)
        self.assertEqual(m.total_pushed, 1)
        self.assertEqual(m._last_watchdog_key, b1.key)
        self.assertEqual(m._watchdog_resume, ((170, durable_row), T + 800))
        self.assertEqual(out.messages[0].agent_name, "乙")
        m.update(view([b1], watchdog=b1), T + 900)
        self.assertEqual(m.total_arrivals, 2, "repeated poll of the replacement key is idempotent")

        # A newer durable row for the same owner also replaces the old generic
        # occurrence and moves the resume cursor to the new row/anchor.
        newer_row = T - 1_500
        b2 = pulse("agent:B", 171, newer_row, T + 2_000, "乙")
        m.update(view([b2], watchdog=b2), T + 2_000)
        old_b = next(entry for entry in m.entries if entry.message.key == b1.key)
        self.assertEqual(old_b.phase, "pushed")
        self.assertEqual([entry.message.key for entry in m._live()], [b2.key])
        self.assertEqual(m.total_arrivals, 3)
        self.assertEqual(m._last_watchdog_key, b2.key)
        self.assertEqual(m._watchdog_resume, ((171, newer_row), T + 2_000))

    def test_ttl_fading_watchdog_does_not_revive_or_pretend_refresh_succeeded(self):
        m = FeedMotion()
        durable_row = T - 30_000

        def heartbeat(seen: int) -> PanelMessage:
            return replace(msg(170, durable_row, text="正在处理当前任务。", origin="runtime_watchdog",
                               key=f"watchdog:170:{seen}"), entrance_wall_ms=seen)

        w0 = heartbeat(T - 200)
        m.update(view([msg(1, T - 20_000), msg(2, T - 10_000)], watchdog=w0), T)
        deadline = T + int(QUEUE_TTL_MS)
        fading = m.frame(view([], seq=10), deadline)
        self.assertEqual([(c.message.seq, c.phase) for c in fading.motion_cards][:1],
                         [(170, "ttl_fading")])
        entry = next(item for item in m.entries if item.message.seq == 170)
        snapshot_before = (entry.phase, entry.exit_start_ms, entry.exit_duration_ms,
                           entry.exit_from, entry.age_anchor_ms)
        resume_before = m._watchdog_resume
        w1 = heartbeat(deadline + 100)
        ignored = m.update(view([msg(1, T - 20_000), msg(2, T - 10_000)], watchdog=w1),
                           deadline + 100)
        entry = next(item for item in m.entries if item.message.seq == 170)
        self.assertEqual((entry.phase, entry.exit_start_ms, entry.exit_duration_ms,
                          entry.exit_from, entry.age_anchor_ms), snapshot_before)
        self.assertIsNone(entry.ttl_deadline_ms)
        self.assertEqual(m._watchdog_resume, resume_before)
        self.assertEqual(m._last_watchdog_key, w1.key,
                         "the refused refresh is still observed, so the same row cannot re-enter after the fade")
        self.assertLess(next(c.opacity for c in ignored.motion_cards if c.message.seq == 170), 1.0)
        self.assertEqual(m.total_arrivals, 3)

        # The original fade still finishes at its original deadline window.
        gone = m.frame(view([], seq=10), deadline + SLOW_EXIT_MS + 1)
        self.assertNotIn(170, [message.seq for message in gone.messages])
        self.assertIsNone(m._watchdog_resume)
        # The same refused snapshot occurrence must not resurrect itself.
        stale_snapshot = m.update(view([msg(1, T - 20_000), msg(2, T - 10_000)], watchdog=w1),
                                  deadline + SLOW_EXIT_MS + 200)
        self.assertNotIn(170, [message.seq for message in stale_snapshot.messages])
        # Only after the old occurrence is fully gone does a later accepted
        # last_seen become a fresh, animated occurrence anchored to that last_seen.
        w2 = heartbeat(deadline + SLOW_EXIT_MS + 500)
        reborn = m.update(view([msg(1, T - 20_000), msg(2, T - 10_000)], watchdog=w2),
                          deadline + SLOW_EXIT_MS + 500)
        next_wd = next(message for message in reborn.messages if message.seq == 170)
        self.assertEqual((next_wd.key, next_wd.age_ms), (w2.key, 0))
        self.assertGreater(reborn.animation_ms, 0)
        self.assertEqual(m._watchdog_resume, ((170, durable_row), deadline + int(SLOW_EXIT_MS) + 500))

    def test_seen_key_trim_never_forgets_an_active_message(self):
        m = FeedMotion()
        history: list[PanelMessage] = []
        for index in range(1, 401):
            history.append(msg(index, T - 1000 - (400 - index) * 10))
            frames = m.update(view(history[-3:]), T)
        self.assertEqual([message.seq for message in frames.messages], [398, 399, 400])
        live = [entry for entry in m.entries if entry.phase in ("holding", "ttl_fading")]
        self.assertEqual([entry.message.seq for entry in live], [398, 399, 400])
        self.assertEqual(m.total_arrivals, 400, "trimming seen keys must not re-admit an active card")


class AdaptiveControlSideTests(unittest.TestCase):
    def test_default_overlay_width_user_selected_1080_height_restored(self):
        self.assertEqual(DEFAULT_OVERLAY_HEIGHT, 640, "user clarified: shrink WIDTH, keep height640")
        self.assertEqual(DEFAULT_OVERLAY_WIDTH, 1080)
        self.assertEqual(1320 - DEFAULT_OVERLAY_WIDTH, 240)
        reduction = (1320 - DEFAULT_OVERLAY_WIDTH) / 1320
        self.assertGreaterEqual(reduction, 1 / 8 - 1e-9)
        self.assertLessEqual(reduction, 1 / 5 + 1e-9)
        self.assertAlmostEqual(reduction, 2 / 11, places=3)
        m = PanelUiModel(width=DEFAULT_OVERLAY_WIDTH, height=DEFAULT_OVERLAY_HEIGHT, screen_w=2560, screen_h=1440)
        self.assertEqual((m.x, m.y, m.control_side, m.control_position()), (1455, 24, "right", (2400, 45)))
        self.assertEqual(m._right_attach_offset(), 945)
        card_right = m.x + m.width - FEED_CARD_SIDE_INSET
        self.assertEqual(card_right, 2503)
        button = control_layout(CONTROL_WINDOW_WIDTH, CONTROL_WINDOW_HEIGHT, m.view())["collapse_toggle"]
        self.assertEqual(button, (117, 5, 151, 35), "compact original button size is NOT enlarged")
        button_left = m.control_position()[0] + button[0]
        button_right_last = m.control_position()[0] + button[2]
        self.assertEqual(button_left, 2517)
        self.assertEqual(button_left - card_right, 14, "14px actual visible button to visible card, ignoring transparent plate")
        self.assertEqual(2560 - (button_right_last + 1), 8, "actual compact button has8px screen margin")
        self.assertEqual(m._preferred_side(1455), "right")
        self.assertEqual(m._preferred_side(1456), "left")
        # Old saved anchors (including interim v1.8-v1.11 homes) migrate to current1080 runtime home1455.
        for old_x in (1070, 1178, 1210, 1216, 1375, 1450):
            saved = {"x": old_x, "y": 24, "restore_x": old_x, "restore_y": 24, "docked_edge": None}
            loaded = PanelUiModel(width=DEFAULT_OVERLAY_WIDTH, height=DEFAULT_OVERLAY_HEIGHT, screen_w=2560, screen_h=1440, persisted=saved)
            self.assertEqual((loaded.x, loaded.y, loaded.restore_xy, loaded.control_position()), (1455, 24, (1455, 24), (2400, 45)))
        custom = PanelUiModel(width=DEFAULT_OVERLAY_WIDTH, height=DEFAULT_OVERLAY_HEIGHT, screen_w=2560, screen_h=1440,
                              persisted={"x": 900, "y": 120, "restore_x": 900, "restore_y": 120})
        self.assertEqual((custom.x, custom.y, custom.control_position()), (900, 120, (1845, 141)))
        long_text = "正在验证紧凑面板中的三格消息排版，每条消息都包含足够多的公开进展内容并保持完整可读。" * 2
        cards = [msg(i, T + i, text=long_text) for i in (1, 2, 3)]
        messages = tuple(replace(c, paragraphs=(long_text,), age_ms=i * 1000) for i, c in enumerate(cards, 1))
        img = render_panel(view(messages), width=DEFAULT_OVERLAY_WIDTH, height=DEFAULT_OVERLAY_HEIGHT)
        self.assertEqual(img.size, (1080, 640))
        self.assertEqual(img.getpixel((5, 5))[3], 0)
        alpha = img.getchannel("A")
        # Count three distinct visible card bands (row has any alpha >0).
        runs, start = [], None
        for y in range(img.height):
            row = alpha.crop((0, y, img.width, y + 1)).getextrema()[1]
            visible = row > 0
            if visible and start is None:
                start = y
            elif not visible and start is not None:
                runs.append((start, y))
                start = None
        if start is not None:
            runs.append((start, img.height))
        self.assertEqual(len(runs), 3, f"all three multi-line cards fit at narrowed width without losing a slot: {runs}")
        self.assertGreaterEqual(runs[0][0], 20)
        self.assertLessEqual(runs[-1][1], img.height - 15, "last card is not clipped at height640")

    def test_old_default_anchors_migrate_to_snug_home_but_custom_positions_survive(self):
        # Shipped prior defaults x1070/v1.8 x1178/older x1216 at y24 migrate.
        for old_x in (1070, 1178, 1216):
            saved = {"x": old_x, "y": 24, "restore_x": old_x, "restore_y": 24, "docked_edge": None, "control_side": "right"}
            m = PanelUiModel(width=1320, height=640, screen_w=2560, screen_h=1440, persisted=saved)
            self.assertEqual((m.x, m.y, m.restore_xy, m.control_side, m.control_position()), (1215, 24, (1215, 24), "right", (2400, 45)))
        # A position the user actually dragged to is preserved.
        m = PanelUiModel(width=1320, height=640, screen_w=2560, screen_h=1440,
                         persisted={"x": 800, "y": 120, "restore_x": 800, "restore_y": 120})
        self.assertEqual((m.x, m.y, m.control_position(), m.control_side), (800, 120, (1985, 141), "right"))
        # Docked panel restores to new snug home via migrated restore_xy; saved dock transient x is not rewritten.
        m = PanelUiModel(width=1320, height=640, screen_w=2560, screen_h=1440,
                         persisted={"x": 1070, "y": 24, "restore_x": 1070, "restore_y": 24, "docked_edge": "right", "control_side": "right"})
        self.assertEqual(m.restore_xy, (1215, 24))
        self.assertEqual(m.docked_edge, "right")
        m.click("collapse_toggle")
        self.assertEqual((m.x, m.y, m.control_position(), m.docked_edge), (1215, 24, (2400, 45), None))

    def test_viewstate_collapsed_fade_uses_monotonic_clock_and_hides_whole_feed(self):
        # Regression for v1.6: live snapshot returned raw motion frame and
        # bypassed collapsed UI state (icon changed, body never hid).
        from scripts.agent_panel_overlay import ViewState
        m = PanelUiModel(width=1320, height=640, screen_w=2560, screen_h=1440)
        state = ViewState(m)
        state.update(view([msg(1, T), msg(2, T + 10), msg(3, T + 20)], seq=3))
        start = time.monotonic() * 1000.0
        self.assertTrue(m.click("collapse_toggle", now_ms=start)["collapsed"])
        time.sleep(.035)
        mid = state.snapshot()
        self.assertTrue(mid.collapsed)
        self.assertGreater(mid.body_opacity, 0.0)
        self.assertLess(mid.body_opacity, 1.0, "monotonic ms must not be compared with epoch ms and jump straight to 0")
        self.assertIsNotNone(render_panel(mid, width=1320, height=640).getbbox())
        time.sleep(.18)
        hidden = state.snapshot()
        self.assertTrue(hidden.collapsed)
        self.assertEqual(hidden.body_opacity, 0.0)
        self.assertEqual(max(p[3] for p in render_panel(hidden, width=1320, height=640).getdata()), 0, "whole feed becomes fully transparent")
        start_expand = time.monotonic() * 1000.0
        self.assertEqual(m.click("collapse_toggle", now_ms=start_expand)["type"], "expand")
        time.sleep(.045)
        growing = state.snapshot()
        self.assertFalse(growing.collapsed)
        self.assertGreater(growing.body_opacity, 0.0)
        self.assertLess(growing.body_opacity, 1.0)
        time.sleep(.22)
        restored = state.snapshot()
        self.assertEqual((restored.collapsed, restored.body_opacity), (False, 1.0))
        self.assertIsNotNone(render_panel(restored, width=1320, height=640).getbbox())
        self.assertLess(m._shell_anim_duration, 200.0)

    def test_plus_on_docked_panel_clears_dock_and_restores_nearest_docked_geometry(self):
        m = PanelUiModel(width=1320, height=640, screen_w=2560, screen_h=1440)
        self.assertEqual((m.x, m.y, m.control_side), (1215, 24, "right"))
        m.drag_control_to(2400, 300)
        self.assertEqual(m.finish_control_drag()["type"], "docked")
        m.dock_tick(400.0, None)
        self.assertEqual((m.control_position(), m.window_positions()[1]), ((2440, 300), (2570, 279)))
        evt = m.click("collapse_toggle", now_ms=time.monotonic() * 1000)
        self.assertEqual((evt["type"], m.collapsed, m.docked_edge), ("expand", False, None))
        self.assertEqual((m.x, m.y, m.control_position(), m.control_side), (1215, 279, (2400, 300), "right"))
        self.assertEqual(m.restore_xy, (1215, 279))
        self.assertEqual(m.body_opacity, 1.0)
        # The dock-derived position is now the collapse anchor too, so a
        # subsequent manual collapse/expand keeps it instead of jumping back
        # to the old pre-dock top-right position.
        self.assertEqual(m.click("collapse_toggle")["type"], "collapse")
        self.assertEqual(m.click("collapse_toggle")["type"], "expand")
        self.assertEqual((m.x, m.y, m.control_position()), (1215, 279, (2400, 300)))

    def test_edge_restore_honors_current_right_dock_instead_of_stale_restore_position(self):
        # Reproduces the live 1080x640 renderer state: it was docked on the
        # right at y=190 after an earlier free position (1310,233) had been
        # saved. Showing it must stay at the dock's right-side row, not jump
        # back to the saved top/right area.
        saved = {"x": 1455, "y": 169, "restore_x": 1310, "restore_y": 233,
                 "collapsed": False, "docked_edge": "right", "control_side": "right"}
        m = PanelUiModel(width=1080, height=640, screen_w=2560, screen_h=1440, persisted=saved)
        self.assertEqual(m.window_positions()[0], (2440, 190))
        evt = m.click("restore")
        self.assertEqual((evt["type"], evt["x"], evt["y"]), ("restore", 1455, 169))
        self.assertEqual((m.x, m.y, m.restore_xy, m.control_side), (1455, 169, (1455, 169), "right"))
        self.assertEqual((m.control_position(), m.window_positions()[1]), ((2400, 190), (1455, 169)))
        self.assertIsNone(m.persist()["docked_edge"])
        self.assertEqual((m.persist()["restore_x"], m.persist()["restore_y"]), (1455, 169))
        # Manual collapse after this restore uses the freshly adopted anchor.
        self.assertEqual(m.click("collapse_toggle")["type"], "collapse")
        self.assertEqual(m.click("collapse_toggle")["type"], "expand")
        self.assertEqual((m.x, m.y, m.control_position(), m.restore_xy), (1455, 169, (2400, 190), (1455, 169)))
        clone = PanelUiModel(width=1080, height=640, screen_w=2560, screen_h=1440, persisted=m.persist())
        self.assertEqual((clone.x, clone.y, clone.control_position(), clone.docked_edge), (1455, 169, (2400, 190), None))

    def test_edge_restore_maps_all_four_docks_to_nearest_fully_visible_position(self):
        cases = [
            ((2400, 300), "right", (1215, 279), (2400, 300)),
            ((-95, 400), "left", (0, 379), (1185, 400)),
            ((1500, -12), "top", (315, 0), (1500, 21)),
            ((1500, 1350), "bottom", (315, 800), (1500, 821)),
        ]
        for click_action in ("collapse_toggle", "restore"):
            for start, edge, expected_xy, expected_control in cases:
                with self.subTest(action=click_action, edge=edge):
                    m = PanelUiModel(width=1320, height=640, screen_w=2560, screen_h=1440)
                    m.drag_control_to(*start)
                    evt = m.finish_control_drag()
                    self.assertEqual((evt["type"], evt["edge"]), ("docked", edge))
                    m.dock_tick(400.0, None)
                    self.assertEqual(m.restore_xy, (1215, 24), "pre-dock anchor intentionally differs")
                    out = m.click(click_action, now_ms=1000.0)
                    self.assertIsNotNone(out)
                    self.assertEqual(out["type"], "restore" if click_action == "restore" else "expand")
                    self.assertEqual((m.x, m.y, m.restore_xy), (*expected_xy, expected_xy))
                    self.assertEqual((m.control_position(), m.control_side), (expected_control, "right"))
                    self.assertIsNone(m.docked_edge)
                    self.assertIsNone(m.persist()["docked_edge"])
                    rect = m._column_screen_rect(*m.control_position())
                    self.assertTrue(0 <= rect[0] < rect[2] <= 2560, (edge, rect))
                    self.assertTrue(0 <= rect[1] < rect[3] <= 1440, (edge, rect))

    def test_released_pointer_on_sliding_path_does_not_immediately_reopen_hidden_dock(self):
        m = PanelUiModel(width=1320, height=720, screen_w=2560, screen_h=1440)
        m.drag_control_to(2385, 400)
        self.assertEqual(m.finish_control_drag()["type"], "docked")
        released_pointer = (2531, 423)
        # The capsule slides through this stationary pointer's x range. Without
        # arming suppression it would count as hover and bounce back open.
        for _ in range(15):
            m.dock_tick(30.0, released_pointer)
        self.assertEqual(m.control_position(), (2440, 400))
        self.assertFalse(m._dock_desired_shown)
        m.dock_tick(0.0, released_pointer)   # outside final 8px handle: suppression disarms without reveal
        self.assertFalse(m._dock_hover_suppressed)
        self.assertEqual(m.control_position(), (2440, 400))
        # Deliberately pointing at the final sliver now reveals normally.
        m.dock_tick(0.0, (2555, 423)); m.dock_tick(DOCK_REVEAL_MS, (2555, 423))
        self.assertEqual(m.control_position(), (2400, 400))

    def test_default_right_canonical_artwork_hits_menus_and_compact_geometry(self):
        m = PanelUiModel(width=1320, height=720, screen_w=2560, screen_h=1440)
        # Controls right; only the two actual compact glass buttons count for distance.
        self.assertEqual((m.control_side, m.control_position(), m.x, m.y), ("right", (2400, 45), 1215, 24))
        card_right = m.x + m.width - FEED_CARD_SIDE_INSET
        actual_button = control_layout(CONTROL_WINDOW_WIDTH, CONTROL_WINDOW_HEIGHT, m.view())["collapse_toggle"]
        actual_button_left = m.control_position()[0] + actual_button[0]
        actual_button_right_last = m.control_position()[0] + actual_button[2]
        self.assertEqual(actual_button_left - card_right, 14, "distance is from actual semi-transparent buttons, not backing")
        self.assertEqual(2560 - (actual_button_right_last + 1), 8, "compact button right edge has8px screen margin")
        self.assertEqual(m._preferred_side(1215), "right")     # exactly 25px transparent window gutter fits
        self.assertEqual(m._preferred_side(1216), "left")
        self.assertEqual(m._preferred_side(1178), "right")
        self.assertEqual(m._preferred_side(1070), "right")
        self.assertEqual(m._preferred_side(620), "right")
        self.assertEqual(m._preferred_side(1240), "left")
        self.assertEqual(m._preferred_side(0), "right")
        # Move the right-attached group left: body=(745,179), canvas origin1930 still fully on-screen.
        actual = m.move_control_to(1930, 200)
        self.assertEqual((m.x, m.y, m.control_side), (745, 179, "right"))
        self.assertEqual(actual, (1930, 200))
        ctrl_rect = (actual[0], actual[1], actual[0] + CONTROL_WINDOW_WIDTH, actual[1] + CONTROL_WINDOW_HEIGHT)
        self.assertEqual((ctrl_rect[0] + actual_button[0]) - (m.x + m.width - FEED_CARD_SIDE_INSET), 14, "actual button gap stays14 as the group moves")
        self.assertEqual(ctrl_rect[2], 1930 + 160)             # entire canonical canvas stays on screen
        self.assertLessEqual(ctrl_rect[2], 2560)
        view_right = m.view()
        layout = control_layout(CONTROL_WINDOW_WIDTH, CONTROL_WINDOW_HEIGHT, view_right)
        # v1.7 ordering: collapse TOP, mode dots below; same canonical artwork on either side.
        # Compact original button size stays unchanged; transparent backing does not count.
        self.assertEqual(layout["collapse_toggle"], (117, 5, 151, 35))
        self.assertEqual(layout["mode_menu"], (117, 39, 151, 69))
        self.assertEqual(m.hit(134, 20), "collapse_toggle")
        self.assertEqual(m.hit(134, 54), "mode_menu")
        self.assertTrue(m.control_region_hit(134, 37))         # capsule gap drag handle
        self.assertFalse(m.control_region_hit(30, 30))         # transparent dropdown room only
        m.pointer_hover(134, 54)
        idle = render_controls(m.view(), width=CONTROL_WINDOW_WIDTH, height=CONTROL_WINDOW_HEIGHT)
        # v1.12: capsule backing is transparent; only two separate semi-transparent buttons remain.
        for gap_point in ((134, 37), (134, 1), (134, 72), (110, 10), (110, 54), (134, 3)):
            self.assertEqual(idle.getpixel(gap_point)[3], 0, f"no opaque backing/outline at {gap_point}")
        self.assertEqual(idle.getpixel((124, 11))[3], 166, "inactive collapse glass")
        hover_px = idle.getpixel((layout["mode_menu"][0] + 7, layout["mode_menu"][1] + 6))
        self.assertEqual(hover_px[:3], SKY_BLUE, "right-side mode button painted blue exactly where hit")
        self.assertEqual(hover_px[3], 198, "hover blue button is semi-transparent")
        self.assertEqual(idle.getchannel("A").getbbox(), (117, 5, 152, 70), "actual compact buttons bounds117..151; gap/backdrop alpha0")
        # State-machine pointer clicks: lower mode dots opens the dropdown below the column.
        self.assertEqual(m.pointer_down(134, 54), "mode_menu")
        self.assertEqual(m.pointer_up(134, 54), {"type": "menu", "open": True})
        opened = control_layout(CONTROL_WINDOW_WIDTH, CONTROL_WINDOW_HEIGHT, m.view())
        game = opened["mode:game"]
        self.assertEqual(game, (88, 188, 156, 220))
        gx, gy = 100, (game[1] + game[3]) // 2
        self.assertEqual(m.hit(gx, gy), "mode:game")
        self.assertTrue(m.control_region_hit(gx, gy))
        menu_img = render_controls(m.view())
        active_px = menu_img.getpixel((94, 168))
        self.assertEqual(active_px[:3], SKY_BLUE, "active Agent row blue at canonical menu position")
        self.assertEqual(active_px[3], 204, "selected mode glass is semi-transparent")
        m.pointer_down(gx, gy); self.assertEqual(m.pointer_up(gx, gy), {"type": "mode_change", "mode": "game"})
        m.pointer_down(134, 54); m.pointer_up(134, 54)
        agent_row = control_layout(CONTROL_WINDOW_WIDTH, CONTROL_WINDOW_HEIGHT, m.view())["mode:agent"]
        ax, ay = 100, (agent_row[1] + agent_row[3]) // 2
        m.pointer_down(ax, ay); m.pointer_up(ax, ay)
        self.assertEqual(m.view().mode, "agent")
        m.pointer_down(134, 20); self.assertEqual(m.pointer_up(134, 20)["type"], "collapse")
        m.pointer_down(134, 20); self.assertEqual(m.pointer_up(134, 20)["type"], "expand")
        # Right-of-feed canonical control dragged to right edge hides to an 8px sliver.
        moved = m.drag_control_to(2500, 400)
        self.assertEqual((moved, m.control_side, m.x, m.y), ((2400, 400), "right", 1215, 379))
        evt = m.finish_control_drag()
        self.assertEqual((evt["type"], evt["edge"]), ("docked", "right"))
        m.dock_tick(400.0, None)
        self.assertEqual(m.control_position(), (2440, 400))
        col = m._column_screen_rect(*m.control_position())
        self.assertEqual((col[0], 2560 - col[0]), (2552, 8))
        self.assertGreater(m.dock_tick(400.0, (2555, 420)), 0)
        m.dock_tick(0.0, (2555, 420)); m.dock_tick(DOCK_REVEAL_MS, (2555, 420))
        self.assertEqual(m.control_position(), (2400, 400))
        self.assertEqual(m._column_screen_rect(2400, 400), (2512, 401, 2556, 473))
        # Dragging the revealed right-side column inward restores both, still attached right.
        m.drag_control_to(1900, 300)
        evt = m.finish_control_drag()
        self.assertEqual((evt["type"], m.control_side, m.control_position()), ("dropped", "right", (1900, 300)))
        self.assertEqual((m.x, m.y), (715, 279))
        m.reset()
        self.assertEqual((m.control_side, m.control_position()), ("right", (2400, 45)))


class ConciseMotionTests(unittest.TestCase):
    @staticmethod
    def concise_view(messages) -> PanelView:
        return PanelView("", 0, mode="concise", messages=tuple(messages))

    def test_concise_retains_older_card_for_window_then_settles_to_newest(self):
        m = FeedMotion()
        old = msg(1, T - 5000, text="旧消息仍按简洁格式显示。")
        initial = m.update(self.concise_view([old]), T)
        self.assertEqual([x.seq for x in initial.messages], [1])
        self.assertEqual(initial.motion_cards, ())
        self.assertEqual(m.snapshot_diagnostics(T)["capacity"], 3)
        initial_img = render_panel(initial, width=1080, height=640, alpha=232)
        initial_bbox = initial_img.getchannel("A").getbbox()
        self.assertLessEqual(initial_bbox[3], FEED_TOP_PADDING + 100)

        new = replace(msg(2, T, text="新消息第一句。新消息第二句。新消息第三句。新消息第四句。"),
                      paragraphs=("新消息第一句。", "新消息第二句。", "新消息第三句。", "新消息第四句。"))
        start = m.update(self.concise_view([new]), T)
        self.assertEqual([c.message.seq for c in start.motion_cards], [1, 2])
        self.assertEqual([c.phase for c in start.motion_cards], ["holding", "holding"],
                         "a new card must not immediately push the old one when the burst has room")
        self.assertEqual([x.seq for x in start.messages], [1, 2])
        self.assertEqual(start.motion_cards[0].opacity, 1.0, "old card stays fully readable during retention")
        self.assertEqual(start.motion_cards[1].opacity, 0.0)
        diagnostics = m.snapshot_diagnostics(T)
        self.assertEqual(diagnostics["capacity"], 3)
        self.assertEqual(diagnostics["concise_retention_ms"], CONCISE_RETENTION_MS)
        self.assertAlmostEqual(diagnostics["entries"][0]["ttl_remaining_ms"], CONCISE_RETENTION_MS, places=3)
        self.assertIsNone(diagnostics["entries"][1]["ttl_remaining_ms"])

        mid = m.frame(self.concise_view([]), T + 120)
        self.assertEqual(len(mid.motion_cards), 2)
        retained, incoming = mid.motion_cards
        self.assertEqual((retained.phase, incoming.phase), ("holding", "holding"))
        self.assertEqual((retained.opacity, retained.collapse), (1.0, 1.0))
        self.assertTrue(0.0 < incoming.opacity < 1.0)
        mid_img = render_panel(mid, width=1080, height=640, alpha=232)
        mid_bbox = mid_img.getchannel("A").getbbox()
        self.assertEqual(mid_bbox[1], FEED_TOP_PADDING)
        self.assertGreater(mid_bbox[3], initial_bbox[3] + 10,
                           "retention must visibly show both compact cards at once")
        self.assertIsNotNone(ImageChops.difference(initial_img, mid_img).getbbox())

        # The final ~12% of the entrance clock lies in the LUT-identity alpha
        # range. It cannot change a pixel, so the per-frame clock stops early.
        total_anim = message_animation_ms(new)
        still_fading = m.frame(self.concise_view([]), T + int(total_anim * 0.87))
        self.assertEqual(len(still_fading.motion_cards), 2)
        self.assertLess(still_fading.motion_cards[1].opacity, 1.0)
        visually_done = m.frame(self.concise_view([]), T + int(total_anim * 0.88))
        self.assertEqual(visually_done.motion_cards, ())
        self.assertEqual(visually_done.animation_ms, 0)
        self.assertEqual([x.seq for x in visually_done.messages], [1, 2])

        # Entrance ends well before retention. With no motion left, the static
        # compact stack must still paint both retained cards.
        quiet_at = T + total_anim + 1
        quiet = m.frame(self.concise_view([]), quiet_at)
        self.assertEqual(quiet.motion_cards, ())
        self.assertEqual(quiet.animation_ms, 0)
        self.assertEqual([x.seq for x in quiet.messages], [1, 2])
        quiet_img = render_panel(quiet, width=1080, height=640, alpha=232)
        self.assertGreater(quiet_img.getchannel("A").getbbox()[3], initial_bbox[3] + 10)
        self.assertIsNone(ImageChops.difference(render_panel(visually_done, width=1080, height=640, alpha=232),
                                                quiet_img).getbbox(),
                          "early visual completion must land on identical pixels")

        expiring = m.frame(self.concise_view([]), T + CONCISE_RETENTION_MS)
        self.assertEqual([c.message.seq for c in expiring.motion_cards], [1, 2])
        self.assertEqual([c.phase for c in expiring.motion_cards], ["ttl_fading", "holding"])
        self.assertEqual([x.seq for x in expiring.messages], [1, 2])
        fading = m.frame(self.concise_view([]), T + CONCISE_RETENTION_MS + SLOW_EXIT_MS / 2)
        self.assertTrue(0.0 < fading.motion_cards[0].opacity < 1.0)

        settled = m.frame(self.concise_view([]), T + CONCISE_RETENTION_MS + SLOW_EXIT_MS + 1)
        self.assertEqual(settled.motion_cards, ())
        self.assertEqual(settled.animation_ms, 0)
        self.assertEqual([x.seq for x in settled.messages], [2])
        settled_img = render_panel(settled, width=1080, height=640, alpha=232)
        self.assertLessEqual(settled_img.getchannel("A").getbbox()[3], FEED_TOP_PADDING + 100,
                             "after retention only one compact card remains")
        late = m.frame(self.concise_view([]), T + 30_000)
        self.assertEqual(late.motion_cards, ())
        self.assertEqual(late.animation_ms, 0)
        self.assertEqual([x.seq for x in late.messages], [2], "the newest concise card never TTL-expires")
        self.assertEqual(late, settled, "concise views stay byte-stable while idle so the overlay can skip repaints")
        self.assertIsNone(ImageChops.difference(settled_img,
                          render_panel(late, width=1080, height=640, alpha=232)).getbbox(),
                          "settled concise card stays full contrast and does not fade with age")

    def test_three_concise_cards_share_retention_then_only_newest_remains(self):
        m = FeedMotion()
        first, second, third = msg(1, T - 5000, text="第一条简洁消息。"), msg(2, T, text="第二条简洁消息。"), msg(3, T + 100, text="第三条简洁消息。")
        initial_bbox = render_panel(m.update(self.concise_view([first]), T),
                                    width=1080, height=640, alpha=232).getchannel("A").getbbox()
        m.update(self.concise_view([first]), T)
        shown = m.update(self.concise_view([second]), T)
        self.assertEqual([c.phase for c in shown.motion_cards], ["holding", "holding"])
        burst = m.update(self.concise_view([third]), T + 100)
        self.assertEqual([c.message.seq for c in burst.motion_cards], [1, 2, 3])
        self.assertEqual([c.phase for c in burst.motion_cards], ["holding", "holding", "holding"])
        self.assertEqual([x.seq for x in burst.messages], [1, 2, 3])
        burst_mid = m.frame(self.concise_view([]), T + 220)
        self.assertEqual(len(burst_mid.motion_cards), 3)
        self.assertTrue(all(c.opacity > 0.002 for c in burst_mid.motion_cards))
        burst_bbox = render_panel(burst_mid, width=1080, height=640, alpha=232).getchannel("A").getbbox()
        self.assertGreater(burst_bbox[3], initial_bbox[3] + 100,
                           "three compact layers must be visible in the burst")
        diagnostics = m.snapshot_diagnostics(T + 100)
        self.assertEqual([row["ttl_remaining_ms"] is None for row in diagnostics["entries"]], [False, False, True])
        self.assertAlmostEqual(diagnostics["entries"][0]["ttl_remaining_ms"], CONCISE_RETENTION_MS, places=3)
        self.assertAlmostEqual(diagnostics["entries"][1]["ttl_remaining_ms"], CONCISE_RETENTION_MS, places=3)

        quiet = m.frame(self.concise_view([]), T + 100 + message_animation_ms(third) + 1)
        self.assertEqual(quiet.motion_cards, ())
        self.assertEqual(quiet.animation_ms, 0)
        self.assertEqual([x.seq for x in quiet.messages], [1, 2, 3])
        quiet_img = render_panel(quiet, width=1080, height=640, alpha=232)
        self.assertGreater(quiet_img.getchannel("A").getbbox()[3], initial_bbox[3] + 100,
                           "static concise rendering must keep all three retained cards")
        deadline = T + 100 + CONCISE_RETENTION_MS
        still = m.frame(self.concise_view([]), deadline - 1)
        self.assertEqual([x.seq for x in still.messages], [1, 2, 3])
        self.assertEqual(still, quiet, "three retained concise cards stay stable while waiting for their window")
        expiring = m.frame(self.concise_view([]), deadline)
        self.assertEqual([c.phase for c in expiring.motion_cards],
                         ["ttl_fading", "ttl_fading", "holding"])
        settled = m.frame(self.concise_view([]), deadline + SLOW_EXIT_MS + 1)
        self.assertEqual(settled.motion_cards, ())
        self.assertEqual([x.seq for x in settled.messages], [3])
        late = m.frame(self.concise_view([]), T + 40_000)
        self.assertEqual([x.seq for x in late.messages], [3])

    def test_fourth_concise_card_pushes_only_oldest_and_renews_retention(self):
        m = FeedMotion()
        messages = [msg(1, T - 5000), msg(2, T), msg(3, T + 100), msg(4, T + 1000)]
        m.update(self.concise_view([messages[0]]), T)
        m.update(self.concise_view([messages[1]]), T)
        m.update(self.concise_view([messages[2]]), T + 100)
        self.assertEqual(m.snapshot_diagnostics(T + 100)["capacity"], 3)
        fourth = m.update(self.concise_view([messages[3]]), T + 1000)
        self.assertEqual([c.message.seq for c in fourth.motion_cards], [1, 2, 3, 4])
        self.assertEqual([c.phase for c in fourth.motion_cards], ["pushed", "holding", "holding", "holding"])
        self.assertEqual([x.seq for x in fourth.messages], [2, 3, 4])
        self.assertEqual(m.total_pushed, 1)
        diagnostics = m.snapshot_diagnostics(T + 1000)
        rows = {row["seq"]: row for row in diagnostics["entries"]}
        self.assertIsNone(rows[1]["ttl_remaining_ms"])
        self.assertAlmostEqual(rows[2]["ttl_remaining_ms"], CONCISE_RETENTION_MS, places=3)
        self.assertAlmostEqual(rows[3]["ttl_remaining_ms"], CONCISE_RETENTION_MS, places=3)
        self.assertIsNone(rows[4]["ttl_remaining_ms"])
        after_ghost = m.frame(self.concise_view([]), T + 1000 + FAST_EXIT_MS + 1)
        self.assertEqual([c.phase for c in after_ghost.motion_cards],
                         ["holding", "holding", "holding"])
        self.assertEqual([x.seq for x in after_ghost.messages], [2, 3, 4])
        deadline = T + 1000 + CONCISE_RETENTION_MS
        expiring = m.frame(self.concise_view([]), deadline)
        self.assertEqual([c.phase for c in expiring.motion_cards],
                         ["ttl_fading", "ttl_fading", "holding"])
        settled = m.frame(self.concise_view([]), deadline + SLOW_EXIT_MS + 1)
        self.assertEqual([x.seq for x in settled.messages], [4])
        self.assertEqual(settled.motion_cards, ())

    def test_concise_watchdog_fallback_refreshes_in_place_without_churn(self):
        m = FeedMotion()
        w1 = msg(7, T - 5000, text="正在处理当前任务。", origin="runtime_watchdog", key="watchdog:7:950000")
        first = m.update(self.concise_view([w1]), T)
        self.assertEqual([x.seq for x in first.messages], [7])
        arrivals = m.total_arrivals
        w2 = replace(w1, key="watchdog:7:1001000", entrance_wall_ms=T + 1000)
        refreshed = m.update(self.concise_view([w2]), T + 1000)
        self.assertEqual([x.seq for x in refreshed.messages], [7])
        self.assertEqual(m.total_arrivals, arrivals, "same durable watchdog row must not churn the concise slot")
        self.assertEqual(len(m.entries), 1)
        self.assertEqual(refreshed.motion_cards, ())
        late = m.frame(self.concise_view([]), T + 30_000)
        self.assertEqual([x.seq for x in late.messages], [7], "watchdog fallback also persists without TTL fade")

    def test_visual_key_ignores_nonrendered_metadata_and_tracks_real_pixels(self):
        text = "视觉键只比较真正会被渲染的字段。"
        message = msg(1, T - 5000, text=text)
        base = PanelView("● 1 源", 5, mode="concise", messages=(message,), animation_ms=0)
        metadata_changed = replace(base, status="● 2 源", seq=99, ui_revision=1234,
                                   agent_channels=(AgentChannel("a", "Agent A", online=True),),
                                   selected_agent_id="a", dsh_current_agent_id="dsh-session",
                                   dsh_current_revision=7, channel_page=2)
        self.assertEqual(panel_visual_key(base), panel_visual_key(metadata_changed),
                         "non-rendered channel/status/DSH metadata must not trigger a repaint")
        self.assertIsNone(ImageChops.difference(render_panel(base, width=1080, height=640),
                                               render_panel(metadata_changed, width=1080, height=640)).getbbox())
        for changed in (replace(base, messages=(replace(message, text="换了一行文字。"),)),
                        replace(base, animation_ms=T),
                        replace(base, motion_cards=(MotionCard(message),)),
                        replace(base, body_opacity=0.5),
                        replace(base, show_agent_names=True),
                        replace(base, menu_open=True)):
            self.assertNotEqual(panel_visual_key(base), panel_visual_key(changed))
        self.assertEqual(panel_visual_key(replace(base, docked_edge="right")),
                         panel_visual_key(replace(base, body_opacity=0.0)))


if __name__ == "__main__":
    unittest.main(verbosity=2)
