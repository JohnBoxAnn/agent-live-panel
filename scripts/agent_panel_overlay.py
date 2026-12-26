"""Independent, persistent Agent Live Panel renderer with a detached control pill.

Two topmost layered windows are owned by this process:
* a tiny, interactive control window containing only two persistent buttons
  (mode menu and collapse/expand). Its pill background is the drag handle;
  pressing a button can also turn into a drag after a 4 px threshold.
* a large, fully click-through information-stream body. It carries no buttons,
  never accepts activation/input, and follows the control window rigidly.

While paragraphs animate the body uses a high-resolution short frame pause and
pre-baked reusable rendering assets; settled views remain low-frequency.
"""
from __future__ import annotations

import argparse
import ctypes
import json
import os
import sys
import threading
import time
from dataclasses import replace
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from agent_live_panel.client import PanelUnavailable, read_token, request_json
from agent_live_panel.interactive import PanelUiModel
from agent_live_panel.motion import ChannelMotion
from agent_live_panel.render import (
    CONTROL_WINDOW_HEIGHT, CONTROL_WINDOW_WIDTH, DEFAULT_OVERLAY_HEIGHT, DEFAULT_OVERLAY_WIDTH, PanelView, animation_frame,
    channel_views_from_snapshot, panel_visual_key, render_controls, render_panel, view_from_snapshot,
)
from agent_live_panel.service import default_home
from agent_live_panel.tray import TrayIcon
from agent_live_panel import win_overlay as disc


class AtomicJsonFile:
    """Thread-safe JSON replacement via one mutex and tmp.replace."""

    def __init__(self, path: str | Path) -> None:
        self.path = Path(path)
        self._lock = threading.Lock()

    def write(self, payload: Any) -> bool:
        text = json.dumps(payload, ensure_ascii=False)
        tmp = self.path.with_name(self.path.name + ".tmp")
        with self._lock:
            try:
                tmp.write_text(text, encoding="utf-8")
                tmp.replace(self.path)
                return True
            except OSError:
                try:
                    tmp.unlink()
                except OSError:
                    pass
                return False


def save_ui_state(ui: PanelUiModel, writer: AtomicJsonFile, state_lock, save_lock) -> bool:
    """Snapshot and persist UI state without interleaving concurrent writers."""
    with save_lock:
        with state_lock:
            payload = ui.persist()
        return writer.write(payload)


def flush_selection_dirty(ui: PanelUiModel, writer: AtomicJsonFile, state_lock, save_lock) -> bool:
    """Persist a dirty channel selection; keep it dirty if the write fails."""
    with save_lock:
        with state_lock:
            dirty = ui.consume_selection_dirty()
            if not dirty:
                return True
            payload = ui.persist()
        try:
            written = bool(writer.write(payload))
        except Exception:
            with state_lock:
                ui.mark_selection_dirty()
            raise
        if not written:
            with state_lock:
                ui.mark_selection_dirty()
        return written


