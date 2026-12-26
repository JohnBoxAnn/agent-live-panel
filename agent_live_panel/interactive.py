"""Pure state machine for the detached vertical control strip + following feed body."""
from __future__ import annotations

import time
from dataclasses import replace
from typing import Any

from .render import (
    ALL_AGENTS, CHANNEL_MENU_PAGE_SIZE, CONTROL_BUTTON_GAP, CONTROL_BUTTON_HEIGHT, CONTROL_BUTTON_LEFT,
    CONTROL_COLUMN_BOTTOM, CONTROL_COLUMN_BOTTOM_TOP, CONTROL_COLUMN_HEIGHT, CONTROL_COLUMN_RIGHT,
    CONTROL_COLUMN_TOP, CONTROL_COLUMN_X, CONTROL_WINDOW_HEIGHT, CONTROL_WINDOW_WIDTH,
    FEED_CARD_SIDE_INSET, LEGACY_AGENT_ID, PanelView, channel_button_visible,
    channel_menu_items, channel_menu_page_count, hit_action, valid_agent_id,
)
from .modes import available_modes

# Geometry: transparent control canvas; only two small glass buttons are
# visible. Attachment distances are measured actual button -> visible card.
CONTROL_GAP = 10
CONTROL_OFFSET_X = CONTROL_WINDOW_WIDTH + CONTROL_GAP       # body_x - control_x = 170
CONTROL_OFFSET_Y = 21                                      # align capsule top with compact 22px feed padding
RIGHT_ATTACH_GAP = 14                                      # actual button left -> visible CARD right
RIGHT_ATTACH_GUTTER = (CONTROL_WINDOW_WIDTH - FEED_CARD_SIDE_INSET
                       + RIGHT_ATTACH_GAP - CONTROL_BUTTON_LEFT)
DOCK_TRIGGER_PX = 26
DOCK_PEEK_PX = 8
DOCK_MARGIN_PX = 4
DOCK_HIDE_MS = 140.0
DOCK_REVEAL_MS = 180.0
SHELL_COLLAPSE_MS = 140.0
SHELL_EXPAND_MS = 170.0
LEGACY_DEFAULT_WIDTH = 1320  # shipped default before v1.10 width reduction


