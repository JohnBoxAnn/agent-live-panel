"""Presentation-only rolling queue motion with TTL slow fade and fast eviction.

This module never changes transport events or the service queue. It turns the
latest public messages into a small animated timeline with real wall-clock
deadlines. Each card keeps an explicit age anchor: ordinary messages use the
service's durable original receipt time, while a watchdog pulse that is newly
admitted after being rotated out uses that refresh's occurrence time. Queue
admission itself is never the age anchor, so restarting the renderer or
switching modes cannot rewind visible timers. Queue order follows the same
effective age anchors, so the oldest visible card (watchdog included) is the
one a new report pushes out when full. Game keeps the newest three cards
without deadlines and can temporarily hold two older cards. A
still-visible watchdog refresh only refreshes liveness in place; it never
duplicates or replays the card.
"""
from __future__ import annotations

from dataclasses import dataclass, replace
from typing import Any, Mapping

from .render import (
    ALPHA_FULL_THRESHOLD, ALL_AGENTS, LEGACY_AGENT_ID, MotionCard, PanelMessage, PanelView,
    _GAME_MAX_MESSAGES, is_watchdog_key, message_animation_ms, valid_agent_id,
)

CAPACITY = 3
GAME_STEADY_CAPACITY = 3
QUEUE_TTL_MS = 12_000.0
SLOW_EXIT_MS = 1_800.0        # deadline expiry: gradual fade/collapse
FAST_EXIT_MS = 240.0          # pushed out by a newer arrival: quick dismiss
CONCISE_RETENTION_MS = 3_000.0  # older concise cards wait this long after the last arrival


@dataclass
class _Entry:
    message: PanelMessage
    entered_ms: int
    age_anchor_ms: int
    phase: str = "holding"          # holding | ttl_fading | pushed
    exit_start_ms: float = 0.0
    exit_duration_ms: float = 0.0
    exit_from: float = 1.0
    ttl_deadline_ms: float | None = None


def _clamp01(value: float) -> float:
    return max(0.0, min(1.0, float(value)))


def _smooth(value: float) -> float:
    value = _clamp01(value)
    return value * value * (3.0 - 2.0 * value)


def _animation_origin(message: PanelMessage) -> int:
    return int(message.entrance_wall_ms or message.received_wall_ms)