if os.name == "nt":
    _u = disc._user32
    _u.SetCapture.argtypes = [disc.wintypes.HWND]
    _u.SetCapture.restype = disc.wintypes.HWND
    _u.ReleaseCapture.argtypes = []
    _u.ReleaseCapture.restype = disc.wintypes.BOOL
    _u.GetCapture.argtypes = []
    _u.GetCapture.restype = disc.wintypes.HWND
    _u.GetCursorPos.argtypes = [ctypes.POINTER(disc._POINT)]
    _u.GetCursorPos.restype = disc.wintypes.BOOL
    _u.ClientToScreen.argtypes = [disc.wintypes.HWND, ctypes.POINTER(disc._POINT)]
    _u.ClientToScreen.restype = disc.wintypes.BOOL
    _u.ScreenToClient.argtypes = [disc.wintypes.HWND, ctypes.POINTER(disc._POINT)]
    _u.ScreenToClient.restype = disc.wintypes.BOOL
    _u.SetTimer.argtypes = [disc.wintypes.HWND, ctypes.c_size_t, disc.wintypes.UINT, ctypes.c_void_p]
    _u.SetTimer.restype = ctypes.c_size_t
    _u.KillTimer.argtypes = [disc.wintypes.HWND, ctypes.c_size_t]
    _u.KillTimer.restype = disc.wintypes.BOOL
    _u.GetAsyncKeyState.argtypes = [ctypes.c_int]
    _u.GetAsyncKeyState.restype = ctypes.c_short

    class _TRACKMOUSEEVENT(ctypes.Structure):
        _fields_ = [("cbSize", disc.wintypes.DWORD), ("dwFlags", disc.wintypes.DWORD),
                    ("hwndTrack", disc.wintypes.HWND), ("dwHoverTime", disc.wintypes.DWORD)]

    class ControlPanelOverlay(disc.LayeredOverlay):
        """Tiny separately-movable interactive pill + transient mode chooser."""

        WS_EX_DISCLOSURE = disc.LayeredOverlay.WS_EX_DISCLOSURE & ~disc.LayeredOverlay.WS_EX_TRANSPARENT
        WM_MOUSEMOVE = 0x0200
        WM_LBUTTONDOWN = 0x0201
        WM_LBUTTONUP = 0x0202
        WM_CAPTURECHANGED = 0x0215
        WM_MOUSELEAVE = 0x02A3
        WM_TIMER = 0x0113
        WM_CANCELMODE = 0x001F
        DRAG_POLL_TIMER = 1
        HTCLIENT = 1
        SWP_ASYNCWINDOWPOS = 0x4000

        def __init__(self, state, ui: PanelUiModel, *, on_event=None, on_move=None, **kwargs):
            super().__init__(state, title="Agent Live Panel controls", **kwargs)
            self.ui = ui
            self.x, self.y = ui.control_position()
            self._on_event = on_event or (lambda event: None)
            self._on_move = on_move or (lambda x, y: (x, y))
            self._pointer_active = False
            self._dragging = False
            self._pressed_zone: str | None = None
            self._drag_origin_screen = (0, 0)
            self._drag_origin_control = (self.x, self.y)
            self._tracking_leave = False
            self._polling_drag = False

        def _stop_drag_poll(self, hwnd) -> None:
            if self._polling_drag:
                _u.KillTimer(hwnd, self.DRAG_POLL_TIMER)
                self._polling_drag = False

        def _update_drag(self, hwnd, sx: int, sy: int) -> None:
            """Shared by captured mouse messages and the owner-thread timer."""
            dx, dy = sx - self._drag_origin_screen[0], sy - self._drag_origin_screen[1]
            if not self._dragging and dx * dx + dy * dy >= 16:  # 4 px click-vs-drag threshold
                self._dragging = True
                self.ui.pointer_cancel()
            if self._dragging:
                if not self._polling_drag:
                    if _u.SetTimer(hwnd, self.DRAG_POLL_TIMER, 8, None):
                        self._polling_drag = True
                target = (self._drag_origin_control[0] + dx, self._drag_origin_control[1] + dy)
                actual = self._on_move(*target)
                self.move_to(*actual)

        def _finish_drag(self, hwnd, *, release_capture: bool = True) -> None:
            """Idempotent finalize for button-up, timer key-up, capture loss/cancel."""
            if not self._pointer_active and not self._dragging:
                return
            self._pointer_active = False
            self._dragging = False
            self._pressed_zone = None
            self._stop_drag_poll(hwnd)
            if release_capture and int(_u.GetCapture() or 0) == int(hwnd):
                _u.ReleaseCapture()
            self.ui.pointer_cancel()
            event = self.ui.finish_control_drag()
            actual = self.ui.control_position()
            self.move_to(*actual)
            self._on_event(event)

        def _cancel_pointer(self, hwnd) -> None:
            self._pointer_active = False
            self._dragging = False
            self._pressed_zone = None
            self._stop_drag_poll(hwnd)
            self.ui.pointer_cancel()

        def _position(self) -> tuple[int, int]:
            return int(self.x), int(self.y)

        def move_to(self, x: int, y: int) -> None:
            self.x, self.y = int(x), int(y)
            if self.hwnd:
                _u.SetWindowPos(self.hwnd, self.HWND_TOPMOST, self.x, self.y, 0, 0,
                                self.SWP_NOSIZE | self.SWP_NOACTIVATE | self.SWP_SHOWWINDOW
                                | self.SWP_NOOWNERZORDER | self.SWP_ASYNCWINDOWPOS)

        @staticmethod
        def _xy(lparam) -> tuple[int, int]:
            x = int(lparam) & 0xFFFF
            y = (int(lparam) >> 16) & 0xFFFF
            return (x - 65536 if x >= 32768 else x, y - 65536 if y >= 32768 else y)

        @staticmethod
        def _client_to_screen(hwnd, x: int, y: int) -> tuple[int, int]:
            pt = disc._POINT(int(x), int(y))
            _u.ClientToScreen(hwnd, ctypes.byref(pt))
            return int(pt.x), int(pt.y)

        @staticmethod
        def _screen_to_client(hwnd, x: int, y: int) -> tuple[int, int]:
            pt = disc._POINT(int(x), int(y))
            _u.ScreenToClient(hwnd, ctypes.byref(pt))
            return int(pt.x), int(pt.y)

        def _track_leave(self, hwnd) -> None:
            if self._tracking_leave:
                return
            tme = _TRACKMOUSEEVENT(ctypes.sizeof(_TRACKMOUSEEVENT), 0x00000002, hwnd, 0)
            if _u.TrackMouseEvent(ctypes.byref(tme)):
                self._tracking_leave = True

        def _wndproc(self, hwnd, msg, wparam, lparam):
            if msg == self.WM_NCHITTEST:
                # WM_NCHITTEST coordinates are SCREEN pixels, unlike mouse
                # message lParams below which are client-local. Comparing raw
                # screen coordinates to local rects made every real click pass
                # through, while synthetic SendMessage(local coords) happened
                # to work. Convert with the real Win32 mapping every time.
                sx, sy = self._xy(lparam)
                x, y = self._screen_to_client(hwnd, sx, sy)
                return self.HTCLIENT if self.ui.control_region_hit(x, y) else self.HTTRANSPARENT
            if msg == self.WM_LBUTTONDOWN:
                x, y = self._xy(lparam)
                if not self.ui.control_region_hit(x, y):
                    return 0
                self._pointer_active = True
                self._dragging = False
                if self.ui.docked_edge:
                    self.ui.dock_pointer_inside = True
                self._pressed_zone = self.ui.pointer_down(x, y)
                self._drag_origin_screen = self._client_to_screen(hwnd, x, y)
                self._drag_origin_control = (self.x, self.y)
                _u.SetCapture(hwnd)
                return 0
            if msg == self.WM_MOUSEMOVE:
                x, y = self._xy(lparam)
                if self._pointer_active:
                    sx, sy = self._client_to_screen(hwnd, x, y)
                    self._update_drag(hwnd, sx, sy)
                    return 0
                self.ui.pointer_hover(x, y)
                if self.ui.docked_edge:
                    self.ui.dock_pointer_inside = self.ui.control_region_hit(x, y)
                self._track_leave(hwnd)
                return 0
            if msg == self.WM_MOUSELEAVE:
                self._tracking_leave = False
                self.ui.dock_pointer_inside = False
                if not self._pointer_active:
                    self.ui.pointer_hover(-1, -1)
                return 0
            if msg == self.WM_LBUTTONUP:
                if not self._pointer_active:
                    return 0
                x, y = self._xy(lparam)
                was_dragging = self._dragging
                if was_dragging:
                    self._finish_drag(hwnd)
                else:
                    self._pointer_active = False
                    self._dragging = False
                    self._pressed_zone = None
                    self._stop_drag_poll(hwnd)
                    if int(_u.GetCapture() or 0) == int(hwnd):
                        _u.ReleaseCapture()
                    event = self.ui.pointer_up(x, y, allow_click=True)
                    if event is not None:
                        self._on_event(event)
                return 0
            if msg == self.WM_CAPTURECHANGED:
                if self._dragging:
                    # Capture was stolen (foreground switch/popup): finalize at
                    # the last tracked position so model dragging state never
                    # sticks and logs always receive exactly one dropped/docked.
                    self._finish_drag(hwnd, release_capture=False)
                    return 0
                if self._pointer_active:
                    self._cancel_pointer(hwnd)
                return 0
            if msg == self.WM_CANCELMODE:
                if self._dragging:
                    self._finish_drag(hwnd, release_capture=False)
                    return 0
                if self._pointer_active:
                    self._cancel_pointer(hwnd)
                return 0
            if msg == self.WM_TIMER and wparam == self.DRAG_POLL_TIMER:
                if not self._pointer_active or not self._dragging:
                    self._stop_drag_poll(hwnd)
                    return 0
                pt = disc._POINT()
                if _u.GetCursorPos(ctypes.byref(pt)):
                    self._update_drag(hwnd, int(pt.x), int(pt.y))
                if not (int(_u.GetAsyncKeyState(0x01)) & 0x8000):
                    # Background NOACTIVATE windows may miss WM_LBUTTONUP;
                    # physical key state ends the drag exactly once.
                    self._finish_drag(hwnd)
                return 0
            return super()._wndproc(hwnd, msg, wparam, lparam)

    class FeedPanelOverlay(disc.LayeredOverlay):
        """Fully click-through feed body; moves with the control window."""

        SWP_ASYNCWINDOWPOS = 0x4000

        def __init__(self, state, ui: PanelUiModel, **kwargs):
            super().__init__(state, title="Agent Live Panel feed", **kwargs)
            self.ui = ui
            self.x, self.y = ui.x, ui.y
            self.z_after_hwnd: int | None = None

        def _position(self) -> tuple[int, int]:
            return int(self.x), int(self.y)

        def move_to(self, x: int, y: int) -> None:
            self.x, self.y = int(x), int(y)
            if self.hwnd:
                insert_after = int(self.z_after_hwnd) if self.z_after_hwnd else self.HWND_TOPMOST
                _u.SetWindowPos(self.hwnd, insert_after, self.x, self.y, 0, 0,
                                self.SWP_NOSIZE | self.SWP_NOACTIVATE | self.SWP_SHOWWINDOW
                                | self.SWP_NOOWNERZORDER | self.SWP_ASYNCWINDOWPOS)


