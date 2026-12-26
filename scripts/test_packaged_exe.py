"""End-to-end acceptance for the built single-file Windows executable.

The executable is copied to a temporary directory and run with a temporary
state directory, a free loopback port and Python discovery variables removed.
This verifies that it does not rely on the project checkout or virtualenv.
The test never touches the user's normal AgentPanel state or default port.
"""
from __future__ import annotations

import argparse
import ctypes
import hashlib
import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path


ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from agent_live_panel.service import SERVICE_NAME, SERVICE_VERSION  # noqa: E402


CREATE_NO_WINDOW = 0x08000000


class SmokeFailure(RuntimeError):
    pass


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.OpenProcess.argtypes = [ctypes.c_uint32, ctypes.c_int, ctypes.c_uint32]
    kernel.OpenProcess.restype = ctypes.c_void_p
    kernel.GetExitCodeProcess.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.c_uint32)]
    kernel.GetExitCodeProcess.restype = ctypes.c_int
    kernel.CloseHandle.argtypes = [ctypes.c_void_p]
    handle = kernel.OpenProcess(0x1000, 0, int(pid))
    if not handle:
        return False
    try:
        code = ctypes.c_uint32()
        return bool(kernel.GetExitCodeProcess(handle, ctypes.byref(code))) and code.value == 259
    finally:
        kernel.CloseHandle(handle)


def _wait_for(predicate, *, timeout: float, interval: float = 0.15, label: str = "condition"):
    deadline = time.monotonic() + timeout
    last = None
    while time.monotonic() < deadline:
        last = predicate()
        if last:
            return last
        time.sleep(interval)
    raise SmokeFailure(f"timed out after {timeout}s waiting for {label}; last={last!r}")


def _http_json(url: str, path: str, *, token: str | None = None, method: str = "GET",
               payload: dict | None = None, timeout: float = 1.5):
    headers = {"Accept": "application/json"}
    data = None
    if token:
        headers["Authorization"] = "Bearer " + token
    if payload is not None:
        headers["Content-Type"] = "application/json"
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    request = urllib.request.Request(url + path, data=data, headers=headers, method=method)
    with urllib.request.urlopen(request, timeout=timeout) as response:
        return json.loads(response.read().decode("utf-8"))


def _health(url: str) -> dict | None:
    try:
        value = _http_json(url, "/health", timeout=0.7)
        return value if isinstance(value, dict) else None
    except (OSError, ValueError, urllib.error.URLError):
        return None


def _kill_owned(pid: int) -> None:
    if pid > 0 and _pid_alive(pid):
        subprocess.run(
            ["taskkill", "/PID", str(pid), "/T", "/F"],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=False,
            creationflags=CREATE_NO_WINDOW,
        )


def _read_json(path: Path) -> dict | None:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
        return value if isinstance(value, dict) else None
    except (OSError, ValueError):
        return None


def _console_window_titles(pids: set[int]) -> list[str]:
    """Return visible console-window titles owned by any of the given PIDs."""
    if os.name != "nt":
        return []
    user32 = ctypes.WinDLL("user32", use_last_error=True)
    titles: list[str] = []
    WNDENUMPROC = ctypes.WINFUNCTYPE(ctypes.c_bool, ctypes.c_void_p, ctypes.c_void_p)
    user32.EnumWindows.argtypes = [WNDENUMPROC, ctypes.c_void_p]
    user32.EnumWindows.restype = ctypes.c_bool
    user32.IsWindowVisible.argtypes = [ctypes.c_void_p]
    user32.IsWindowVisible.restype = ctypes.c_bool
    user32.GetWindowThreadProcessId.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.c_uint32)]
    user32.GetWindowThreadProcessId.restype = ctypes.c_uint32
    user32.GetClassNameW.argtypes = [ctypes.c_void_p, ctypes.c_wchar_p, ctypes.c_int]
    user32.GetClassNameW.restype = ctypes.c_int

    @WNDENUMPROC
    def callback(hwnd, _lparam):
        if not user32.IsWindowVisible(hwnd):
            return True
        pid = ctypes.c_uint32()
        user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
        if pid.value in pids:
            cls = ctypes.create_unicode_buffer(128)
            user32.GetClassNameW(hwnd, cls, 128)
            if cls.value == "ConsoleWindowClass":
                titles.append(cls.value)
        return True

    user32.EnumWindows(callback, None)
    return titles


