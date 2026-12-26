"""Generic Win32 layered overlay used by Agent Live Panel.

This module carries the panel's generic Pillow/GDI pixel helpers and its
click-through layered-window host. It is self-contained and does not import a
game runtime or any external application package.
"""
from __future__ import annotations

import ctypes
import os
import threading
import time
from functools import lru_cache
from pathlib import Path
from typing import Any, Callable

from PIL import Image, ImageDraw, ImageFont


def _font_dir() -> Path:
    return Path(os.environ.get("WINDIR", r"C:\Windows")) / "Fonts"


@lru_cache(maxsize=128)
def load_font(name: str, size: int) -> ImageFont.FreeTypeFont:
    path = _font_dir() / name
    try:
        return ImageFont.truetype(str(path), size=size, index=0)
    except OSError:
        return ImageFont.truetype(str(_font_dir() / "simhei.ttf"), size=size)


def fit_text(draw: ImageDraw.ImageDraw, text: str, font: ImageFont.FreeTypeFont, max_width: int) -> str:
    text = " ".join(str(text).replace("\r", " ").replace("\n", " ").split())
    if draw.textlength(text, font=font) <= max_width:
        return text
    ellipsis = "…"
    lo, hi = 0, len(text)
    while lo < hi:
        mid = (lo + hi + 1) // 2
        if draw.textlength(text[:mid] + ellipsis, font=font) <= max_width:
            lo = mid
        else:
            hi = mid - 1
    return text[:lo].rstrip() + ellipsis


def rgba_to_premultiplied_bgra(img: Image.Image) -> bytes:
    """Pillow RGBA -> UpdateLayeredWindow ULW_ALPHA byte layout."""
    if img.mode != "RGBA":
        img = img.convert("RGBA")
    # Pillow's native premultiplied-alpha conversion plus its BGRA packer keeps
    # animated frames efficient. Output is byte-identical to
    # UpdateLayeredWindow's premultiplied BGRA contract.
    return img.convert("RGBa").tobytes("raw", "BGRa")


_BBox = tuple[int, int, int, int]


def _safe_bbox(box: _BBox | None, width: int, height: int) -> _BBox | None:
    """Treat invalid bounds as fully occupied, including for the next clear."""
    if box is None:
        return None
    if isinstance(box, tuple) and len(box) == 4 and all(isinstance(v, int) for v in box):
        left, top, right, bottom = box
        if 0 <= left < right <= width and 0 <= top < bottom <= height:
            return box
    return 0, 0, width, height


def _write_dib_rows(bits: ctypes.c_void_p, size: tuple[int, int], img: Image.Image,
                    previous: _BBox | None) -> tuple[_BBox | None, int]:
    """Update a top-down 32-bit DIB and return the new alpha bounds and row count."""
    if img.size != size:
        raise RuntimeError("card bitmap has unexpected size")
    if img.mode != "RGBA":
        img = img.convert("RGBA")
    width, height = size
    try:
        # RGBA getbbox uses alpha by default, without allocating a channel copy.
        current = img.getbbox()
    except Exception:  # A failed bounds query must still allow a full blit.
        current = (0, 0, width, height)
    current = _safe_bbox(current, width, height)
    previous = _safe_bbox(previous, width, height)
    boxes = [box for box in (previous, current) if box is not None]
    if not boxes:
        return None, 0

    # Outside the union both frames premultiply to zero, even with hidden RGB.
    if min(box[0] for box in boxes) == 0 and max(box[2] for box in boxes) == width:
        top, bottom = 0, height
    else:
        top = min(box[1] for box in boxes)
        bottom = max(box[3] for box in boxes)  # exclusive
    rows = bottom - top
    if rows < height:
        img = img.crop((0, top, width, bottom))
    data = rgba_to_premultiplied_bgra(img)
    stride = width * 4
    if len(data) != rows * stride:
        raise RuntimeError("card bitmap has unexpected size")
    ctypes.memmove(bits.value + top * stride, data, len(data))
    return current, rows


