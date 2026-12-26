"""Small Windows notification-area icon for the resident Agent Live Panel.

Only the tray icon is a traditional window-like affordance; the panel renderer
and service run without console windows via pythonw.exe/DETACHED launch.
"""
from __future__ import annotations

import os
import threading
from pathlib import Path
from typing import Callable

from .modes import available_modes


class TrayIcon:
    TRAY_ID = 1
    WM_TRAY = 0x8000 + 37

    def __init__(self, tooltip: str, icon_path: str | Path, on_action: Callable[[str], None]):
        self.tooltip = tooltip[:127]
        self.icon_path = Path(icon_path)
        self.on_action = on_action
        self.hwnd: int | None = None
        self.error: str | None = None
        self._ready = threading.Event()
        self._thread: threading.Thread | None = None
        self._hicon = None

    @staticmethod
    def make_icon(path: str | Path) -> Path:
        from PIL import Image, ImageDraw
        path = Path(path)
        path.parent.mkdir(parents=True, exist_ok=True)
        img = Image.new("RGBA", (64, 64), (0, 0, 0, 0))
        d = ImageDraw.Draw(img)
        d.rounded_rectangle((3, 3, 60, 60), radius=15, fill=(13, 39, 55, 255), outline=(82, 224, 190, 255), width=4)
        d.rounded_rectangle((17, 17, 46, 46), radius=8, outline=(232, 248, 255, 255), width=4)
        d.ellipse((27, 27, 36, 36), fill=(255, 202, 116, 255))
        img.save(path, format="ICO", sizes=[(16, 16), (32, 32), (48, 48), (64, 64)])
        return path

    def start(self, timeout: float = 2.0) -> bool:
        if os.name != "nt":
            return False
        self._thread = threading.Thread(target=self._run, name="agent-panel-tray", daemon=True)
        self._thread.start()
        self._ready.wait(timeout)
        return self.hwnd is not None and self.error is None

    def _run(self) -> None:
        try:
            import win32api
            import win32con
            import win32gui
            self._gui = win32gui
            self._con = win32con
            wc = win32gui.WNDCLASS()
            wc.hInstance = win32api.GetModuleHandle(None)
            wc.lpszClassName = f"AgentLivePanelTray_{os.getpid()}"
            wc.lpfnWndProc = self._wndproc
            self._class = wc.lpszClassName
            self._atom = win32gui.RegisterClass(wc)
            self.hwnd = win32gui.CreateWindow(wc.lpszClassName, "Agent Live Panel tray", win32con.WS_OVERLAPPED,
                                              0, 0, 0, 0, 0, 0, wc.hInstance, None)
            self._hicon = win32gui.LoadImage(0, str(self.icon_path), win32con.IMAGE_ICON, 0, 0,
                                              win32gui.LR_LOADFROMFILE | win32gui.LR_DEFAULTSIZE)
            win32gui.Shell_NotifyIcon(win32gui.NIM_ADD, (self.hwnd, self.TRAY_ID,
                                                         win32gui.NIF_MESSAGE | win32gui.NIF_ICON | win32gui.NIF_TIP,
                                                         self.WM_TRAY, self._hicon, self.tooltip))
            self._ready.set()
            win32gui.PumpMessages()
        except Exception as exc:  # noqa: BLE001
            self.error = f"{type(exc).__name__}: {exc}"
            self._ready.set()
        finally:
            try:
                if self.hwnd:
                    win32gui.Shell_NotifyIcon(win32gui.NIM_DELETE, (self.hwnd, self.TRAY_ID))
            except Exception:  # noqa: BLE001
                pass

    def _wndproc(self, hwnd, msg, wparam, lparam):
        gui, con = self._gui, self._con
        if msg == self.WM_TRAY:
            event = int(lparam) & 0xFFFF
            if event in (con.WM_RBUTTONUP, con.WM_CONTEXTMENU):
                self._menu(hwnd)
            elif event == con.WM_LBUTTONUP:
                self.on_action("toggle_panel")
            return 0
        if msg == con.WM_COMMAND:
            cmd = int(wparam) & 0xFFFF
            self._dispatch(cmd)
            return 0
        if msg == con.WM_DESTROY:
            gui.PostQuitMessage(0)
            return 0
        return gui.DefWindowProc(hwnd, msg, wparam, lparam)

    @staticmethod
    def _populate_menu(gui, con, menu):
        """Build the full right-click menu; separators need a string payload.

        pywin32's AppendMenu wrapper validates the fourth argument as str even
        for MF_SEPARATOR. Passing None raises TypeError inside the tray WNDPROC
        before TrackPopupMenu is reached, so right-click appears to do nothing.
        """
        gui.AppendMenu(menu, con.MF_STRING, 1, "显示 / 收起面板")
        gui.AppendMenu(menu, con.MF_SEPARATOR, 0, "")
        for cid, mode, label in (
            (10, "debug", "Debug 诊断"), (11, "reasoning", "推理视图"),
            (12, "agent", "Agent 视图"), (13, "game", "游戏视图"),
            (14, "concise", "简洁视图"),
        ):
            if mode in available_modes():
                gui.AppendMenu(menu, con.MF_STRING, cid, label)
        gui.AppendMenu(menu, con.MF_SEPARATOR, 0, "")
        gui.AppendMenu(menu, con.MF_STRING, 21, "停止服务并退出")

    def _menu(self, hwnd):
        gui, con = self._gui, self._con
        menu = gui.CreatePopupMenu()
        self._populate_menu(gui, con, menu)
        x, y = gui.GetCursorPos()
        gui.SetForegroundWindow(hwnd)
        try:
            cmd = gui.TrackPopupMenu(menu, gui.TPM_RETURNCMD | gui.TPM_RIGHTBUTTON, x, y, 0, hwnd, None)
            if cmd:
                self._dispatch(int(cmd))
        finally:
            gui.PostMessage(hwnd, con.WM_NULL, 0, 0)
            gui.DestroyMenu(menu)

    def _dispatch(self, cmd: int) -> None:
        mapping = {1: "toggle_panel", 2: "show_panel", 3: "hide_panel",
                   10: "mode:debug", 11: "mode:reasoning", 12: "mode:agent", 13: "mode:game", 14: "mode:concise",
                   21: "stop_service"}
        action = mapping.get(cmd)
        if action and action.startswith("mode:") and action.split(":", 1)[1] not in available_modes():
            return
        if action:
            self.on_action(action)

    def stop(self) -> None:
        if os.name == "nt" and self.hwnd:
            try:
                self._gui.PostMessage(self.hwnd, self._con.WM_CLOSE, 0, 0)
            except Exception:  # noqa: BLE001
                pass
        if self._thread is not None:
            self._thread.join(timeout=1.5)


__all__ = ["TrayIcon"]