def run(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--exe", type=Path, default=ROOT / "dist" / "agent-live-panel.exe")
    parser.add_argument("--output", type=Path,
                        default=ROOT / "results" / "agent_panel" / "exe_packaging_acceptance.json")
    parser.add_argument("--keep-temp", action="store_true")
    args = parser.parse_args(argv)
    source_exe = args.exe.resolve()
    if not source_exe.is_file():
        raise SystemExit(f"EXE not found: {source_exe}")
    if os.name != "nt":
        raise SystemExit("the frozen GUI acceptance requires Windows")

    temp_root = Path(tempfile.mkdtemp(prefix="agent-live-panel-exe-smoke-"))
    exe = temp_root / "agent-live-panel.exe"
    shutil.copy2(source_exe, exe)
    home = temp_root / "state"
    home.mkdir()
    port = _free_port()
    url = f"http://127.0.0.1:{port}"
    token = ""
    service_pid = 0
    renderer_pid = 0
    serve_proc: subprocess.Popen | None = None
    evidence: dict = {
        "ok": False,
        "checked_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "artifact": {
            "path": str(source_exe.relative_to(ROOT)).replace("\\", "/"),
            "bytes": source_exe.stat().st_size,
            "sha256": _sha256(source_exe),
            "version": SERVICE_VERSION,
        },
        "isolation": {
            "copied_to_temp_directory": True,
            "cwd_is_temp_directory": True,
            "state_directory_is_temp": True,
            "pythonpath_and_virtualenv_removed": True,
            "path_limited_to_windows_system_dirs": True,
            "loopback_port": port,
        },
        "checks": {},
    }

    env = os.environ.copy()
    for key in ("PYTHONPATH", "PYTHONHOME", "PYTHONSTARTUP", "VIRTUAL_ENV", "CONDA_PREFIX",
                "PYINSTALLER_RESET_ENVIRONMENT", "PYTHONUSERBASE"):
        env.pop(key, None)
    system_root = env.get("SystemRoot", r"C:\Windows")
    env["PATH"] = os.pathsep.join([str(Path(system_root) / "System32"), system_root])
    env["AGENT_PANEL_HOME"] = str(home)
    env["PYTHONUTF8"] = "1"
    env["PYTHONIOENCODING"] = "utf-8"

    def run_exe(extra: list[str], *, timeout: float = 45.0) -> tuple[int, str, str]:
        completed = subprocess.run(
            [str(exe), *extra], cwd=temp_root, env=env, capture_output=True, text=True,
            encoding="utf-8", errors="replace", timeout=timeout, creationflags=CREATE_NO_WINDOW,
        )
        return completed.returncode, completed.stdout, completed.stderr

    def run_json(extra: list[str], *, timeout: float = 45.0) -> dict:
        rc, out, err = run_exe(extra, timeout=timeout)
        if rc != 0:
            raise SmokeFailure(f"EXE command failed rc={rc}: {extra!r}\nstdout={out}\nstderr={err}")
        try:
            return json.loads(out)
        except json.JSONDecodeError as exc:
            raise SmokeFailure(f"EXE command did not print JSON: {extra!r}\nstdout={out}\nstderr={err}") from exc

    def start_serve(log_name: str) -> subprocess.Popen:
        log_path = temp_root / log_name
        handle = log_path.open("ab")
        proc = subprocess.Popen(
            [str(exe), "--home", str(home), "serve", "--port", str(port)],
            cwd=temp_root, env=env, stdin=subprocess.DEVNULL, stdout=handle, stderr=subprocess.STDOUT,
            creationflags=CREATE_NO_WINDOW,
        )
        handle.close()
        return proc

    def stop_foreground(proc: subprocess.Popen) -> dict:
        run_json(["--home", str(home), "--url", url, "stop"])
        proc.wait(timeout=20)
        return {"exit_code": proc.returncode}

    try:
        # 1. Basic frozen entry point and embedded version metadata.
        rc, out, err = run_exe(["--version"])
        if rc != 0 or SERVICE_VERSION not in out:
            raise SmokeFailure(f"--version failed: rc={rc}, out={out!r}, err={err!r}")
        evidence["checks"]["version"] = {"exit_code": rc, "stdout": out.strip()}

        # 2. Foreground `serve` with no Python environment available.
        serve_proc = start_serve("serve-phase1.log")
        health = _wait_for(lambda: _health(url), timeout=30.0, label="foreground service /health")
        if health.get("service") != SERVICE_NAME or health.get("version") != SERVICE_VERSION:
            raise SmokeFailure(f"unexpected health payload: {health!r}")
        if health.get("protocol") != "agent_panel.v1":
            raise SmokeFailure(f"unexpected protocol: {health.get('protocol')!r}")
        service_pid = int(health["pid"])
        token_path = home / "write_token.txt"
        if not token_path.exists():
            raise SmokeFailure("service did not create its loopback bearer token")
        token = token_path.read_text(encoding="utf-8").strip()
        evidence["checks"]["serve_foreground"] = {
            "health": health,
            "token_file_created": True,
            "database_created": (home / "panel.sqlite3").exists(),
            "console_windows_visible": _console_window_titles({service_pid}),
        }
        if evidence["checks"]["serve_foreground"]["console_windows_visible"]:
            raise SmokeFailure("foreground service unexpectedly created a visible console window")

        # 3. Packaged CLI publish and reads with explicit identity echo checks.
        text = "Published by the single-file EXE smoke test."
        published = run_json([
            "--home", str(home), "--url", url, "publish",
            "--source", "exe.smoke", "--channel", "agent.activity", "--title", "EXE smoke",
            "--text", text, "--agent-id", "exe.smoke.A", "--agent-name", "EXE Smoke",
            "--data-json", '{"origin":"explicit_report"}',
        ])
        event = published.get("event") or {}
        if not published.get("ok") or event.get("agent_id") != "exe.smoke.A" or event.get("text") != text:
            raise SmokeFailure(f"published event did not round-trip: {published!r}")
        # Seed a second Agent channel so the renderer can persist its local
        # channel selection; later we prove a new live message appears there.
        second = run_json([
            "--home", str(home), "--url", url, "publish",
            "--source", "exe.smoke", "--channel", "agent.activity", "--title", "EXE renderer seed",
            "--text", "Pre-existing state for the renderer channel.", "--agent-id", "exe.smoke.B",
            "--agent-name", "EXE Renderer",
            "--data-json", '{"origin":"explicit_report"}',
        ])
        if not second.get("ok") or (second.get("event") or {}).get("agent_id") != "exe.smoke.B":
            raise SmokeFailure(f"second Agent state did not publish: {second!r}")
        snap = run_json(["--home", str(home), "--url", url, "snapshot", "--agent-id", "exe.smoke.A"])
        if snap.get("agent_id") != "exe.smoke.A" or not any(x.get("text") == text for x in snap.get("states", [])):
            raise SmokeFailure(f"snapshot did not contain the published event: {snap!r}")
        events = run_json(["--home", str(home), "--url", url, "events", "--agent-id", "exe.smoke.A"])
        if events.get("agent_id") != "exe.smoke.A" or not any(x.get("seq") == event.get("seq") for x in events.get("events", [])):
            raise SmokeFailure(f"events did not contain the published event: {events!r}")
        mode = run_json([
            "--home", str(home), "--url", url, "mode", "--action", "request",
            "--mode", "concise", "--requester", "exe.smoke", "--ttl-ms", "60000",
        ])
        if not mode.get("ok") or mode.get("active_mode") != "concise":
            raise SmokeFailure(f"mode request failed: {mode!r}")
        released = run_json([
            "--home", str(home), "--url", url, "mode", "--action", "release", "--requester", "exe.smoke",
        ])
        if not released.get("ok") or released.get("active_mode") != "agent":
            raise SmokeFailure(f"mode release failed: {released!r}")
        evidence["checks"]["packaged_cli"] = {
            "publish": {"ok": True, "seq": event.get("seq"), "agent_id": event.get("agent_id")},
            "renderer_channel_seed": {"ok": True, "agent_id": "exe.smoke.B"},
            "snapshot": {"filter_confirmed": True, "contains_event": True},
            "events": {"filter_confirmed": True, "contains_event": True},
            "mode_round_trip": {"requested": "concise", "restored": "agent"},
        }
        before_stop_events = _health(url)["events"]
        stop_result = stop_foreground(serve_proc)
        serve_proc = None
        _wait_for(lambda: not _pid_alive(service_pid), timeout=15.0, label="foreground service shutdown")
        evidence["checks"]["serve_foreground"]["stop"] = stop_result

        # 4. Restart on the same state proves durable storage and token reuse.
        token_before = token
        serve_proc = start_serve("serve-phase2.log")
        health2 = _wait_for(lambda: _health(url), timeout=30.0, label="restarted foreground service")
        service_pid = int(health2["pid"])
        if health2.get("events", 0) < before_stop_events:
            raise SmokeFailure(f"event history was lost across restart: {health2!r}")
        if token_path.read_text(encoding="utf-8").strip() != token_before:
            raise SmokeFailure("write token changed across restart")
        snap2 = run_json(["--home", str(home), "--url", url, "snapshot", "--agent-id", "exe.smoke.A"])
        if not any(x.get("text") == text for x in snap2.get("states", [])):
            raise SmokeFailure("published state did not survive service restart")
        evidence["checks"]["restart_persistence"] = {
            "events_after_restart": health2.get("events"),
            "token_preserved": True,
            "state_preserved": True,
        }
        stop_result = stop_foreground(serve_proc)
        serve_proc = None
        _wait_for(lambda: not _pid_alive(service_pid), timeout=15.0, label="second foreground shutdown")

        # 5. Detached `start --no-overlay`: launcher exits, service survives.
        started = run_json([
            "--home", str(home), "start", "--port", str(port), "--no-overlay",
        ])
        if not started.get("ok") or started.get("renderer", {}).get("skipped") is not True:
            raise SmokeFailure(f"detached no-overlay start failed: {started!r}")
        health3 = _wait_for(lambda: _health(url), timeout=15.0, label="detached service")
        service_pid = int(health3["pid"])
        time.sleep(1.0)  # launcher has exited by now; service must remain alive
        if not _pid_alive(service_pid) or _health(url) is None:
            raise SmokeFailure("detached service did not outlive its launcher")
        if _console_window_titles({service_pid}):
            raise SmokeFailure("detached service has a visible console window")
        status = run_json(["--home", str(home), "--url", url, "status"])
        if status.get("version") != SERVICE_VERSION or status.get("pid") != service_pid:
            raise SmokeFailure(f"packaged status mismatch: {status!r}")
        evidence["checks"]["detached_start_no_overlay"] = {
            "launcher_exited": True,
            "service_pid": service_pid,
            "service_survived_launcher": True,
            "visible_console_windows": 0,
            "packaged_status_ok": True,
        }
        stop_detached = run_json(["--home", str(home), "--url", url, "stop"])
        _wait_for(lambda: not _pid_alive(service_pid), timeout=15.0, label="detached service shutdown")
        evidence["checks"]["detached_start_no_overlay"]["stop"] = stop_detached

        # 6. Full `start`: detached service plus the real Windows tray/renderer.
        # Seed a temporary location away from the user's resident panel.
        (home / "renderer_ui.json").write_text(json.dumps({
            "x": 16, "y": 120, "restore_x": 16, "restore_y": 120, "collapsed": False,
            "docked_edge": None, "control_side": "right", "ui_revision": 0,
            "agent_channel": "exe.smoke.B",
        }), encoding="utf-8")
        start_full = run_json([
            "--home", str(home), "start",
        ], timeout=60.0)
        renderer_info = start_full.get("renderer") or {}
        if not start_full.get("ok") or not renderer_info.get("launched"):
            log_path = home / "renderer.log"
            log_text = log_path.read_text(encoding="utf-8", errors="replace") if log_path.exists() else "(missing)"
            raise SmokeFailure(f"full start did not launch renderer: {start_full!r}\nrenderer.log={log_text}")
        renderer_pid = int(renderer_info["renderer_pid"])
        health4 = _wait_for(lambda: _health(url), timeout=15.0, label="full-start service")
        service_pid = int(health4["pid"])
        _wait_for(lambda: _pid_alive(renderer_pid), timeout=15.0, label="renderer process")
        runtime_path = home / "renderer_runtime.json"
        runtime = _wait_for(
            lambda: (lambda value: value if value and value.get("feed_hwnd") and value.get("control_hwnd") else None)(_read_json(runtime_path)),
            timeout=25.0, label="renderer_runtime window handles",
        )
        log_path = home / "renderer.log"
        log_text = _wait_for(
            lambda: (lambda value: value if "renderer ready" in value and "control ready" in value and '"ok": true' in value else None)(
                log_path.read_text(encoding="utf-8", errors="replace") if log_path.exists() else ""),
            timeout=20.0, label="renderer readiness and tray log",
        )
        # Exercise the live data path: publish, then observe it in the renderer.
        before_live = _read_json(runtime_path) or {}
        before_count = int(before_live.get("message_count", 0))
        live_text = "Renderer received this message from the packaged service."
        live = run_json([
            "--home", str(home), "--url", url, "publish", "--source", "exe.smoke",
            "--channel", "agent.activity", "--slot", "renderer-smoke", "--title", "EXE renderer smoke",
            "--text", live_text, "--agent-id", "exe.smoke.B", "--agent-name", "EXE Renderer",
            "--data-json", '{"origin":"explicit_report"}',
        ])
        if not live.get("ok"):
            raise SmokeFailure(f"live publish failed: {live!r}")
        rendered = _wait_for(
            lambda: (lambda value: value if value and int(value.get("message_count", 0)) > before_count and value.get("last_error") is None else None)(_read_json(runtime_path)),
            timeout=15.0, label="renderer displaying a live message",
        )
        if not _pid_alive(renderer_pid) or _health(url) is None:
            raise SmokeFailure("renderer or service exited during live display")
        if _console_window_titles({renderer_pid, service_pid}):
            raise SmokeFailure("detached renderer or service has a visible console window")
        evidence["checks"]["detached_start_full_panel"] = {
            "service_pid": service_pid,
            "renderer_pid": renderer_pid,
            "renderer_launch": renderer_info,
            "service_health_ok": True,
            "renderer_log_ready": True,
            "tray_started": True,
            "feed_hwnd": runtime.get("feed_hwnd"),
            "control_hwnd": runtime.get("control_hwnd"),
            "live_message_count": rendered.get("message_count"),
            "live_last_error": rendered.get("last_error"),
            "visible_console_windows": 0,
        }
        stop_full = run_json(["--home", str(home), "--url", url, "stop"])
        _wait_for(lambda: not _pid_alive(renderer_pid), timeout=20.0, label="renderer shutdown")
        _wait_for(lambda: not _pid_alive(service_pid), timeout=20.0, label="full-start service shutdown")
        if _health(url) is not None:
            raise SmokeFailure("health endpoint still responding after stop")
        evidence["checks"]["detached_start_full_panel"]["stop"] = stop_full
        evidence["checks"]["detached_start_full_panel"]["renderer_and_service_stopped"] = True

        evidence["ok"] = True
        evidence["checks"]["cleanup"] = {"remaining_owned_processes": 0}
    except Exception as exc:
        evidence["error"] = f"{type(exc).__name__}: {exc}"
        for log_name in ("serve-phase1.log", "serve-phase2.log"):
            path = temp_root / log_name
            if path.exists():
                evidence.setdefault("logs", {})[log_name] = path.read_text(encoding="utf-8", errors="replace")[-4000:]
        for log_name in ("service.log", "renderer.log"):
            path = home / log_name
            if path.exists():
                evidence.setdefault("logs", {})[log_name] = path.read_text(encoding="utf-8", errors="replace")[-8000:]
        runtime_path = home / "renderer_runtime.json"
        if runtime_path.exists():
            evidence.setdefault("logs", {})["renderer_runtime.json"] = runtime_path.read_text(
                encoding="utf-8", errors="replace"
            )[-4000:]
        raise
    finally:
        # Stop only processes whose PIDs were observed in this test's own home.
        try:
            if serve_proc is not None and serve_proc.poll() is None:
                serve_proc.kill()
        except OSError:
            pass
        for state_file in ("renderer.pid", "service.pid"):
            # PIDs in *.pid files are plain integers, not JSON objects.
            try:
                pid = int((home / state_file).read_text(encoding="utf-8").strip())
            except (OSError, ValueError):
                continue
            _kill_owned(pid)
        for pid in (renderer_pid, service_pid):
            _kill_owned(pid)
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(json.dumps(evidence, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        if not args.keep_temp:
            # A just-terminated onefile bootloader can retain its executable
            # lock for a short moment; retry cleanup instead of leaving debris.
            for _attempt in range(40):
                shutil.rmtree(temp_root, ignore_errors=True)
                if not temp_root.exists():
                    break
                time.sleep(0.25)
        else:
            print(f"kept temp directory: {temp_root}", file=sys.stderr)
    print(json.dumps(evidence, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(run())