class ViewState:
    def __init__(self, ui: PanelUiModel, *, motion_state_path: str | Path | None = None) -> None:
        self.ui = ui
        self._lock = threading.Lock()
        self.motion = ChannelMotion()
        self._wire_views: dict[str, PanelView] | None = None
        self._wire_view: PanelView | None = None
        self._motion_state_path = Path(motion_state_path) if motion_state_path is not None else None
        self._motion_state_saved: str | None = None
        self._last_motion_persist_check = 0.0
        if self._motion_state_path is not None:
            try:
                saved = json.loads(self._motion_state_path.read_text(encoding="utf-8"))
                if isinstance(saved, dict):
                    self.motion.restore_persisted(saved)
            except (OSError, ValueError, TypeError):
                pass
            self._motion_state_saved = self._motion_state_token()

    def _motion_state_token(self) -> str:
        return json.dumps({
            "resume": self.motion.watchdog_resume_states(),
            "retired": self.motion.watchdog_retired_states(),
        }, sort_keys=True, separators=(",", ":"))

    def _persist_motion_state(self) -> None:
        """Persist every channel lane's active watchdog occurrence cursor.

        Ordinary messages need no renderer state: their durable receipt lives
        in the service event. The watchdog can be re-admitted after being
        rotated out, so its visible occurrence anchor must also survive a
        renderer restart without touching service events. v2 stores the
        per-channel map plus the legacy top-level overview cursor.
        """
        token = self._motion_state_token()
        if self._motion_state_path is None or token == self._motion_state_saved:
            return
        try:
            payload = self.motion.persisted_payload()
            tmp = self._motion_state_path.with_name(self._motion_state_path.name + ".tmp")
            tmp.write_text(json.dumps(payload, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
            tmp.replace(self._motion_state_path)
            self._motion_state_saved = token
        except OSError:
            pass

    def snapshot(self) -> PanelView:
        with self._lock:
            now_ms = int(time.time() * 1000)
            # Shell fades use monotonic ms (same clock as click()); feed motion
            # and TTL deadlines remain in wall-clock milliseconds.
            self.ui.tick_shell(time.monotonic() * 1000.0)
            # Motion owns entrance, TTL slow fade and fast eviction timelines
            # for EVERY resident channel, including hidden ones. Advance all
            # lanes at render cadence; selection only chooses which framed lane
            # ui.view() returns, never rebuilding or replaying a lane.
            if self._wire_views is not None:
                frames = self.motion.frame_views(now_ms)
                rendered_view = self.ui.update_frames(frames)
                # Snapshot is called at 120 Hz during animation and 20 Hz while
                # idle. Building the complete per-channel watchdog token on
                # every frame is pure overhead: update_views persists changes
                # immediately on each poll, and this hot-path check only needs
                # to catch frame-driven expiry/retirement at <=5 Hz.
                wall = time.monotonic()
                if wall - self._last_motion_persist_check >= 0.2:
                    self._persist_motion_state()
                    self._last_motion_persist_check = wall
                return rendered_view
            return animation_frame(self.ui.view(), now_ms)

    def update(self, view: PanelView) -> None:
        """Legacy single-view update (also used by existing unit tests)."""
        with self._lock:
            self._wire_view = view
            self._wire_views = {"*": view}
            now_ms = int(time.time() * 1000)
            self.ui.update_base(self.motion.update(view, now_ms))
            self._persist_motion_state()

    def update_views(self, views: dict[str, PanelView]) -> None:
        """Advance all channel lanes from one poll's independently built views."""
        with self._lock:
            self._wire_views = dict(views)
            self._wire_view = views.get("*")
            now_ms = int(time.time() * 1000)
            frames = self.motion.update_views(views, now_ms)
            self.ui.update_frames(frames)
            self._persist_motion_state()

    def clicked(self, event: dict) -> None:
        with self._lock:
            self.ui._bump()

    def reset(self) -> None:
        with self._lock:
            self.motion.reset()
            self._wire_view = None
            self._wire_views = None
            self.ui.reset()


class ControlState:
    """Snapshot adapter for the control window: never animated itself."""

    def __init__(self, ui: PanelUiModel, lock: threading.Lock) -> None:
        self.ui, self._lock = ui, lock

    def snapshot(self) -> PanelView:
        with self._lock:
            # Ignore per-poll body animation/revision/message-age churn: the
            # pill repaints only for visual changes (hover/press/menu/mode/collapse).
            return replace(self.ui.view(), ui_revision=0, animation_ms=0, messages=(), status="",
                           motion_cards=(), watchdog=None, body_opacity=1.0)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--home", default=None)
    ap.add_argument("--url", default=None)
    ap.add_argument("--duration", type=float, default=0.0, help="0 = resident until explicit close; positive only for demos/tests")
    ap.add_argument("--photo", default=None, help="optional real desktop photo only on graceful explicit exit")
    ap.add_argument("--alpha", type=int, default=232)
    ap.add_argument("--anchor", default="top-right")
    ap.add_argument("--width", type=int, default=DEFAULT_OVERLAY_WIDTH)
    ap.add_argument("--height", type=int, default=DEFAULT_OVERLAY_HEIGHT)
    ap.add_argument("--reset-ui", action="store_true")
    args = ap.parse_args(argv)
    # Keep the GIL hand-off short so the layering thread stays on its 60 Hz
    # cadence even while the polling/telemetry thread is processing a snapshot.
    try:
        sys.setswitchinterval(0.001)
    except (AttributeError, ValueError):
        pass
    if os.name != "nt":
        raise SystemExit("interactive panel overlay requires Windows")
    home = Path(args.home) if args.home else default_home()
    home.mkdir(parents=True, exist_ok=True)
    ui_file = home / "renderer_ui.json"
    ui_file_store = AtomicJsonFile(ui_file)
    ui_save_lock = threading.Lock()
    try:
        saved = json.loads(ui_file.read_text(encoding="utf-8")) if ui_file.exists() else {}
    except Exception:  # noqa: BLE001
        saved = {}
    screen_w = int(disc._user32.GetSystemMetrics(0))
    screen_h = int(disc._user32.GetSystemMetrics(1))
    ui = PanelUiModel(width=args.width, height=args.height, screen_w=screen_w, screen_h=screen_h,
                      margin=24, persisted=saved)
    if args.reset_ui:
        ui.reset()
    url = (args.url or "http://127.0.0.1:32178").rstrip("/")
    token = read_token(home)
    state = ViewState(ui, motion_state_path=home / "renderer_motion.json")
    control_state = ControlState(ui, state._lock)

    def save_ui() -> bool:
        return save_ui_state(ui, ui_file_store, state._lock, ui_save_lock)
    if args.reset_ui:
        save_ui()

    requester = "desktop.overlay"
    mode_ttl_ms = 300_000
    runtime_info = {"mode_request_errors": 0, "last_action": None}
    exit_requested = threading.Event()
    movement_lock = threading.Lock()

    def on_event(event: dict) -> None:
        runtime_info["last_action"] = event
        print("[agent-panel] ui", json.dumps(event, ensure_ascii=False), flush=True)
        if event.get("type") in {"moved", "dropped", "docked", "expand"}:
            # Drag release can clamp the group back fully on-screen (or start an
            # edge-dock tween); synchronize both real windows to the model.
            with movement_lock:
                with state._lock:
                    control_pos, body_pos = ui.window_positions()
                control_overlay.move_to(*control_pos)
                overlay.move_to(*body_pos)
        if event.get("type") == "mode_change":
            try:
                request_json(url, token, "GET", "/api/v1/mode", timeout=1.0)
                # Reuse one request per requester; service replaces its previous lease.
                out = request_json(url, token, "POST", "/api/v1/mode/request",
                                   {"mode": event["mode"], "requester": requester, "ttl_ms": mode_ttl_ms}, timeout=1.2)
                ui.mode_override = None
                print("[agent-panel] mode lease", json.dumps({"mode": out["active_mode"], "lease": out["lease_id"]}, ensure_ascii=False), flush=True)
            except Exception as exc:  # noqa: BLE001
                runtime_info["mode_request_errors"] += 1
                ui.mode_override = None
                print("[agent-panel] mode request failed", str(exc), flush=True)
        save_ui()

    def on_control_move(cx: int, cy: int) -> tuple[int, int]:
        with state._lock:
            actual = ui.drag_control_to(cx, cy)
            body_x, body_y = ui.x, ui.y
        with movement_lock:
            overlay.move_to(body_x, body_y)
        return actual

    # Smooth high-refresh animation budget: the overlay loop subtracts work
    # time and sleeps only the unused part of each 8.33 ms cycle. Idle
    # snapshots are still skipped cheaply at <=20 Hz.
    overlay = FeedPanelOverlay(state, ui, width=args.width, height=args.height, alpha=args.alpha,
                               anchor=args.anchor, logger=lambda s: print(s, flush=True),
                               frame_interval_s=1.0 / 120.0, renderer=render_panel,
                               visual_key=panel_visual_key)
    control_overlay = ControlPanelOverlay(control_state, ui, on_event=on_event, on_move=on_control_move,
                                          width=CONTROL_WINDOW_WIDTH, height=CONTROL_WINDOW_HEIGHT,
                                          alpha=248, anchor="top-right", logger=lambda s: print(s, flush=True),
                                          frame_interval_s=0.05, renderer=render_controls)
    # Create the body first, then the control window so the pill is above it.
    overlay.start()
    control_overlay.start()
    overlay.z_after_hwnd = control_overlay.hwnd
    initial_control, initial_body = ui.window_positions()
    control_overlay.move_to(*initial_control)
    overlay.move_to(*initial_body)
    pid_file = home / "renderer.pid"
    pid_file.write_text(str(os.getpid()), encoding="utf-8")
    stop_flag = home / "renderer.stop"
    try:
        stop_flag.unlink()
    except OSError:
        pass
    print("[agent-panel] renderer ready", json.dumps(overlay.info, ensure_ascii=False), flush=True)
    print("[agent-panel] control ready", json.dumps(control_overlay.info, ensure_ascii=False), flush=True)
    dock_stop = threading.Event()

    def dock_loop() -> None:
        """Edge auto-hide: slide/fade-away and hover peek-out, independent of body FPS."""
        last_tick = time.monotonic()
        while not dock_stop.is_set():
            now_tick = time.monotonic()
            dt_ms = max(0.0, (now_tick - last_tick) * 1000.0)
            last_tick = now_tick
            with movement_lock:
                with state._lock:
                    docked = bool(ui.docked_edge)
                    cursor = None
                    if docked:
                        pt = disc._POINT()
                        _u.GetCursorPos(ctypes.byref(pt))
                        cursor = (int(pt.x), int(pt.y))
                    active = ui.dock_tick(dt_ms, cursor)
                    positions = ui.window_positions() if active else None
                    if active and positions is not None:
                        control_overlay.move_to(*positions[0])
                        overlay.move_to(*positions[1])
            time.sleep(0.004 if docked else 0.03)

    dock_thread = threading.Thread(target=dock_loop, name="agent-panel-dock-animation", daemon=True)
    dock_thread.start()
    tray: TrayIcon | None = None

    def on_tray(action: str) -> None:
        event = None
        mode_event = None
        with state._lock:
            if action == "toggle_panel":
                event = ui.click("restore" if (ui.collapsed or ui.docked_edge) else "collapse_toggle")
            elif action == "show_panel":
                if ui.collapsed or ui.docked_edge:
                    event = ui.click("restore")
            elif action == "hide_panel":
                if not ui.collapsed and not ui.docked_edge:
                    event = ui.click("collapse_toggle")
            elif action.startswith("mode:"):
                mode_event = action.split(":", 1)[1]
                ui.click("mode:" + mode_event)
        if event is not None:
            runtime_info["last_action"] = event
            print("[agent-panel] tray", json.dumps(event, ensure_ascii=False), flush=True)
            if event.get("type") == "restore":
                restored_control, restored_body = ui.window_positions()
                control_overlay.move_to(*restored_control)
                overlay.move_to(*restored_body)
        if mode_event is not None:
            runtime_info["last_action"] = {"type": "tray_mode", "mode": mode_event}
            on_event({"type": "mode_change", "mode": mode_event})
        save_ui()
        if action == "exit_tray":
            exit_requested.set()
        if action == "stop_service":
            try:
                request_json(url, token, "POST", "/api/v1/shutdown", {}, timeout=1.2)
            except Exception:  # noqa: BLE001
                pass
            exit_requested.set()

    try:
        TrayIcon.make_icon(home / "tray.ico")
        tray = TrayIcon("Agent Live Panel · 点击显示或收起", home / "tray.ico", on_tray)
        tray_ok = tray.start()
        runtime_info["tray_started"] = bool(tray_ok)
        runtime_info["tray_error"] = tray.error
        print("[agent-panel] tray", json.dumps({"ok": tray_ok, "hwnd": tray.hwnd, "error": tray.error}, ensure_ascii=False), flush=True)
    except Exception as exc:  # noqa: BLE001
        runtime_info["tray_started"] = False
        runtime_info["tray_error"] = str(exc)
    started = time.monotonic()
    last_error = None
    last_renew = time.monotonic()
    perf_file = home / "renderer_runtime.json"
    perf_prev_time = None
    perf_prev_renders = None
    perf_last_write = 0.0
    try:
        while not exit_requested.is_set() and (args.duration <= 0 or time.monotonic() - started < args.duration):
            if stop_flag.exists():
                exit_requested.set()
                break
            try:
                snap = request_json(url, token, "GET", "/api/v1/snapshot", timeout=0.7)
                # Build the independent candidate slices for `*` and every
                # Agent channel; all resident lanes advance on every poll.
                channel_views = channel_views_from_snapshot(snap)
                state.update_views(channel_views)
                if not flush_selection_dirty(ui, ui_file_store, state._lock, ui_save_lock):
                    runtime_info["ui_save_errors"] = int(runtime_info.get("ui_save_errors", 0)) + 1
                # No unconditional revision bump: motion.frame derives quantized
                # ages at render cadence, so visible labels tick once per second
                # (or animate at 60fps) while idle does not repaint at 5Hz just
                # because a poll happened.
                # If this UI owns a mode lease, renew before TTL; external leases win by recency.
                pres = snap.get("presentation") or {}
                mine = next((x for x in pres.get("leases", []) if x.get("requester") == requester), None)
                if mine is not None and time.monotonic() - last_renew >= 60.0:
                    request_json(url, token, "POST", "/api/v1/mode/request",
                                 {"mode": mine["mode"], "requester": requester, "ttl_ms": mode_ttl_ms}, timeout=1.0)
                    last_renew = time.monotonic()
                last_error = None
            except Exception as exc:  # noqa: BLE001
                last_error = str(exc)
            # Lightweight live telemetry for verifying real animation cadence.
            perf_now = time.monotonic()
            if perf_now - perf_last_write >= 0.2:
                try:
                    sampled_view = state.snapshot()
                    renders_now = int(overlay.info.get("renders", 0))
                    observed_fps = None
                    if perf_prev_time is not None and perf_now > perf_prev_time:
                        observed_fps = round((renders_now - perf_prev_renders) / (perf_now - perf_prev_time), 2)
                    payload = {"sampled_monotonic": round(perf_now, 6), "sampled_wall_ms": int(time.time() * 1000),
                               "renders": renders_now, "observed_fps": observed_fps,
                               "control_renders": int(control_overlay.info.get("renders", 0)),
                               "animation_ms": int(sampled_view.animation_ms), "message_count": len(sampled_view.messages),
                               "visible_cards": len(sampled_view.motion_cards) or len(sampled_view.messages),
                               "selected_agent_id": sampled_view.selected_agent_id,
                               "body_opacity": round(float(ui.body_opacity), 3),
                               "shell_animating": bool(ui._shell_anim_active),
                               "queue_motion": state.motion.snapshot_diagnostics(int(time.time() * 1000)),
                               "channel_motions": state.motion.snapshot_diagnostics_all(int(time.time() * 1000)),
                               "target_hz": round(1.0 / overlay.frame_interval_s, 2),
                               "frame_interval_ms": round(overlay.frame_interval_s * 1000.0, 3),
                               "render_ms": overlay.info.get("render_ms"), "blit_ms": overlay.info.get("blit_ms"),
                               "blit_rows": overlay.info.get("blit_rows"),
                               "blit_bytes": overlay.info.get("blit_bytes"),
                               "full_blits": overlay.info.get("full_blits"),
                               "feed_hwnd": overlay.hwnd, "control_hwnd": control_overlay.hwnd,
                               "docked_edge": ui.docked_edge,
                               "control_pos": list(ui.control_position()),
                               "dock_pointer_inside": bool(ui.dock_pointer_inside),
                               "dock_progress": round(float(ui._dock_progress), 3),
                               "dock_desired_shown": bool(ui._dock_desired_shown),
                               "dock_dock_c": [round(ui.dock_cx, 1), round(ui.dock_cy, 1)],
                               "last_error": last_error}
                    tmp = perf_file.with_name(perf_file.name + ".tmp")
                    tmp.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
                    tmp.replace(perf_file)
                    perf_prev_time, perf_prev_renders, perf_last_write = perf_now, renders_now, perf_now
                except Exception:  # noqa: BLE001 - telemetry must never break the renderer
                    pass
            time.sleep(0.2)
        if args.photo:
            from PIL import ImageGrab
            path = Path(args.photo)
            path.parent.mkdir(parents=True, exist_ok=True)
            overlay.set_capture_exclusion(False)
            time.sleep(0.25)
            shot = ImageGrab.grab()
            shot.save(path)
            x, y = overlay._position()
            shot.crop((x, y, x + overlay.width, y + overlay.height)).save(path.with_name(path.stem + "_card.png"))
            overlay.set_capture_exclusion(True)
            print("[agent-panel] photo", path, list(shot.size), flush=True)
    except KeyboardInterrupt:
        pass
    finally:
        dock_stop.set()
        dock_thread.join(timeout=1.5)
        if tray is not None:
            tray.stop()
        control_overlay.close()
        overlay.close()
        save_ui()
        try:
            if pid_file.exists() and int(pid_file.read_text().strip()) == os.getpid():
                pid_file.unlink()
        except Exception:  # noqa: BLE001
            pass
        try:
            stop_flag.unlink()
        except OSError:
            pass
    print(json.dumps({"renderer": overlay.info, "control": control_overlay.info, "service": url, "last_error": last_error,
                      "ui": ui.persist(), "events": runtime_info, "service_still_independent": True}, ensure_ascii=False), flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