if os.name == "nt":
    from ctypes import wintypes

    _LONG_PTR = ctypes.c_ssize_t
    _WNDPROC = ctypes.WINFUNCTYPE(_LONG_PTR, wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM)

    class _WNDCLASSEXW(ctypes.Structure):
        _fields_ = [
            ("cbSize", wintypes.UINT), ("style", wintypes.UINT), ("lpfnWndProc", _WNDPROC),
            ("cbClsExtra", ctypes.c_int), ("cbWndExtra", ctypes.c_int),
            ("hInstance", wintypes.HINSTANCE), ("hIcon", wintypes.HICON),
            ("hCursor", wintypes.HANDLE), ("hbrBackground", wintypes.HBRUSH),
            ("lpszMenuName", wintypes.LPCWSTR), ("lpszClassName", wintypes.LPCWSTR),
            ("hIconSm", wintypes.HICON),
        ]

    class _BITMAPINFOHEADER(ctypes.Structure):
        _fields_ = [
            ("biSize", wintypes.DWORD), ("biWidth", wintypes.LONG), ("biHeight", wintypes.LONG),
            ("biPlanes", wintypes.WORD), ("biBitCount", wintypes.WORD), ("biCompression", wintypes.DWORD),
            ("biSizeImage", wintypes.DWORD), ("biXPelsPerMeter", wintypes.LONG),
            ("biYPelsPerMeter", wintypes.LONG), ("biClrUsed", wintypes.DWORD),
            ("biClrImportant", wintypes.DWORD),
        ]

    class _BITMAPINFO(ctypes.Structure):
        _fields_ = [("bmiHeader", _BITMAPINFOHEADER), ("bmiColors", wintypes.DWORD * 3)]

    class _BLENDFUNCTION(ctypes.Structure):
        _fields_ = [("BlendOp", ctypes.c_ubyte), ("BlendFlags", ctypes.c_ubyte),
                    ("SourceConstantAlpha", ctypes.c_ubyte), ("AlphaFormat", ctypes.c_ubyte)]

    class _POINT(ctypes.Structure):
        _fields_ = [("x", wintypes.LONG), ("y", wintypes.LONG)]

    class _SIZE(ctypes.Structure):
        _fields_ = [("cx", wintypes.LONG), ("cy", wintypes.LONG)]

    class _MSG(ctypes.Structure):
        _fields_ = [("hwnd", wintypes.HWND), ("message", wintypes.UINT),
                    ("wParam", wintypes.WPARAM), ("lParam", wintypes.LPARAM),
                    ("time", wintypes.DWORD), ("pt", _POINT)]

    _user32 = ctypes.WinDLL("user32", use_last_error=True)
    _gdi32 = ctypes.WinDLL("gdi32", use_last_error=True)
    _kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    _HANDLE = ctypes.c_void_p
    _kernel32.GetModuleHandleW.argtypes = [wintypes.LPCWSTR]
    _kernel32.GetModuleHandleW.restype = wintypes.HMODULE
    _user32.LoadCursorW.argtypes = [wintypes.HINSTANCE, wintypes.LPCWSTR]
    _user32.LoadCursorW.restype = wintypes.HANDLE
    _user32.RegisterClassExW.argtypes = [ctypes.POINTER(_WNDCLASSEXW)]
    _user32.RegisterClassExW.restype = wintypes.ATOM
    _user32.UnregisterClassW.argtypes = [wintypes.LPCWSTR, wintypes.HINSTANCE]
    _user32.UnregisterClassW.restype = wintypes.BOOL
    _user32.CreateWindowExW.argtypes = [
        wintypes.DWORD, wintypes.LPCWSTR, wintypes.LPCWSTR, wintypes.DWORD,
        ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int,
        wintypes.HWND, wintypes.HMENU, wintypes.HINSTANCE, wintypes.LPVOID,
    ]
    _user32.CreateWindowExW.restype = wintypes.HWND
    _user32.DefWindowProcW.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
    _user32.DefWindowProcW.restype = _LONG_PTR
    _user32.DestroyWindow.argtypes = [wintypes.HWND]
    _user32.DestroyWindow.restype = wintypes.BOOL
    _user32.UpdateLayeredWindow.argtypes = [
        wintypes.HWND, wintypes.HDC, ctypes.POINTER(_POINT), ctypes.POINTER(_SIZE),
        wintypes.HDC, ctypes.POINTER(_POINT), wintypes.DWORD, ctypes.POINTER(_BLENDFUNCTION), wintypes.DWORD,
    ]
    _user32.UpdateLayeredWindow.restype = wintypes.BOOL
    _user32.SetWindowPos.argtypes = [wintypes.HWND, wintypes.HWND, ctypes.c_int, ctypes.c_int,
                                      ctypes.c_int, ctypes.c_int, wintypes.UINT]
    _user32.SetWindowPos.restype = wintypes.BOOL
    _user32.GetSystemMetrics.argtypes = [ctypes.c_int]
    _user32.GetSystemMetrics.restype = ctypes.c_int
    _user32.SetWindowDisplayAffinity.argtypes = [wintypes.HWND, wintypes.DWORD]
    _user32.SetWindowDisplayAffinity.restype = wintypes.BOOL
    _user32.GetForegroundWindow.restype = wintypes.HWND
    _user32.IsWindowVisible.argtypes = [wintypes.HWND]
    _user32.IsWindowVisible.restype = wintypes.BOOL
    _user32.GetWindowLongW.argtypes = [wintypes.HWND, ctypes.c_int]
    _user32.GetWindowLongW.restype = wintypes.LONG
    _user32.PeekMessageW.argtypes = [ctypes.POINTER(_MSG), wintypes.HWND, wintypes.UINT, wintypes.UINT, wintypes.UINT]
    _user32.PeekMessageW.restype = wintypes.BOOL
    _user32.TranslateMessage.argtypes = [ctypes.POINTER(_MSG)]
    _user32.TranslateMessage.restype = wintypes.BOOL
    _user32.DispatchMessageW.argtypes = [ctypes.POINTER(_MSG)]
    _user32.DispatchMessageW.restype = _LONG_PTR
    _gdi32.CreateCompatibleDC.argtypes = [wintypes.HDC]
    _gdi32.CreateCompatibleDC.restype = wintypes.HDC
    _gdi32.CreateDIBSection.argtypes = [wintypes.HDC, ctypes.POINTER(_BITMAPINFO), wintypes.UINT,
                                        ctypes.POINTER(ctypes.c_void_p), wintypes.HANDLE, wintypes.DWORD]
    _gdi32.CreateDIBSection.restype = wintypes.HBITMAP
    _gdi32.SelectObject.argtypes = [wintypes.HDC, wintypes.HGDIOBJ]
    _gdi32.SelectObject.restype = wintypes.HGDIOBJ
    _gdi32.DeleteObject.argtypes = [wintypes.HGDIOBJ]
    _gdi32.DeleteObject.restype = wintypes.BOOL
    _gdi32.DeleteDC.argtypes = [wintypes.HDC]
    _gdi32.DeleteDC.restype = wintypes.BOOL

    class LayeredOverlay:
        """Owns one topmost, click-through, semi-transparent layered window."""

        WS_POPUP = 0x80000000
        WS_VISIBLE = 0x10000000
        WS_EX_LAYERED = 0x00080000
        WS_EX_TOPMOST = 0x00000008
        WS_EX_TRANSPARENT = 0x00000020
        WS_EX_TOOLWINDOW = 0x00000080
        WS_EX_NOACTIVATE = 0x08000000
        WS_EX_DISCLOSURE = WS_EX_LAYERED | WS_EX_TOPMOST | WS_EX_TRANSPARENT | WS_EX_TOOLWINDOW | WS_EX_NOACTIVATE
        WDA_EXCLUDEFROMCAPTURE = 0x00000011
        ULW_ALPHA = 0x00000002
        AC_SRC_OVER = 0
        AC_SRC_ALPHA = 1
        HWND_TOPMOST = -1
        SWP_NOSIZE = 0x0001
        SWP_NOMOVE = 0x0002
        SWP_NOACTIVATE = 0x0010
        SWP_SHOWWINDOW = 0x0040
        SWP_NOOWNERZORDER = 0x0200
        WM_DESTROY = 0x0002
        WM_NCHITTEST = 0x0084
        WM_MOUSEACTIVATE = 0x0021
        WM_NCLBUTTONDOWN = 0x00A1
        HTTRANSPARENT = -1
        MA_NOACTIVATE = 3
        GWL_EXSTYLE = -20

        def __init__(self, state: Any, *, width: int = 1180, height: int = 306,
                     alpha: int = 190, anchor: str = "top-right", margin: int = 24,
                     logger: Callable[[str], None] = print, renderer: Callable[..., Image.Image] | None = None,
                     frame_interval_s: float = 0.05, title: str = "Agent Live Panel",
                     visual_key: Callable[[Any], Any] | None = None):
            if os.name != "nt":
                raise OSError("LayeredOverlay requires Windows")
            if anchor not in ("top-right", "top-left", "bottom-right", "bottom-left"):
                raise ValueError(f"unsupported overlay anchor: {anchor}")
            self.state = state
            self.width, self.height, self.alpha = int(width), int(height), int(alpha)
            self.anchor, self.margin, self.logger = anchor, int(margin), logger
            if renderer is None:
                raise ValueError("LayeredOverlay requires a renderer")
            self.renderer = renderer
            self.visual_key = visual_key
            self.title = str(title)
            # Idle overlays can stay at the historical ~20 Hz poll. Animated
            # consumers (the Agent stream) opt into a higher redraw cadence.
            self.frame_interval_s = max(0.001, min(0.2, float(frame_interval_s)))
            self._stop = threading.Event()
            self._ready = threading.Event()
            self._thread: threading.Thread | None = None
            self.error: str | None = None
            self.hwnd: int | None = None
            self.info: dict[str, Any] = {}
            self._wndproc_ref: Any = None
            self._class_name = f"AgentLivePanelOverlay_{os.getpid()}_{id(self):x}"
            self._hinstance: Any = None
            self._hdc: Any = None
            self._hbmp: Any = None
            self._old_obj: Any = None
            self._bits: Any = None
            # Force the first write to initialize every row, even for an empty frame.
            self._last_bbox: _BBox | None = (0, 0, self.width, self.height)
            self._renders = 0
            self._last_topmost_monotonic = 0.0
            self.z_after_hwnd: int | None = None

        def start(self, timeout_s: float = 3.0) -> bool:
            if self._thread is not None:
                return self._ready.is_set() and self.error is None
            self._thread = threading.Thread(target=self._run, name="agent-live-panel-overlay", daemon=True)
            self._thread.start()
            if not self._ready.wait(max(0.1, float(timeout_s))):
                raise TimeoutError("panel overlay did not become ready")
            if self.error:
                raise RuntimeError(self.error)
            return True

        def close(self, timeout_s: float = 3.0) -> None:
            self._stop.set()
            if self._thread is not None:
                self._thread.join(timeout=max(0.1, float(timeout_s)))

        def set_capture_exclusion(self, enabled: bool) -> bool:
            """Toggle capture exclusion at runtime (used only for opt-in photos).

            Callers must keep it enabled while dxcam is feeding a controller.
            The only built-in photography point is the final stopped card,
            after the capture thread has joined and model input no longer exists.
            """
            if not self.hwnd:
                return False
            value = self.WDA_EXCLUDEFROMCAPTURE if enabled else 0
            ok = bool(_user32.SetWindowDisplayAffinity(self.hwnd, value))
            self.info["capture_exclusion_currently_enabled"] = bool(ok and enabled)
            self.info["photo_exclusion_temporarily_disabled"] = bool(ok and not enabled)
            return ok

        def _screen_rect(self) -> tuple[int, int]:
            return int(_user32.GetSystemMetrics(0)), int(_user32.GetSystemMetrics(1))

        def _position(self) -> tuple[int, int]:
            sw, sh = self._screen_rect()
            m = self.margin
            x = m if self.anchor.endswith("left") else max(0, sw - self.width - m)
            y = m if self.anchor.startswith("top") else max(0, sh - self.height - m)
            return x, y

        def _wndproc(self, hwnd, msg, wparam, lparam):
            if msg == self.WM_NCHITTEST:
                return self.HTTRANSPARENT
            if msg == self.WM_MOUSEACTIVATE:
                return self.MA_NOACTIVATE
            if msg == self.WM_NCLBUTTONDOWN:
                return 0
            return int(_user32.DefWindowProcW(hwnd, msg, wparam, lparam))

        def _create(self) -> None:
            self._hinstance = _kernel32.GetModuleHandleW(None)
            self._wndproc_ref = _WNDPROC(self._wndproc)
            wc = _WNDCLASSEXW()
            wc.cbSize = ctypes.sizeof(_WNDCLASSEXW)
            wc.style = 0x0003
            wc.lpfnWndProc = self._wndproc_ref
            wc.hInstance = self._hinstance
            wc.hCursor = _user32.LoadCursorW(None, ctypes.cast(32512, wintypes.LPCWSTR))
            wc.lpszClassName = self._class_name
            atom = _user32.RegisterClassExW(ctypes.byref(wc))
            if not atom:
                raise OSError(f"RegisterClassExW failed: {ctypes.get_last_error()}")
            x, y = self._position()
            hwnd = _user32.CreateWindowExW(
                self.WS_EX_DISCLOSURE, self._class_name, self.title, self.WS_POPUP | self.WS_VISIBLE,
                x, y, self.width, self.height, None, None, self._hinstance, None,
            )
            if not hwnd:
                err = ctypes.get_last_error()
                _user32.UnregisterClassW(self._class_name, self._hinstance)
                raise OSError(f"CreateWindowExW failed: {err}")
            self.hwnd = int(hwnd)

            # Ask the compositor not to put this overlay into screen captures.
            affinity_ok = bool(_user32.SetWindowDisplayAffinity(hwnd, self.WDA_EXCLUDEFROMCAPTURE))
            affinity_err = 0 if affinity_ok else ctypes.get_last_error()

            self._hdc = _gdi32.CreateCompatibleDC(None)
            bmi = _BITMAPINFO()
            bmi.bmiHeader.biSize = ctypes.sizeof(_BITMAPINFOHEADER)
            bmi.bmiHeader.biWidth = self.width
            bmi.bmiHeader.biHeight = -self.height  # top-down rows
            bmi.bmiHeader.biPlanes = 1
            bmi.bmiHeader.biBitCount = 32
            bmi.bmiHeader.biCompression = 0  # BI_RGB
            self._bits = ctypes.c_void_p()
            self._hbmp = _gdi32.CreateDIBSection(self._hdc, ctypes.byref(bmi), 0, ctypes.byref(self._bits), None, 0)
            if not self._hdc or not self._hbmp or not self._bits.value:
                raise OSError(f"could not allocate layered bitmap: {ctypes.get_last_error()}")
            self._old_obj = _gdi32.SelectObject(self._hdc, self._hbmp)
            self.info = {
                "hwnd": self.hwnd, "width": self.width, "height": self.height, "alpha_0_255": self.alpha,
                "anchor": self.anchor, "exstyle_requested": hex(self.WS_EX_DISCLOSURE),
                "display_affinity_exclude_from_capture_ok": affinity_ok,
                "display_affinity_error": affinity_err,
            }

        def _blit(self, img: Image.Image) -> None:
            blit_started = time.perf_counter()
            self._last_bbox, rows = _write_dib_rows(self._bits, (self.width, self.height), img, self._last_bbox)
            x, y = self._position()
            dst = _POINT(x, y)
            size = _SIZE(self.width, self.height)
            src = _POINT(0, 0)
            blend = _BLENDFUNCTION(self.AC_SRC_OVER, 0, 255, self.AC_SRC_ALPHA)
            self._reassert_topmost()
            ok = _user32.UpdateLayeredWindow(self.hwnd, None, ctypes.byref(dst), ctypes.byref(size),
                                             self._hdc, ctypes.byref(src), 0, ctypes.byref(blend), self.ULW_ALPHA)
            if not ok:
                raise OSError(f"UpdateLayeredWindow failed: {ctypes.get_last_error()}")
            self._renders += 1
            self.info["renders"] = self._renders
            self.info["blit_rows"] = rows
            self.info["blit_bytes"] = rows * self.width * 4
            if rows == self.height:
                self.info["full_blits"] = self.info.get("full_blits", 0) + 1
            self.info["blit_ms"] = round((time.perf_counter() - blit_started) * 1000.0, 3)

        def _reassert_topmost(self) -> None:
            """Keep the overlay above windows without forcing a repaint.

            Reassert at most twice a second. When no pixels change, this is
            called directly from the idle loop so skipping an unchanged frame
            cannot let another topmost window cover the panel.
            """
            now_mono = time.monotonic()
            if now_mono - self._last_topmost_monotonic < 0.5:
                return
            insert_after = int(self.z_after_hwnd) if self.z_after_hwnd else self.HWND_TOPMOST
            _user32.SetWindowPos(self.hwnd, insert_after, 0, 0, 0, 0,
                                 self.SWP_NOSIZE | self.SWP_NOMOVE | self.SWP_NOACTIVATE | self.SWP_NOOWNERZORDER)
            self._last_topmost_monotonic = now_mono

        def _run(self) -> None:
            try:
                self._create()
                self._ready.set()
                none_key = object()
                last_key: Any = none_key
                msg = _MSG()
                while not self._stop.is_set():
                    cycle_started = time.monotonic()
                    card = self.state.snapshot()
                    key = card if self.visual_key is None else self.visual_key(card)
                    if key != last_key:
                        render_started = time.perf_counter()
                        image = self.renderer(card, width=self.width, height=self.height, alpha=self.alpha)
                        self.info["render_ms"] = round((time.perf_counter() - render_started) * 1000.0, 3)
                        self._blit(image)
                        last_key = key
                    else:
                        # No pixel changed: do not repaint or convert the full
                        # RGBA frame again, but keep z-order maintained.
                        self._reassert_topmost()
                    # This window lives on its own thread.  Pump that thread's
                    # message queue so cross-thread queries (class/title/
                    # hit-test) and compositor notifications never block.
                    while _user32.PeekMessageW(ctypes.byref(msg), None, 0, 0, 1):
                        _user32.TranslateMessage(ctypes.byref(msg))
                        _user32.DispatchMessageW(ctypes.byref(msg))
                    # Pace animation to its frame budget instead of adding a
                    # fixed sleep *after* drawing. Adding work + sleep made a
                    # nominal target run at an irregular burst rate and drop
                    # below budget on a slower frame, which looked jittery on
                    # high-refresh displays. Waiting only for the unused part
                    # of this cycle gives a stable cadence; idle views stay
                    # cheap at <=20 polls/second.
                    animating = float(getattr(card, "animation_ms", 0) or 0) > 0
                    period = self.frame_interval_s if animating else max(self.frame_interval_s, 0.05)
                    remaining = period - (time.monotonic() - cycle_started)
                    if remaining > 0:
                        time.sleep(remaining)
            except BaseException as exc:  # noqa: BLE001 - surface failure to main thread
                self.error = f"{type(exc).__name__}: {exc}"
                self.logger(f"[overlay] ERROR {self.error}")
            finally:
                self._ready.set()
                try:
                    if self.hwnd:
                        exstyle = int(_user32.GetWindowLongW(self.hwnd, self.GWL_EXSTYLE))
                        self.info["window_visible_at_close"] = bool(_user32.IsWindowVisible(self.hwnd))
                        self.info["exstyle_actual"] = hex(exstyle & 0xFFFFFFFF)
                        self.info["renders"] = self._renders
                        _user32.DestroyWindow(self.hwnd)
                except Exception:  # noqa: BLE001
                    pass
                try:
                    if self._hdc:
                        if self._old_obj:
                            _gdi32.SelectObject(self._hdc, self._old_obj)
                        if self._hbmp:
                            _gdi32.DeleteObject(self._hbmp)
                        _gdi32.DeleteDC(self._hdc)
                except Exception:  # noqa: BLE001
                    pass
                self.hwnd = None
                if self._hinstance is not None:
                    try:
                        _user32.UnregisterClassW(self._class_name, self._hinstance)
                    except Exception:  # noqa: BLE001
                        pass
else:  # pragma: no cover - importable on non-Windows for docs/tests

    class LayeredOverlay:  # type: ignore[no-redef]
        def __init__(self, *_: Any, **__: Any):
            raise OSError("LayeredOverlay requires Windows")



__all__ = ["LayeredOverlay", "load_font", "fit_text", "rgba_to_premultiplied_bgra"]