class FeedMotion:
    """Stateful presentation timeline advanced by snapshot polling timestamps."""

    def __init__(self, *, capacity: int = CAPACITY, ttl_ms: float = QUEUE_TTL_MS,
                 slow_ms: float = SLOW_EXIT_MS, fast_ms: float = FAST_EXIT_MS,
                 concise_retention_ms: float = CONCISE_RETENTION_MS) -> None:
        self._default_capacity = max(1, int(capacity))
        self.ttl_ms, self.slow_ms, self.fast_ms = float(ttl_ms), float(slow_ms), float(fast_ms)
        self.concise_retention_ms = max(0.0, float(concise_retention_ms))
        self.entries: list[_Entry] = []
        self._seen_real: set[str] = set()
        self._last_watchdog_key: str | None = None
        # Active watchdog row -> the age anchor of its visible occurrence.
        # This survives reset() so a mode round trip resumes the same timer;
        # it is forgotten as soon as the occurrence is pushed out or expires.
        self._watchdog_resume: tuple[tuple[int, int], int] | None = None
        # Latest accepted last_seen observed for the active row. When the card
        # is retired this becomes the durable "do not revive this occurrence"
        # watermark below.
        self._watchdog_seen: tuple[tuple[int, int], int] | None = None
        # Retired row -> highest observed last_seen. Unlike `_watchdog_resume`
        # this is preserved across reset/mode switches and persisted, so an
        # old still-active store row cannot be hydrated back as a new card.
        self._watchdog_retired: tuple[tuple[int, int], int] | None = None
        self._mode: str | None = None
        self._initialized = False
        self._concise_keep_until = 0.0
        self.last_now_ms = 0
        self.total_arrivals = 0
        self.total_pushed = 0
        self.total_expired = 0

    @property
    def capacity(self) -> int:
        # update() sets the mode before admitting the first snapshot candidate.
        return _GAME_MAX_MESSAGES if self._mode == "game" else self._default_capacity

    def reset(self) -> None:
        self.entries.clear()
        self._seen_real.clear()
        self._last_watchdog_key = None
        self._mode = None
        self._initialized = False
        self._concise_keep_until = 0.0

    def _is_auto_generic(self, message: PanelMessage) -> bool:
        return message.origin == "runtime_watchdog" and is_watchdog_key(message.key)

    @staticmethod
    def _same_watchdog_occurrence(left: PanelMessage, right: PanelMessage) -> bool:
        """Same durable row and owner; only last_seen/display metadata may differ."""
        return (left.agent_id == right.agent_id
                and int(left.seq) == int(right.seq)
                and int(left.received_wall_ms) == int(right.received_wall_ms))

    @staticmethod
    def _watchdog_row(message: PanelMessage) -> tuple[int, int]:
        return int(message.seq), int(message.received_wall_ms or message.entrance_wall_ms)

    @staticmethod
    def _watchdog_occurrence_ms(message: PanelMessage) -> int:
        # For auto-generic messages render.py sets entrance_wall_ms to the
        # accepted refresh's last_seen_wall_ms; received_wall_ms stays the
        # original durable row receipt for ordinary elapsed-time accounting.
        return int(message.entrance_wall_ms or message.received_wall_ms)

    def _hydration_anchor(self, message: PanelMessage) -> int:
        """Age anchor used to rebuild chronological queue order after reset."""
        if self._is_auto_generic(message) and self._watchdog_resume is not None:
            row = self._watchdog_row(message)
            if self._watchdog_resume[0] == row:
                return int(self._watchdog_resume[1])
        return int(message.received_wall_ms or message.entrance_wall_ms)

    def _remember_watchdog(self, entry: _Entry) -> None:
        if self._is_auto_generic(entry.message):
            self._watchdog_resume = (self._watchdog_row(entry.message), int(entry.age_anchor_ms))

    def _set_watchdog_seen(self, row: tuple[int, int], occurrence_ms: int) -> None:
        seen = int(occurrence_ms)
        if self._watchdog_seen is not None and self._watchdog_seen[0] == row:
            seen = max(seen, int(self._watchdog_seen[1]))
        self._watchdog_seen = (row, seen)

    def _mark_watchdog_retired(self, row: tuple[int, int], occurrence_ms: int) -> None:
        retired = int(occurrence_ms)
        if self._watchdog_retired is not None and self._watchdog_retired[0] == row:
            retired = max(retired, int(self._watchdog_retired[1]))
        self._watchdog_retired = (row, retired)

    def _is_watchdog_retired(self, message: PanelMessage) -> bool:
        if not self._is_auto_generic(message) or self._watchdog_retired is None:
            return False
        row = self._watchdog_row(message)
        if self._watchdog_retired[0] != row:
            return False
        if int(self._watchdog_occurrence_ms(message)) > int(self._watchdog_retired[1]):
            return False
        # If a crash happened during a fade, both resume and retired may have
        # been persisted. The retired watermark wins for this occurrence.
        if self._watchdog_resume is not None and self._watchdog_resume[0] == row:
            self._watchdog_resume = None
        return True

    def _forget_watchdog(self, entry: _Entry) -> None:
        if not self._is_auto_generic(entry.message):
            return
        row = self._watchdog_row(entry.message)
        observed = int(entry.message.entrance_wall_ms or entry.age_anchor_ms)
        if self._watchdog_seen is not None and self._watchdog_seen[0] == row:
            observed = max(observed, int(self._watchdog_seen[1]))
            self._watchdog_seen = None
        self._mark_watchdog_retired(row, observed)
        if self._watchdog_resume is not None and self._watchdog_resume[0] == row:
            self._watchdog_resume = None

    def watchdog_resume_state(self) -> dict[str, int] | None:
        """Small serializable presentation cursor for the renderer to persist."""
        if self._watchdog_resume is None:
            return None
        (seq, received), anchor = self._watchdog_resume
        return {"seq": int(seq), "received_wall_ms": int(received), "age_anchor_ms": int(anchor)}

    def restore_watchdog_resume(self, state: object) -> None:
        """Restore only a valid active watchdog occurrence cursor from disk."""
        self._watchdog_resume = None
        if not isinstance(state, dict):
            return
        values = [state.get(name) for name in ("seq", "received_wall_ms", "age_anchor_ms")]
        if any(isinstance(value, bool) or not isinstance(value, int) or value < 0 for value in values):
            return
        seq, received, anchor = values
        if seq <= 0 or received <= 0 or anchor <= 0:
            return
        self._watchdog_resume = ((seq, received), anchor)

    def watchdog_retired_state(self) -> dict[str, int] | None:
        if self._watchdog_retired is None:
            return None
        (seq, received), observed = self._watchdog_retired
        return {"seq": int(seq), "received_wall_ms": int(received),
                "last_seen_wall_ms": int(observed)}

    def restore_watchdog_retired(self, state: object) -> None:
        self._watchdog_retired = None
        if not isinstance(state, dict):
            return
        values = [state.get(name) for name in ("seq", "received_wall_ms", "last_seen_wall_ms")]
        if any(isinstance(value, bool) or not isinstance(value, int) or value <= 0 for value in values):
            return
        seq, received, observed = values
        self._watchdog_retired = ((seq, received), observed)

    def _live(self) -> list[_Entry]:
        return [entry for entry in self.entries if entry.phase in ("holding", "ttl_fading")]

    def _opacity(self, entry: _Entry, now: float) -> float:
        if entry.phase == "holding":
            if self._mode == "concise":
                origin = _animation_origin(entry.message)
                total = message_animation_ms(entry.message)
                elapsed = now - origin
                if 0 <= elapsed < total:
                    # Concise uses the same entrance clock as the full feed,
                    # but fades the single compact card as one unit. The
                    # eased opacity is also captured if this card is pushed
                    # mid-entrance, so its ghost does not pop to full alpha.
                    p = _clamp01(elapsed / max(1, total))
                    opacity = 1.0 - (1.0 - p) ** 3
                    return 1.0 if opacity >= ALPHA_FULL_THRESHOLD else opacity
            return 1.0
        p = _clamp01((now - entry.exit_start_ms) / max(1.0, entry.exit_duration_ms))
        if entry.phase == "ttl_fading":
            return entry.exit_from * (1.0 - _smooth(p))
        # Fast eviction: smooth ease-out, still visibly quick at the start.
        return entry.exit_from * (1.0 - _smooth(p)) ** 1.25

    def _begin_exit(self, entry: _Entry, phase: str, now: float, duration: float) -> None:
        if entry.phase == "pushed":
            return
        entry.exit_from = self._opacity(entry, now)
        entry.phase = phase
        entry.exit_start_ms = float(now)
        entry.exit_duration_ms = float(duration)
        entry.ttl_deadline_ms = None
        if phase == "ttl_fading":
            self.total_expired += 1
            if self._is_auto_generic(entry.message):
                row = self._watchdog_row(entry.message)
                observed = int(entry.message.entrance_wall_ms or entry.age_anchor_ms)
                if self._watchdog_seen is not None and self._watchdog_seen[0] == row:
                    observed = max(observed, int(self._watchdog_seen[1]))
                self._mark_watchdog_retired(row, observed)
                if self._watchdog_resume is not None and self._watchdog_resume[0] == row:
                    self._watchdog_resume = None
        elif phase == "pushed":
            self.total_pushed += 1
            self._forget_watchdog(entry)

    def _refresh_ttl(self, now: float) -> None:
        if self._mode == "concise":
            # Concise keeps up to three recent cards for a short shared window;
            # every admission renews that window. Only the newest is permanent
            # (until a newer arrival): the older cards fade once the window ends.
            holding = [entry for entry in self.entries if entry.phase == "holding"]
            newest = holding[-1] if holding else None
            for entry in self.entries:
                if entry.phase == "holding":
                    entry.ttl_deadline_ms = (None if entry is newest or not self._concise_keep_until
                                             else float(self._concise_keep_until))
            return
        live = self._live()
        # Agent and Reasoning time only the oldest card when full. Game
        # starts a separate clock as each card leaves the newest three.
        steady = GAME_STEADY_CAPACITY if self._mode == "game" else self.capacity - 1
        excess = len(live) - steady
        for index, entry in enumerate(live):
            if entry.phase != "holding":
                continue
            if index >= excess:
                entry.ttl_deadline_ms = None
            elif entry.ttl_deadline_ms is None:
                entry.ttl_deadline_ms = now + self.ttl_ms

    def _arrive(self, message: PanelMessage, now: float, *, animate: bool = True,
                age_anchor_ms: int | None = None) -> None:
        live = self._live()
        if len(live) >= self.capacity:
            victim = live[0]
            if animate:
                self._begin_exit(victim, "pushed", now, self.fast_ms)
            else:
                self.entries.remove(victim)
                self._forget_watchdog(victim)
        if age_anchor_ms is None:
            # Ordinary messages age from durable original receipt. Generic
            # watchdog hydration also uses this baseline unless the watchdog
            # was already on screen before a mode reset (resume anchor below).
            age_anchor_ms = int(message.received_wall_ms or message.entrance_wall_ms)
        watchdog_row: tuple[int, int] | None = None
        watchdog_observed = 0
        if self._is_auto_generic(message):
            watchdog_row = self._watchdog_row(message)
            watchdog_observed = self._watchdog_occurrence_ms(message)
            # entrance_wall_ms on a watchdog message doubles as the accepted
            # refresh time. Store the occurrence's actual age anchor here so
            # hydrating/resuming an old occurrence cannot replay its entrance
            # animation merely because another heartbeat was recently seen.
            message = replace(message, entrance_wall_ms=int(age_anchor_ms))
        entry = _Entry(message=message, entered_ms=int(now), age_anchor_ms=int(age_anchor_ms))
        self.entries.append(entry)
        self._remember_watchdog(entry)
        if watchdog_row is not None:
            self._set_watchdog_seen(watchdog_row, max(watchdog_observed, int(age_anchor_ms)))
            # A newer accepted occurrence is now active; any older retirement
            # watermark for this (or another) row was superseded.
            self._watchdog_retired = None
        self.total_arrivals += 1
        if self._mode == "concise":
            # Concise's short retention is a burst window, not Agent's 12 s
            # queue TTL: each new arrival renews it for all older cards in
            # this up-to-three-card cluster. The newest card stays afterwards.
            self._concise_keep_until = float(now) + self.concise_retention_ms
        self._refresh_ttl(now)

    def _advance(self, now: float) -> None:
        for entry in list(self.entries):
            if entry.phase == "holding" and entry.ttl_deadline_ms is not None and now >= entry.ttl_deadline_ms:
                # A delayed game frame may already be past the entire fade.
                start = entry.ttl_deadline_ms if self._mode == "game" else now
                self._begin_exit(entry, "ttl_fading", start, self.slow_ms)
        kept: list[_Entry] = []
        for entry in self.entries:
            if entry.phase == "holding" or (now - entry.exit_start_ms) < max(1.0, entry.exit_duration_ms):
                kept.append(entry)
            else:
                self._forget_watchdog(entry)
        self.entries = kept
        self._refresh_ttl(now)

    def _reconcile_display_metadata(self, view: PanelView) -> None:
        """Refresh names/parents on resident entries without touching their timing."""
        candidates = list(view.messages)
        if view.watchdog is not None:
            candidates.append(view.watchdog)
        by_key: dict[str, tuple[str, str | None]] = {}
        by_agent: dict[str, tuple[str, str | None]] = {}
        for message in candidates:
            if message.agent_id == LEGACY_AGENT_ID:
                continue
            by_key[message.key] = (message.agent_name, message.parent_agent_id)
            by_agent[message.agent_id] = (message.agent_name, message.parent_agent_id)
        directory: dict[str, tuple[str, str | None]] = {}
        for channel in view.agent_channels:
            if channel.agent_id != LEGACY_AGENT_ID:
                directory[channel.agent_id] = (channel.name, channel.parent_agent_id)
        if not by_key and not by_agent and not directory:
            return
        for entry in self.entries:
            message = entry.message
            if message.agent_id == LEGACY_AGENT_ID:
                continue
            replacement = (by_key.get(message.key)
                           or directory.get(message.agent_id)
                           or by_agent.get(message.agent_id))
            if replacement is None:
                continue
            name, parent = replacement
            if message.agent_name != name or message.parent_agent_id != parent:
                entry.message = replace(message, agent_name=name, parent_agent_id=parent)

    def _watchdog_refresh(self, message: PanelMessage, now: float) -> None:
        if message.key == self._last_watchdog_key:
            return
        if self._is_watchdog_retired(message):
            # A mode rebuild/crash restored an old snapshot row whose visible
            # occurrence was already retired. Only a strictly newer accepted
            # last_seen can be admitted.
            self._last_watchdog_key = message.key
            return
        existing = next((entry for entry in self.entries
                         if self._is_auto_generic(entry.message) and entry.phase != "pushed"
                         and self._same_watchdog_occurrence(entry.message, message)), None)
        if existing is not None:
            # Keep the queued occurrence/key/anchor, refreshing only display
            # metadata and (when still holding) liveness. A fading watchdog is
            # already past its original deadline and must not be revived.
            existing.message = replace(existing.message,
                                       agent_name=message.agent_name,
                                       parent_agent_id=message.parent_agent_id)
            row = self._watchdog_row(existing.message)
            self._set_watchdog_seen(row, self._watchdog_occurrence_ms(message))
            if existing.phase != "holding":
                # Remember the accepted refresh we just observed without
                # reviving the fading card. It is folded into the retirement
                # watermark so the same snapshot row cannot roll back in after
                # the fade finishes, a mode rebuild, or a renderer restart.
                self._mark_watchdog_retired(row, int(self._watchdog_seen[1]))
                self._last_watchdog_key = message.key
                return
            self._refresh_ttl(now)
            self._last_watchdog_key = message.key
            return
        # A different owner or durable row is a new occurrence. Retire any old
        # generic card (even one still fading) so it cannot occupy a slot next
        # to the replacement; its resume cursor is forgotten with that exit.
        for old in list(self.entries):
            if self._is_auto_generic(old.message) and old.phase in ("holding", "ttl_fading"):
                self._begin_exit(old, "pushed", now, self.fast_ms)
        # Anchor the new occurrence to the accepted refresh's server time
        # (last_seen), not the old row receipt and not a later renderer poll.
        self._arrive(message, now, age_anchor_ms=self._watchdog_occurrence_ms(message))
        self._last_watchdog_key = message.key

    def update(self, view: PanelView, now_wall_ms: int) -> PanelView:
        now = max(float(now_wall_ms), float(self.last_now_ms))
        self.last_now_ms = int(now)
        if view.mode == "debug":
            if self._initialized or self.entries:
                self.reset()
            return replace(view, animation_ms=0, motion_cards=())
        if not self._initialized or self._mode != view.mode:
            self.reset()
            self._mode = view.mode
            candidates = list(view.messages)
            watchdog = view.watchdog
            if watchdog is not None and is_watchdog_key(watchdog.key) and watchdog not in candidates:
                candidates.append(watchdog)
            hydrated: list[tuple[PanelMessage, int]] = []
            for candidate in candidates:
                if self._is_watchdog_retired(candidate):
                    self._last_watchdog_key = candidate.key
                    continue
                hydrated.append((candidate, self._hydration_anchor(candidate)))
            # Rebuild the queue in effective-age order, oldest first. A
            # hydrated watchdog's raw entrance/last_seen is recent while its
            # actual visible occurrence anchor can be much older; sorting by
            # the raw entrance would put it last internally but first on
            # screen, making new reports push the wrong card.
            hydrated.sort(key=lambda item: (item[1], item[0].seq))
            for message, anchor in hydrated:
                self._seen_real.add(message.key)
                if self._is_auto_generic(message):
                    self._last_watchdog_key = message.key
                self._arrive(message, now, animate=False, age_anchor_ms=anchor)
            self._initialized = True
            self._advance(now)
        else:
            self._advance(now)
            self._reconcile_display_metadata(view)
            for message in view.messages:
                if self._is_auto_generic(message):
                    # In Agent mode the no-real-report fallback arrives via
                    # .watchdog and only _watchdog_refresh admits it. Concise
                    # carries its fallback in .messages, so route it through
                    # the same occurrence-aware refresh path here.
                    if self._mode == "concise":
                        self._watchdog_refresh(message, now)
                    continue
                if message.key not in self._seen_real:
                    self._seen_real.add(message.key)
                    self._arrive(message, now)
            if view.watchdog is not None and is_watchdog_key(view.watchdog.key):
                self._watchdog_refresh(view.watchdog, now)
            self._advance(now)
            # Bound bookkeeping; active/ghost entries keep their keys separately.
            if len(self._seen_real) > 256:
                # Never drop a key that is still represented by a live/ghost
                # entry. Set iteration order is arbitrary; trimming naively
                # could re-admit an active message on the next poll.
                active_keys = {entry.message.key for entry in self.entries}
                inactive = list(self._seen_real - active_keys)
                self._seen_real = active_keys | set(inactive[-128:])
        return self._frame(view, now)

    def frame(self, view: PanelView, now_wall_ms: int) -> PanelView:
        """Advance TTL/exit tweens only; called at render cadence between polls."""
        if view.mode == "debug" or not self._initialized:
            return replace(view, animation_ms=0, motion_cards=())
        now = max(float(now_wall_ms), float(self.last_now_ms))
        self.last_now_ms = int(now)
        self._advance(now)
        return self._frame(view, now)

    def _frame(self, view: PanelView, now: float) -> PanelView:
        cards: list[MotionCard] = []
        active: list[tuple[int, PanelMessage]] = []
        animating = False
        for entry in self.entries:
            # Age starts at this card's explicit anchor, never at queue
            # admission. Ordinary messages use durable original receipt;
            # freshly re-admitted watchdog pulses use their refresh time;
            # resuming a visible watchdog across a mode reset keeps its anchor.
            # Quantize to full seconds: labels tick live once per second
            # without repainting every millisecond while idle.
            # Concise neither displays an age row nor fades by age. Keeping
            # its messages byte-stable between real changes lets the layered
            # overlay skip all idle repaints/bitmap conversion during the
            # three-card retention hold. Agent/Reasoning/Game still tick at 1Hz.
            age_ms = (0 if self._mode == "concise"
                      else max(0, (int(now) - int(entry.age_anchor_ms)) // 1000) * 1000)
            # Avoid rebuilding a frozen PanelMessage every frame when its
            # display age did not change (120 Hz x every resident card).
            if entry.message.age_ms != age_ms:
                entry.message = replace(entry.message, age_ms=age_ms)
            message = entry.message
            opacity = self._opacity(entry, now)
            if entry.phase == "holding":
                origin = _animation_origin(message)
                elapsed = now - origin
                if 0 <= elapsed < message_animation_ms(message):
                    # Concise fades the whole card through the same alpha LUT.
                    # Once that LUT becomes the identity (opacity snapped to
                    # 1.0 above), remaining wall-clock time cannot change a
                    # pixel, so stop the per-frame clock early.
                    if self._mode != "concise" or opacity < 1.0:
                        animating = True
                cards.append(MotionCard(message=message, opacity=opacity, collapse=1.0, phase="holding"))
            else:
                animating = True
                p = _clamp01((now - entry.exit_start_ms) / max(1.0, entry.exit_duration_ms))
                if entry.phase == "ttl_fading":
                    # Keep the card intact while its ink slowly fades; only
                    # fold the remaining space away near the translucent end
                    # so following cards glide up without visibly clipped text.
                    collapse = 1.0 - _smooth(_clamp01((p - 0.68) / 0.32))
                else:
                    collapse = 1.0 - _clamp01(p)
                cards.append(MotionCard(message=message, opacity=opacity, collapse=max(0.0, collapse),
                                        phase=entry.phase, progress=p))
            if entry.phase != "pushed":
                active.append((entry.age_anchor_ms, message))
        # Display chronological order follows each card's effective age anchor
        # exactly as the internal queue and TTL/eviction order do.
        active.sort(key=lambda item: (item[0], item[1].seq))
        return replace(view, messages=tuple(message for _, message in active), watchdog=None,
                       motion_cards=tuple(cards) if animating else (),
                       animation_ms=int(now) if animating else 0)

    def snapshot_diagnostics(self, now_wall_ms: int) -> dict:
        """Structured TTL/phase info for renderer telemetry and acceptance."""
        rows = []
        for entry in self.entries:
            remaining = None
            if entry.phase == "holding" and entry.ttl_deadline_ms is not None:
                remaining = max(0.0, entry.ttl_deadline_ms - float(now_wall_ms))
            rows.append({"key": entry.message.key, "seq": entry.message.seq,
                         "phase": entry.phase,
                         "queued_at_ms": entry.entered_ms,
                         "age_anchor_ms": entry.age_anchor_ms,
                         "age_ms": max(0, (int(now_wall_ms) - entry.age_anchor_ms) // 1000) * 1000,
                         "received_wall_ms": entry.message.received_wall_ms,
                         "ttl_remaining_ms": None if remaining is None else round(remaining, 1),
                         "opacity": round(self._opacity(entry, float(now_wall_ms)), 3)})
        return {"capacity": self.capacity,
                "ttl_ms": self.ttl_ms, "slow_exit_ms": self.slow_ms,
                "fast_exit_ms": self.fast_ms,
                "concise_retention_ms": self.concise_retention_ms if self._mode == "concise" else None,
                "entries": rows}


def _valid_resume_channel(channel_id: Any) -> bool:
    return isinstance(channel_id, str) and (
        channel_id == ALL_AGENTS or channel_id == LEGACY_AGENT_ID or valid_agent_id(channel_id))


class ChannelMotion:
    """Resident per-channel presentation timelines over independent FeedMotion lanes.

    `*` is its own complete overview lane.  Every Agent channel owns its own
    three-slot queue, TTL, ghosts and watchdog resume cursor; hidden channels
    keep advancing with real time and switching only selects which already
    running lane the UI displays.  Mode changes retain the legacy reset/hydrate
    semantics while preserving each lane's watchdog resume cursor.
    """

    PERSIST_VERSION = 2

    def __init__(self) -> None:
        self._lanes: dict[str, FeedMotion] = {ALL_AGENTS: FeedMotion()}
        self._overview = self._lanes[ALL_AGENTS]
        self._wire_view: PanelView | None = None
        self._wire_views: dict[str, PanelView] | None = None
        self._raw: dict[str, PanelView] = {}
        self._mode: str | None = None

    # ------------------------------------------------------- legacy FeedMotion API
    @property
    def entries(self):
        return self._overview.entries

    def lane(self, channel_id: str) -> FeedMotion:
        if channel_id not in self._lanes:
            self._lanes[channel_id] = FeedMotion()
        return self._lanes[channel_id]

    @property
    def lanes(self) -> dict[str, FeedMotion]:
        return self._lanes

    def reset(self) -> None:
        for lane in self._lanes.values():
            lane.reset()
        self._mode = None
        self._raw.clear()
        self._wire_views = None
        self._wire_view = None

    def watchdog_resume_state(self) -> dict[str, int] | None:
        """Legacy single-overview cursor (the `*` lane)."""
        return self._overview.watchdog_resume_state()

    def restore_watchdog_resume(self, state: object) -> None:
        self._overview.restore_watchdog_resume(state)

    def watchdog_resume_states(self) -> dict[str, dict[str, int]]:
        states: dict[str, dict[str, int]] = {}
        for channel_id, lane in self._lanes.items():
            state = lane.watchdog_resume_state()
            if state is not None and _valid_resume_channel(channel_id):
                states[channel_id] = state
        return states

    def restore_watchdog_resume_states(self, states: object) -> None:
        """Isolate corrupt entries: each channel cursor is validated on its own."""
        if not isinstance(states, Mapping):
            return
        for channel_id, state in states.items():
            if not _valid_resume_channel(channel_id):
                continue
            if isinstance(state, Mapping) and "watchdog_resume" in state:
                state = state.get("watchdog_resume")
            self.lane(channel_id).restore_watchdog_resume(state)

    def watchdog_retired_states(self) -> dict[str, dict[str, int]]:
        states: dict[str, dict[str, int]] = {}
        for channel_id, lane in self._lanes.items():
            state = lane.watchdog_retired_state()
            if state is not None and _valid_resume_channel(channel_id):
                states[channel_id] = state
        return states

    def restore_watchdog_retired_states(self, states: object) -> None:
        if not isinstance(states, Mapping):
            return
        for channel_id, state in states.items():
            if _valid_resume_channel(channel_id):
                self.lane(channel_id).restore_watchdog_retired(state)

    def restore_persisted(self, saved: object) -> None:
        """Load v2 multi-channel cursors or migrate the old v1 single cursor."""
        if not isinstance(saved, Mapping):
            return
        channels = saved.get("channels")
        if isinstance(channels, Mapping):
            self.restore_watchdog_resume_states(channels)
            if ALL_AGENTS not in channels and "watchdog_resume" in saved:
                self._overview.restore_watchdog_resume(saved.get("watchdog_resume"))
            if "watchdog_retired" in saved:
                self.restore_watchdog_retired_states(saved.get("watchdog_retired"))
            return
        legacy_state = saved.get("watchdog_resume")
        # v1 had one stateless cursor for the overview.  Old data was all
        # legacy Agents, so seed both the overview and @legacy channel with it;
        # a mismatching row is ignored naturally by FeedMotion.
        self._overview.restore_watchdog_resume(legacy_state)
        self.lane(LEGACY_AGENT_ID).restore_watchdog_resume(legacy_state)

    def persisted_payload(self) -> dict[str, Any]:
        states = self.watchdog_resume_states()
        return {
            "version": self.PERSIST_VERSION,
            # Kept at top level so an older single-channel reader can still
            # resume the overview; `channels` is the authoritative v2 map.
            "watchdog_resume": states.get(ALL_AGENTS),
            "channels": {channel_id: state for channel_id, state in states.items()},
            # Retired occurrences survive reset/restart so stale still-active
            # store rows cannot be re-hydrated as fresh watchdog cards.
            "watchdog_retired": self.watchdog_retired_states(),
        }

    def snapshot_diagnostics(self, now_wall_ms: int) -> dict:
        return self._overview.snapshot_diagnostics(now_wall_ms)

    def snapshot_diagnostics_all(self, now_wall_ms: int) -> dict[str, dict]:
        return {channel_id: lane.snapshot_diagnostics(now_wall_ms)
                for channel_id, lane in self._lanes.items()}

    # --------------------------------------------------------------- updates
    def _reset_other_lanes(self) -> None:
        for channel_id, lane in self._lanes.items():
            if channel_id != ALL_AGENTS:
                lane.reset()

    def update(self, view: PanelView, now_wall_ms: int) -> PanelView:
        """Legacy single-view entrypoint: update the `*` overview lane only."""
        if self._mode is not None and self._mode != view.mode:
            self._reset_other_lanes()
        self._mode = view.mode
        self._wire_view = view
        self._wire_views = {ALL_AGENTS: view}
        self._raw = {ALL_AGENTS: view}
        return self._overview.update(view, now_wall_ms)

    def update_views(self, views: Mapping[str, PanelView], now_wall_ms: int) -> dict[str, PanelView]:
        """Advance every channel lane; return framed views keyed by channel id."""
        overview = views.get(ALL_AGENTS)
        if overview is None:
            return {}
        mode = overview.mode
        if self._mode is not None and self._mode != mode:
            # Existing mode switch semantics: presentation queues reset and
            # hydrate from the live snapshot, while watchdog resume cursors
            # survive inside each lane.
            for lane in self._lanes.values():
                lane.reset()
        self._mode = mode
        self._wire_view = overview
        self._wire_views = dict(views)
        raw: dict[str, PanelView] = {ALL_AGENTS: overview}
        frames: dict[str, PanelView] = {ALL_AGENTS: self._overview.update(overview, now_wall_ms)}
        if mode == "agent":
            ids = [channel.agent_id for channel in overview.agent_channels]
            for existing in list(self._lanes):
                if existing != ALL_AGENTS and existing not in ids:
                    ids.append(existing)
            for channel_id in ids:
                if channel_id == ALL_AGENTS:
                    continue
                candidate = views.get(channel_id)
                if candidate is None:
                    candidate = replace(overview, messages=(), watchdog=None, motion_cards=(),
                                        animation_ms=0, selected_agent_id=channel_id)
                raw[channel_id] = candidate
                frames[channel_id] = self.lane(channel_id).update(candidate, now_wall_ms)
        self._raw = raw
        return frames

    def frame_views(self, now_wall_ms: int) -> dict[str, PanelView]:
        """Advance all resident lanes at render cadence; no channel is rebuilt."""
        overview = self._raw.get(ALL_AGENTS)
        if overview is None:
            return {}
        frames: dict[str, PanelView] = {ALL_AGENTS: self._overview.frame(overview, now_wall_ms)}
        if self._mode == "agent":
            for channel_id in list(self._raw):
                if channel_id == ALL_AGENTS:
                    continue
                lane = self._lanes.get(channel_id)
                if lane is None:
                    continue
                frames[channel_id] = lane.frame(self._raw[channel_id], now_wall_ms)
        return frames

    def frame(self, view: PanelView, now_wall_ms: int) -> PanelView:
        """Legacy single-lane frame entrypoint."""
        if self._wire_view is None:
            self._wire_view = view
            self._wire_views = {ALL_AGENTS: view}
            self._raw = {ALL_AGENTS: view}
            self._mode = view.mode
        overview = self._raw.get(ALL_AGENTS) or self._wire_view
        out = self._overview.frame(overview, now_wall_ms)
        frames = {ALL_AGENTS: out}
        if self._mode == "agent":
            for channel_id in list(self._raw):
                if channel_id == ALL_AGENTS:
                    continue
                lane = self._lanes.get(channel_id)
                if lane is not None:
                    frames[channel_id] = lane.frame(self._raw[channel_id], now_wall_ms)
        self._frames = frames
        return out


__all__ = ["FeedMotion", "ChannelMotion", "CAPACITY", "QUEUE_TTL_MS", "SLOW_EXIT_MS", "FAST_EXIT_MS"]