class PanelUiModel:
    def __init__(self, *, width: int = 1320, height: int = 610, screen_w: int = 2560, screen_h: int = 1440,
                 margin: int = 24, persisted: dict[str, Any] | None = None):
        self.width, self.height = int(width), int(height)
        self.screen_w, self.screen_h, self.margin = int(screen_w), int(screen_h), int(margin)
        self.min_body_x = 0
        # Measure ACTUAL button to visible CARD; ignore the transparent plate.
        # Control origin stays screen_w−160=2400; right window gutter=160−32+14−117=25.
        gutter = RIGHT_ATTACH_GUTTER
        self.default_xy = (max(self.min_body_x, self.screen_w - self.width - gutter), self.margin)
        saved = dict(persisted or {})
        edge = saved.get("docked_edge")
        # v1.8 migration: old shipped default anchors are not user-chosen
        # positions. Move only those exact anchors to the snug new default;
        # preserve every custom coordinate.
        legacy_w = LEGACY_DEFAULT_WIDTH
        old_defaults = {
            self.screen_w - legacy_w - (CONTROL_WINDOW_WIDTH + CONTROL_GAP),              # v1.7 old-left window reserve
            self.screen_w - legacy_w - self.margin,                                       # even older default
            self.screen_w - legacy_w - (DOCK_MARGIN_PX + RIGHT_ATTACH_GAP + (CONTROL_COLUMN_RIGHT - CONTROL_COLUMN_X)),
            self.screen_w - legacy_w - (DOCK_MARGIN_PX + RIGHT_ATTACH_GAP + (CONTROL_COLUMN_RIGHT - CONTROL_COLUMN_X) - FEED_CARD_SIDE_INSET),
            self.screen_w - 1155 - (DOCK_MARGIN_PX + RIGHT_ATTACH_GAP + (CONTROL_COLUMN_RIGHT - CONTROL_COLUMN_X) - FEED_CARD_SIDE_INSET),
            self.screen_w - 1080 - (DOCK_MARGIN_PX + RIGHT_ATTACH_GAP + (CONTROL_COLUMN_RIGHT - CONTROL_COLUMN_X) - FEED_CARD_SIDE_INSET),
        }
        if edge not in ("left", "right", "top", "bottom") and saved.get("x") in old_defaults and saved.get("y") == self.margin:
            saved["x"], saved["y"] = self.default_xy
        if saved.get("restore_x") in old_defaults and saved.get("restore_y") == self.margin:
            saved["restore_x"], saved["restore_y"] = self.default_xy
        self.x, self.y = self._valid_pos(saved.get("x"), saved.get("y"), self.default_xy)
        self.restore_xy = self._valid_pos(saved.get("restore_x"), saved.get("restore_y"), self.default_xy)
        self.collapsed = bool(saved.get("collapsed", False))
        # Legacy docked state resumes at the hidden peek pose.
        self.docked_edge = edge if edge in ("left", "right", "top", "bottom") else None
        saved_side = saved.get("control_side")
        self.control_side = (saved_side if saved_side in ("left", "right") and self.docked_edge
                             else self._preferred_side(self.x))
        self.revision = int(saved.get("ui_revision", 0))
        self.base_view: PanelView | None = None
        self.mode_override: str | None = None
        self.menu_open = False
        saved_channel = saved.get("agent_channel")
        valid_saved_channel = isinstance(saved_channel, str) and (
                saved_channel == ALL_AGENTS or saved_channel == LEGACY_AGENT_ID
                or valid_agent_id(saved_channel))
        if valid_saved_channel:
            self.selected_agent_id = saved_channel
        else:
            self.selected_agent_id = ALL_AGENTS
        saved_explicit = saved.get("agent_channel_explicit")
        if valid_saved_channel and isinstance(saved_explicit, bool):
            self.channel_selection_explicit = saved_explicit
        else:
            # Legacy files: a concrete saved id was a deliberate choice, while
            # the old default "*" was not. Without an explicit choice, follow
            # the active root Agent instead of showing everyone's messages in
            # the aggregate by default.
            self.channel_selection_explicit = bool(
                valid_saved_channel and saved_channel != ALL_AGENTS)
        self.channel_menu_open = False
        self.channel_page = 0
        raw_expanded = saved.get("agent_tree_expanded")
        self.expanded_agent_ids: set[str] = {
            item for item in raw_expanded
            if isinstance(item, str) and valid_agent_id(item)
        } if isinstance(raw_expanded, list) else set()
        # DSH's current main-view Session is an external, authoritative
        # selector. The seen marker is persisted so a locally pinned channel
        # survives renderer restarts while the DSH Session is unchanged; a new
        # DSH switch advances the server revision and takes the panel along.
        saved_follow_revision = saved.get("dsh_current_revision")
        self.dsh_seen_revision: int = (
            saved_follow_revision
            if isinstance(saved_follow_revision, int) and not isinstance(saved_follow_revision, bool)
            and saved_follow_revision >= 0 else -1
        )
        saved_follow_id = saved.get("dsh_current_agent_id")
        self.dsh_seen_current_id: str | None = (
            saved_follow_id if isinstance(saved_follow_id, str) and valid_agent_id(saved_follow_id)
            and saved_follow_id != ALL_AGENTS else None
        )
        self.dsh_live_current_id: str | None = None
        self.dsh_live_revision: int = 0
        self.base_views: dict[str, PanelView] = {}
        self._selection_dirty = False
        self.hover_action: str | None = None
        self.pressed_action: str | None = None
        self.dragging_controls = False
        self.dock_pointer_inside = False
        self._dock_hover_suppressed = False
        self.body_opacity = 0.0 if self.collapsed else 1.0
        self._shell_anim_active = False
        self._shell_anim_start = 0.0
        self._shell_anim_duration = SHELL_EXPAND_MS
        self._shell_from = self.body_opacity
        self._shell_to = self.body_opacity
        # Dock animation state (window positions are floats for smooth tweens).
        self._dock_from = (0.0, 0.0, 0.0, 0.0)
        self._dock_to = (0.0, 0.0, 0.0, 0.0)
        self.dock_cx, self.dock_cy = map(float, self._normal_control_position())
        self.dock_bx, self.dock_by = float(self.x), float(self.y)
        self._dock_shown_control = (int(self.dock_cx), int(self.dock_cy))
        self._dock_hidden_control = (int(self.dock_cx), int(self.dock_cy))
        self._dock_hidden_body = (int(self.dock_bx), int(self.dock_by))
        self._dock_progress = 1.0
        self._dock_duration_ms = DOCK_REVEAL_MS
        self._dock_desired_shown = False
        self._dock_anchor: int | None = None
        self._dock_body_anchor = (self.x, self.y)
        self._dock_button_available = False
        if self.docked_edge:
            cx, cy = self.control_position()
            if self.docked_edge in ("left", "right"):
                anchor = cy
            else:
                anchor = cx
            self._dock_anchor = int(anchor)
            self._dock_body_anchor = (self.x, self.y)
            self._set_dock_geometry(self.docked_edge, anchor)
            self._dock_button_available = bool(self._channel_button_available())
            self.dock_cx, self.dock_cy = map(float, self._dock_hidden_control)
            self.dock_bx, self.dock_by = map(float, self._dock_hidden_body)
            self._dock_from = self._dock_to = (float(self.dock_cx), float(self.dock_cy), float(self.dock_bx), float(self.dock_by))

    def _valid_pos(self, x: Any, y: Any, fallback: tuple[int, int]) -> tuple[int, int]:
        if isinstance(x, int) and not isinstance(x, bool) and isinstance(y, int) and not isinstance(y, bool):
            return self._clamp((x, y))
        return fallback

    def persist(self) -> dict[str, Any]:
        return {"x": self.x, "y": self.y, "restore_x": self.restore_xy[0], "restore_y": self.restore_xy[1],
                "collapsed": self.collapsed, "docked_edge": self.docked_edge, "control_side": self.control_side,
                "ui_revision": self.revision, "agent_channel": self.selected_agent_id,
                "agent_channel_explicit": self.channel_selection_explicit,
                "agent_tree_expanded": sorted(self.expanded_agent_ids),
                "dsh_current_agent_id": self.dsh_seen_current_id,
                "dsh_current_revision": self.dsh_seen_revision}

    def _overview_base(self) -> PanelView | None:
        return self.base_views.get(ALL_AGENTS) or self.base_view

    def _catalog_channels(self):
        base = self._overview_base()
        return base.agent_channels if base is not None else ()

    def _effective_channel(self, channels=None) -> str:
        if self.selected_agent_id == ALL_AGENTS:
            return ALL_AGENTS
        channels = self._catalog_channels() if channels is None else channels
        if len(channels) > 1 and any(channel.agent_id == self.selected_agent_id for channel in channels):
            return self.selected_agent_id
        return ALL_AGENTS

    def _channel_button_available(self) -> bool:
        base = self._overview_base()
        if base is None:
            return False
        mode = self.mode_override or base.mode
        return mode == "agent" and len(base.agent_channels) > 1

    def _preferred_channel(self, channels=None) -> str:
        """Default local slice: the active/recent root Agent, never a subagent.

        `*` remains the aggregate when there is only one actual channel (the
        old single-channel UI needs no selector) or when no real Agent exists.
        """
        channels = self._catalog_channels() if channels is None else channels
        if len(channels) <= 1:
            return ALL_AGENTS
        if (self.dsh_live_current_id is not None
                and any(channel.agent_id == self.dsh_live_current_id for channel in channels)):
            # DSH main-view selection outranks online/recent ordering while
            # the user has not explicitly pinned another panel channel.
            return self.dsh_live_current_id
        real = [channel for channel in channels if channel.agent_id != LEGACY_AGENT_ID]
        roots = [channel for channel in real if channel.parent_agent_id is None]
        candidates = roots or real
        if not candidates:
            return ALL_AGENTS
        preferred = max(candidates, key=lambda channel: (
            1 if channel.online else 0, int(channel.last_wall_ms or 0)))
        return preferred.agent_id

    def _reconcile_channel_selection(self) -> None:
        channels = self._catalog_channels()
        if not self.channel_selection_explicit:
            preferred = self._preferred_channel(channels)
            if self.selected_agent_id != preferred:
                self.selected_agent_id = preferred
                self._selection_dirty = True
                self._bump()
        elif self.selected_agent_id != ALL_AGENTS:
            if len(channels) <= 1 or not any(channel.agent_id == self.selected_agent_id for channel in channels):
                self.selected_agent_id = ALL_AGENTS
                # A vanished pinned channel returns to automatic following.
                self.channel_selection_explicit = False
                self._selection_dirty = True
                self._bump()
        if not self._channel_button_available() and self.channel_menu_open:
            self.channel_menu_open = False
            self._bump()

    def _observe_dsh_current(self, current_id: str | None, revision: int) -> None:
        """Follow a new DSH main-view Session, retiring any older local pin.

        A manual panel-channel choice remains authoritative while DSH reports
        the same selection revision. Only an actual DSH switch (the service
        advances revision only when the selected Agent.id changes) returns the
        panel to automatic following. Title-only updates never steal focus.
        """
        if not isinstance(current_id, str) or not valid_agent_id(current_id) or revision <= 0:
            self.dsh_live_current_id = None
            self.dsh_live_revision = 0
            return
        self.dsh_live_current_id = current_id
        self.dsh_live_revision = int(revision)
        channels = self._catalog_channels()
        if not any(channel.agent_id == current_id for channel in channels):
            # Let the marker remain pending until the current Session appears
            # in the channel catalogue (the service normally registers it in
            # the same snapshot).
            return
        if revision == self.dsh_seen_revision and current_id == self.dsh_seen_current_id:
            return
        self.dsh_seen_revision = int(revision)
        self.dsh_seen_current_id = current_id
        self._selection_dirty = True
        if self.selected_agent_id != current_id or self.channel_selection_explicit:
            self.selected_agent_id = current_id
            self.channel_selection_explicit = False
            self._bump()

    def _expand_ancestors_of_selected(self) -> bool:
        """When opening the menu, reveal an already selected subagent path."""
        channels = self._catalog_channels()
        if len(channels) <= 1 or self.selected_agent_id in (ALL_AGENTS, LEGACY_AGENT_ID):
            return False
        by_id = {channel.agent_id: channel for channel in channels}
        if self.selected_agent_id not in by_id:
            return False
        parents = {channel.parent_agent_id for channel in channels if channel.parent_agent_id}
        changed = False
        current = by_id[self.selected_agent_id].parent_agent_id
        seen: set[str] = set()
        while current and current not in seen and current in by_id:
            seen.add(current)
            if current in parents and current not in self.expanded_agent_ids:
                self.expanded_agent_ids.add(current)
                changed = True
            current = by_id[current].parent_agent_id
        return changed

    def view(self) -> PanelView:
        self._sync_dock_geometry()
        base = self.base_view
        if base is None:
            base = PanelView("○ 正在连接服务", 0, mode="agent", messages=())
        channels = (self._overview_base() or base).agent_channels
        mode = self.mode_override or base.mode
        effective = self._effective_channel(channels)
        frame = self.base_views.get(effective) if effective != ALL_AGENTS else None
        if frame is None or mode != "agent":
            frame = self.base_views.get(ALL_AGENTS) or base
        expanded_tuple = tuple(sorted(self.expanded_agent_ids))
        menu_view = replace(frame, agent_channels=channels, channel_menu_expanded=expanded_tuple)
        page_count = channel_menu_page_count(menu_view)
        page = max(0, min(page_count - 1, int(self.channel_page)))
        channel_menu_open = bool(self.channel_menu_open and mode == "agent" and len(channels) > 1)
        return replace(frame, mode=mode, selected_agent_id=effective,
                       channel_menu_open=channel_menu_open, channel_page=page,
                       channel_menu_expanded=expanded_tuple,
                       collapsed=self.collapsed,
                       docked_edge=self.docked_edge, control_side=self.control_side,
                       ui_revision=self.revision, menu_open=self.menu_open,
                       hover_action=self.hover_action, pressed_action=self.pressed_action,
                       body_opacity=self.body_opacity)

    def update_base(self, view: PanelView) -> PanelView:
        self.base_view = view
        self.base_views = {ALL_AGENTS: view}
        self._observe_dsh_current(view.dsh_current_agent_id, view.dsh_current_revision)
        self._reconcile_channel_selection()
        self._sync_dock_geometry()
        return self.view()

    def update_frames(self, frames: dict[str, PanelView]) -> PanelView:
        """Install already-framed per-channel views; selection stays local."""
        if frames:
            self.base_views = dict(frames)
            overview = frames.get(ALL_AGENTS)
            if overview is not None:
                self.base_view = overview
            elif self.base_view is None:
                self.base_view = next(iter(frames.values()))
            overview_now = frames.get(ALL_AGENTS) or self._overview_base()
            if overview_now is not None:
                self._observe_dsh_current(overview_now.dsh_current_agent_id,
                                          overview_now.dsh_current_revision)
            self._reconcile_channel_selection()
            self._sync_dock_geometry()
        return self.view()

    def consume_selection_dirty(self) -> bool:
        dirty = self._selection_dirty
        self._selection_dirty = False
        return dirty

    def mark_selection_dirty(self) -> None:
        self._selection_dirty = True

    # --------------------------------------------------- detached vertical control
    def _column_local_x(self) -> tuple[int, int]:
        """Opaque vertical capsule x-range; canonical on both sides (no mirror)."""
        return (CONTROL_COLUMN_X, CONTROL_COLUMN_RIGHT)

    def _preferred_side(self, body_x: int) -> str:
        """Default right with 14px actual-button-to-card gap; else fallback left."""
        space_right = max(0, self.screen_w - (int(body_x) + self.width))
        if space_right >= RIGHT_ATTACH_GUTTER:
            return "right"
        return "left"

    def _nearest_undocked_position(self) -> tuple[int, int]:
        """Map a docked pose to the closest fully-visible normal position.

        ``restore_xy`` belongs to manual collapse: it is the last normal
        position and may be far from the edge the user just dragged to. Edge
        restore instead hugs that same edge, keeps the vertical anchor for
        left/right docks, and keeps the horizontal body position for
        top/bottom docks (clamped to the legal screen range).
        """
        if not self.docked_edge:
            return self._clamp(self.restore_xy)
        edge = self.docked_edge
        _, shown_y = self._dock_shown_control
        if edge == "right":
            x = self.screen_w - self.width - RIGHT_ATTACH_GUTTER
            y = shown_y - CONTROL_OFFSET_Y
        elif edge == "left":
            x = self.min_body_x
            y = shown_y - CONTROL_OFFSET_Y
        elif edge == "top":
            x = self._dock_body_anchor[0]
            y = 0
        else:  # bottom
            x = self._dock_body_anchor[0]
            y = self.screen_h - self.height
        return self._clamp((x, y))

    def _right_attach_offset(self) -> int:
        """control_x = body_x + this offset for snug right attachment."""
        return self.width - FEED_CARD_SIDE_INSET + RIGHT_ATTACH_GAP - CONTROL_BUTTON_LEFT

    def _choose_side_for_position(self) -> bool:
        chosen = self._preferred_side(self.x)
        changed = chosen != self.control_side
        self.control_side = chosen
        return changed

    def _normal_control_position(self) -> tuple[int, int]:
        if self.control_side == "right":
            return (self.x + self._right_attach_offset(), self.y + CONTROL_OFFSET_Y)
        return (self.x - CONTROL_OFFSET_X, self.y + CONTROL_OFFSET_Y)

    def control_position(self) -> tuple[int, int]:
        if self.docked_edge:
            return int(round(self.dock_cx)), int(round(self.dock_cy))
        return self._normal_control_position()

    def window_positions(self) -> tuple[tuple[int, int], tuple[int, int]]:
        """Current control-window origin and body-window origin for the renderer."""
        if self.docked_edge:
            return (int(round(self.dock_cx)), int(round(self.dock_cy))), (int(round(self.dock_bx)), int(round(self.dock_by)))
        return self._normal_control_position(), (self.x, self.y)

    def _clamp(self, xy: tuple[int, int]) -> tuple[int, int]:
        x, y = xy
        return (max(self.min_body_x, min(self.screen_w - self.width, int(x))),
                max(0, min(self.screen_h - self.height, int(y))))

    def move_control_to(self, cx: int, cy: int) -> tuple[int, int]:
        """Normal free positioning: clamp onscreen, then choose the roomier side."""
        self.docked_edge = None
        self.dragging_controls = False
        if self.control_side == "right":
            body_x = int(cx) - self._right_attach_offset()
        else:
            body_x = int(cx) + CONTROL_OFFSET_X
        self.x, self.y = self._clamp((body_x, int(cy) - CONTROL_OFFSET_Y))
        self._choose_side_for_position()
        self.restore_xy = (self.x, self.y)
        return self.control_position()

    def drag_control_to(self, cx: int, cy: int) -> tuple[int, int]:
        """Transient drag range allows pushing the group against any screen edge."""
        self.docked_edge = None
        self.dragging_controls = True
        self.menu_open = False
        self.channel_menu_open = False
        self.dock_pointer_inside = False
        self._dock_hover_suppressed = False
        _, col_right = self._column_local_x()
        cx = max(-CONTROL_OFFSET_X, min(self.screen_w - col_right - DOCK_MARGIN_PX, int(cx)))
        cy = max(-70, min(self.screen_h - 44, int(cy)))
        if self.control_side == "right":
            self.x, self.y = cx - self._right_attach_offset(), cy - CONTROL_OFFSET_Y
        else:
            self.x, self.y = cx + CONTROL_OFFSET_X, cy - CONTROL_OFFSET_Y
        return self._normal_control_position()

    def hit(self, x: int, y: int) -> str | None:
        return hit_action(int(x), int(y), CONTROL_WINDOW_WIDTH, CONTROL_WINDOW_HEIGHT, self.view())

    def _column_screen_rect(self, cx: int, cy: int, view: PanelView | None = None) -> tuple[int, int, int, int]:
        v = view or self.view()
        extra = 30 if channel_button_visible(v) else 0
        col_top = (CONTROL_COLUMN_BOTTOM_TOP - (30 if extra else 0)) if v.docked_edge == "bottom" else CONTROL_COLUMN_TOP
        col_left, col_right = self._column_local_x()
        return (cx + col_left, cy + col_top, cx + col_right, cy + col_top + CONTROL_COLUMN_HEIGHT + extra)

    def control_region_hit(self, x: int, y: int) -> bool:
        if not (0 <= int(x) < CONTROL_WINDOW_WIDTH and 0 <= int(y) < CONTROL_WINDOW_HEIGHT):
            return False
        view = self.view()
        extra = 30 if channel_button_visible(view) else 0
        col_top = (CONTROL_COLUMN_BOTTOM_TOP - (30 if extra else 0)) if view.docked_edge == "bottom" else CONTROL_COLUMN_TOP
        col_left, col_right = self._column_local_x()
        if col_left <= x < col_right and col_top <= y < col_top + CONTROL_COLUMN_HEIGHT + extra:
            return True  # capsule/button background/gap is also the drag handle
        action = self.hit(x, y)
        return bool(action)

    def _bump(self) -> None:
        self.revision += 1

    def _start_shell_anim(self, target: float, now_ms: float, duration_ms: float) -> None:
        self._shell_from = float(self.body_opacity)
        self._shell_to = float(target)
        self._shell_anim_start = float(now_ms)
        self._shell_anim_duration = float(duration_ms)
        self._shell_anim_active = abs(self._shell_to - self._shell_from) > 0.0001
        if not self._shell_anim_active:
            self.body_opacity = float(target)

    def tick_shell(self, now_ms: float) -> float:
        """Advance manual collapse/expand body fade (independent of feed motion)."""
        if self._shell_anim_active:
            p = max(0.0, min(1.0, (float(now_ms) - self._shell_anim_start) / max(1.0, self._shell_anim_duration)))
            eased = p * p * (3.0 - 2.0 * p)
            self.body_opacity = self._shell_from + (self._shell_to - self._shell_from) * eased
            if p >= 1.0:
                self.body_opacity = self._shell_to
                self._shell_anim_active = False
        return self.body_opacity

    def pointer_down(self, x: int, y: int) -> str | None:
        action = self.hit(x, y)
        self.hover_action = action
        self.pressed_action = action
        self._bump()
        return action

    def pointer_hover(self, x: int, y: int) -> None:
        action = self.hit(x, y) if self.control_region_hit(x, y) else None
        if action != self.hover_action:
            self.hover_action = action
            self._bump()

    def pointer_up(self, x: int, y: int, *, allow_click: bool = True) -> dict[str, Any] | None:
        pressed = self.pressed_action
        target = self.hit(x, y) if self.control_region_hit(x, y) else None
        self.pressed_action = None
        self.hover_action = target
        self._bump()
        if allow_click and pressed is not None and target == pressed:
            return self.click(pressed)
        return None

    def pointer_cancel(self) -> None:
        if self.pressed_action is not None or self.hover_action is not None:
            self.pressed_action = None
            self.hover_action = None
            self._bump()

    def click(self, action: str | None, *, now_ms: float | None = None) -> dict[str, Any] | None:
        if action is None:
            return None
        if action == "mode_menu":
            self.menu_open = not self.menu_open
            if self.menu_open:
                self.channel_menu_open = False
            self._bump()
            return {"type": "menu", "open": self.menu_open}
        if action.startswith("mode:"):
            mode = action.split(":", 1)[1]
            if mode not in available_modes():
                self.pointer_cancel()
                return None
            self.mode_override = mode
            self.menu_open = False
            self.channel_menu_open = False
            self._sync_dock_geometry()
            self._bump()
            return {"type": "mode_change", "mode": self.mode_override}
        if action == "channel_menu":
            if not self._channel_button_available():
                return None
            self.channel_menu_open = not self.channel_menu_open
            if self.channel_menu_open:
                # Mode and channel choosers are mutually exclusive.
                self.menu_open = False
                if self._expand_ancestors_of_selected():
                    self._selection_dirty = True
                items = channel_menu_items(self.view())
                effective = self._effective_channel()
                index = next((i for i, item in enumerate(items) if item.key == effective), 0)
                self.channel_page = index // CHANNEL_MENU_PAGE_SIZE
            self._bump()
            return {"type": "channel_menu", "open": self.channel_menu_open}
        if action.startswith("channel_page:"):
            if not self.channel_menu_open:
                return None
            direction = action.split(":", 1)[1]
            if direction not in {"prev", "next"}:
                return None
            pages = channel_menu_page_count(self.view())
            delta = -1 if direction == "prev" else 1
            page = max(0, min(pages - 1, int(self.channel_page) + delta))
            self.channel_page = page
            self._bump()
            return {"type": "channel_page", "page": page}
        if action.startswith("tree_toggle:"):
            if not self.channel_menu_open:
                return None
            channel_id = action.split(":", 1)[1]
            channels = self._catalog_channels()
            has_children = any(channel.parent_agent_id == channel_id for channel in channels)
            if not has_children:
                return None
            if channel_id in self.expanded_agent_ids:
                self.expanded_agent_ids.discard(channel_id)
                expanded = False
            else:
                self.expanded_agent_ids.add(channel_id)
                expanded = True
            self._selection_dirty = True
            items = channel_menu_items(self.view())
            index = next((i for i, item in enumerate(items) if item.key == channel_id), 0)
            self.channel_page = index // CHANNEL_MENU_PAGE_SIZE
            self._bump()
            return {"type": "channel_tree_toggle", "channel": channel_id, "expanded": expanded}
        if action.startswith("channel:"):
            channel_id = action.split(":", 1)[1]
            base = self._overview_base() or self.view()
            available = {channel.agent_id for channel in base.agent_channels} if len(base.agent_channels) > 1 else set()
            if channel_id != ALL_AGENTS and channel_id not in available:
                return None
            self.selected_agent_id = channel_id
            self.channel_selection_explicit = True
            self.channel_menu_open = False
            self.menu_open = False
            self._selection_dirty = True
            self._bump()
            # Purely local display slice: never a mode lease/request.
            return {"type": "channel_change", "channel": channel_id}
        self.menu_open = False
        self.channel_menu_open = False
        if action == "collapse_toggle":
            now = time.monotonic() * 1000.0 if now_ms is None else float(now_ms)
            if self.collapsed or self.docked_edge:
                target = self._nearest_undocked_position()
                self.collapsed = False
                self.docked_edge = None
                self.dragging_controls = False
                self.x, self.y = target
                self._choose_side_for_position()
                self.restore_xy = (self.x, self.y)
                self.dock_cx, self.dock_cy = map(float, self._normal_control_position())
                self.dock_bx, self.dock_by = float(self.x), float(self.y)
                self._dock_progress = 1.0
                self._dock_hover_suppressed = False
                self._start_shell_anim(1.0, now, SHELL_EXPAND_MS)
            else:
                self.collapsed = True
                self.restore_xy = (self.x, self.y)
                self._start_shell_anim(0.0, now, SHELL_COLLAPSE_MS)
            self._bump()
            return {"type": "collapse" if self.collapsed else "expand", "collapsed": self.collapsed}
        if action == "restore":
            now = time.monotonic() * 1000.0 if now_ms is None else float(now_ms)
            target = self._nearest_undocked_position()
            self.collapsed = False
            self.docked_edge = None
            self.dragging_controls = False
            self.x, self.y = target
            self._choose_side_for_position()
            self.restore_xy = (self.x, self.y)
            self.dock_cx, self.dock_cy = map(float, self._normal_control_position())
            self.dock_bx, self.dock_by = float(self.x), float(self.y)
            self._dock_progress = 1.0
            self._dock_hover_suppressed = False
            self._start_shell_anim(1.0, now, SHELL_EXPAND_MS)
            self._bump()
            return {"type": "restore", "x": self.x, "y": self.y}
        return None

    # ----------------------------------------------------------- edge auto-hide
    def _sync_dock_geometry(self) -> None:
        """Keep docked control/body geometry aligned with the button count.

        Anchor and desired reveal state are independent of whether the third
        channel button currently exists. Retarget an in-flight tween from its
        current position for the remaining duration instead of snapping.
        """
        if not self.docked_edge:
            return
        available = bool(self._channel_button_available())
        if available == self._dock_button_available:
            return
        self._dock_button_available = available
        edge = self.docked_edge
        anchor = self._dock_anchor
        if anchor is None:
            anchor = int(self._dock_shown_control[1 if edge in ("left", "right") else 0])
            self._dock_anchor = anchor
        tweening = self._dock_progress < 1.0
        current = (float(self.dock_cx), float(self.dock_cy), float(self.dock_bx), float(self.dock_by))
        remaining = max(1.0, self._dock_duration_ms * (1.0 - self._dock_progress)) if tweening else 0.0
        self._set_dock_geometry(edge, anchor)
        control = self._dock_shown_control if self._dock_desired_shown else self._dock_hidden_control
        target = (float(control[0]), float(control[1]),
                  float(self._dock_hidden_body[0]), float(self._dock_hidden_body[1]))
        if tweening:
            self._dock_from, self._dock_to = current, target
            self._dock_progress = 0.0
            self._dock_duration_ms = remaining
        else:
            self._dock_from = self._dock_to = target
            self._dock_progress = 1.0
            self.dock_cx, self.dock_cy, self.dock_bx, self.dock_by = target

    def _set_dock_geometry(self, edge: str, anchor: int) -> None:
        extra = 30 if self._channel_button_available() else 0
        col_height = CONTROL_COLUMN_HEIGHT + extra
        col_top = (CONTROL_COLUMN_BOTTOM_TOP - extra) if edge == "bottom" else CONTROL_COLUMN_TOP
        col_left, col_right = self._column_local_x()
        body_anchor_x, body_anchor_y = self._dock_body_anchor
        if edge in ("left", "right"):
            anchor = max(DOCK_MARGIN_PX - col_top, min(self.screen_h - DOCK_MARGIN_PX - col_top - col_height, int(anchor)))
            if edge == "right":
                shown_x = self.screen_w - DOCK_MARGIN_PX - col_right
                hidden_x = self.screen_w - DOCK_PEEK_PX - col_left
            else:
                shown_x = DOCK_MARGIN_PX - col_left
                hidden_x = DOCK_PEEK_PX - col_right
            self._dock_shown_control = (shown_x, anchor)
            self._dock_hidden_control = (hidden_x, anchor)
            body_y = max(0, min(self.screen_h - self.height, int(round(body_anchor_y))))
            if edge == "right":
                # The whole body exits past the right edge while the vertical
                # capsule peeks; this works for either side of the feed.
                bx = self.screen_w + 10
            else:
                bx = -self.width - 16
            self._dock_hidden_body = (bx, body_y)
        elif edge == "top":
            anchor = max(DOCK_MARGIN_PX - col_left, min(self.screen_w - DOCK_MARGIN_PX - col_right, int(anchor)))
            self._dock_shown_control = (anchor, DOCK_MARGIN_PX - col_top)
            self._dock_hidden_control = (anchor, DOCK_PEEK_PX - col_top - col_height)
            bx = max(self.min_body_x, min(self.screen_w - self.width, int(round(body_anchor_x))))
            self._dock_hidden_body = (bx, -self.height - 16)
        else:  # bottom: column is drawn at the lower part of its canvas, menu expands above it
            anchor = max(DOCK_MARGIN_PX - col_left, min(self.screen_w - DOCK_MARGIN_PX - col_right, int(anchor)))
            self._dock_shown_control = (anchor, self.screen_h - DOCK_MARGIN_PX - col_top - col_height)
            self._dock_hidden_control = (anchor, self.screen_h - DOCK_PEEK_PX - col_top)
            bx = max(self.min_body_x, min(self.screen_w - self.width, int(round(body_anchor_x))))
            self._dock_hidden_body = (bx, self.screen_h + 16)

    def dock_to(self, edge: str, *, anchor: int | None = None) -> None:
        if edge not in ("left", "right", "top", "bottom"):
            raise ValueError("invalid dock edge")
        cx, cy = self._normal_control_position()
        bx, by = self.x, self.y
        self.docked_edge = edge
        self.dragging_controls = False
        self.menu_open = False
        self.channel_menu_open = False
        self.hover_action = None
        self.pressed_action = None
        self.dock_pointer_inside = False
        # The pointer that released a drag often lies where the sliding
        # capsule passes. Do not let that stale presence immediately undo
        # the hide; arm hover again only after the hide settles and the
        # pointer has been observed outside the final 8px handle.
        self._dock_hover_suppressed = True
        if anchor is None:
            anchor = cy if edge in ("left", "right") else cx
        self._dock_anchor = int(anchor)
        self._dock_body_anchor = (int(bx), int(by))
        self.dock_bx, self.dock_by = float(bx), float(by)
        self._set_dock_geometry(edge, int(anchor))
        self._dock_button_available = bool(self._channel_button_available())
        # Bottom-docked column is painted lower in the same canvas; compensate
        # its starting window origin so the visible capsule does not jump.
        bottom_shift = CONTROL_COLUMN_BOTTOM_TOP - CONTROL_COLUMN_TOP - (30 if self._channel_button_available() else 0)
        visual_cy = cy - bottom_shift if edge == "bottom" else cy
        self._dock_from = (float(cx), float(visual_cy), float(bx), float(by))
        self._dock_to = (float(self._dock_hidden_control[0]), float(self._dock_hidden_control[1]),
                         float(self._dock_hidden_body[0]), float(self._dock_hidden_body[1]))
        self.dock_cx, self.dock_cy, self.dock_bx, self.dock_by = self._dock_from
        self._dock_progress = 0.0
        self._dock_duration_ms = DOCK_HIDE_MS
        self._dock_desired_shown = False
        self._bump()

    def finish_control_drag(self) -> dict[str, Any]:
        """Release: dock if the visible capsule is near an edge, else clamp fully onscreen."""
        cx, cy = self._normal_control_position()
        col_left, col_right = self._column_local_x()
        column_bottom = CONTROL_COLUMN_TOP + CONTROL_COLUMN_HEIGHT + (30 if self._channel_button_available() else 0)
        dists = {
            "left": cx + col_left,
            "right": self.screen_w - (cx + col_right),
            "top": cy + CONTROL_COLUMN_TOP,
            "bottom": self.screen_h - (cy + column_bottom),
        }
        candidates = [(dist, edge) for edge, dist in dists.items() if dist <= DOCK_TRIGGER_PX]
        if candidates:
            _, edge = min(candidates)
            self.dock_to(edge)
            return {"type": "docked", "edge": edge, "x": self.control_position()[0], "y": self.control_position()[1]}
        actual = self.move_control_to(cx, cy)
        self._bump()
        return {"type": "dropped", "x": actual[0], "y": actual[1]}

    def _start_dock_tween(self, show: bool) -> None:
        start = (self.dock_cx, self.dock_cy, self.dock_bx, self.dock_by)
        if show:
            target = (float(self._dock_shown_control[0]), float(self._dock_shown_control[1]),
                      float(self._dock_hidden_body[0]), float(self._dock_hidden_body[1]))
            duration = DOCK_REVEAL_MS
        else:
            target = (float(self._dock_hidden_control[0]), float(self._dock_hidden_control[1]),
                      float(self._dock_hidden_body[0]), float(self._dock_hidden_body[1]))
            duration = DOCK_REVEAL_MS
        self._dock_from, self._dock_to = start, target
        self._dock_progress = 0.0
        self._dock_duration_ms = duration
        self._dock_desired_shown = show

    def dock_tick(self, dt_ms: float, cursor: tuple[int, int] | None) -> bool:
        """Advance hover-peek animation. Returns True while docked (renderer moves windows)."""
        if not self.docked_edge:
            return False
        any_menu_open = bool(self.menu_open or self.channel_menu_open)
        want_shown = bool(any_menu_open or self.dock_pointer_inside)
        if self._dock_hover_suppressed:
            if (self._dock_progress >= 1.0 and not self._dock_desired_shown
                    and not any_menu_open and not self.dock_pointer_inside):
                pointer_here = False
                if cursor is not None:
                    lx, ly = int(cursor[0]) - int(round(self.dock_cx)), int(cursor[1]) - int(round(self.dock_cy))
                    pointer_here = self.control_region_hit(lx, ly)
                if not pointer_here:
                    self._dock_hover_suppressed = False
            want_shown = any_menu_open
        if not self._dock_hover_suppressed and cursor is not None and not want_shown:
            lx, ly = int(cursor[0]) - int(round(self.dock_cx)), int(cursor[1]) - int(round(self.dock_cy))
            want_shown = self.control_region_hit(lx, ly)
        if want_shown != self._dock_desired_shown:
            self._start_dock_tween(want_shown)
        if self._dock_progress < 1.0:
            self._dock_progress = min(1.0, self._dock_progress + max(0.0, float(dt_ms)) / max(1.0, self._dock_duration_ms))
            p = self._dock_progress
            eased = p * p * (3.0 - 2.0 * p)
            self.dock_cx = self._dock_from[0] + (self._dock_to[0] - self._dock_from[0]) * eased
            self.dock_cy = self._dock_from[1] + (self._dock_to[1] - self._dock_from[1]) * eased
            self.dock_bx = self._dock_from[2] + (self._dock_to[2] - self._dock_from[2]) * eased
            self.dock_by = self._dock_from[3] + (self._dock_to[3] - self._dock_from[3]) * eased
        if (self._dock_hover_suppressed and self._dock_progress >= 1.0 and not self._dock_desired_shown
                and cursor is None and not self.dock_pointer_inside and not any_menu_open):
            self._dock_hover_suppressed = False
        return True

    def reset(self) -> None:
        self.collapsed = False
        self.docked_edge = None
        self.dragging_controls = False
        self.x, self.y = self.default_xy
        self.control_side = "left"
        self._choose_side_for_position()
        self.restore_xy = self.default_xy
        self.mode_override = None
        self.menu_open = False
        self.channel_menu_open = False
        self.channel_page = 0
        self.selected_agent_id = ALL_AGENTS
        self.channel_selection_explicit = False
        self.dsh_live_current_id = None
        self.dsh_live_revision = 0
        self.dsh_seen_current_id = None
        self.dsh_seen_revision = -1
        self.expanded_agent_ids.clear()
        self._selection_dirty = True
        self.dock_pointer_inside = False
        self._dock_hover_suppressed = False
        self.hover_action = None
        self.pressed_action = None
        self.dock_cx, self.dock_cy = map(float, self._normal_control_position())
        self.dock_bx, self.dock_by = float(self.x), float(self.y)
        self._dock_progress = 1.0
        self._dock_anchor = None
        self._dock_button_available = False
        self.body_opacity = 1.0
        self._shell_anim_active = False
        self._shell_from = self._shell_to = 1.0
        self._bump()


__all__ = ["PanelUiModel", "DOCK_TRIGGER_PX", "DOCK_PEEK_PX", "DOCK_HIDE_MS", "DOCK_REVEAL_MS",
           "SHELL_COLLAPSE_MS", "SHELL_EXPAND_MS"]
