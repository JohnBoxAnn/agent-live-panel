"""CLI lifecycle and publish client for the independent Agent Live Panel service.

Examples:
  python scripts/agent_panel.py start
  python scripts/agent_panel.py status
  python scripts/agent_panel.py publish --source dsh.agent --channel agent.activity --title "正在做" --text "实现续约协议"
  python scripts/agent_panel.py stop
"""
from __future__ import annotations

import argparse
import ctypes
import json
import os
import subprocess
import sys
import time
import urllib.parse
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from agent_live_panel.client import PanelUnavailable, heartbeat_once, publish_once, read_token, request_json
from agent_live_panel.modes import available_modes
from agent_live_panel.service import DEFAULT_PORT, SERVICE_NAME, SERVICE_VERSION, default_home, serve


FROZEN = bool(getattr(sys, "frozen", False))


def _url(args, home: Path) -> str:
    if getattr(args, "url", None):
        return str(args.url).rstrip("/")
    if getattr(args, "cmd", None) in ("start", "serve") and getattr(args, "port", None) is not None:
        return f"http://127.0.0.1:{int(args.port)}"
    info = home / "service.json"
    if info.exists():
        try:
            return f"http://127.0.0.1:{int(json.loads(info.read_text(encoding='utf-8'))['port'])}"
        except Exception:  # noqa: BLE001
            pass
    return f"http://127.0.0.1:{DEFAULT_PORT}"


def _health(url: str) -> dict | None:
    try:
        return request_json(url, "", "GET", "/health", timeout=0.7, auth=False)
    except Exception:  # noqa: BLE001
        return None


def _pythonw() -> str:
    # A venv's Scripts/pythonw.exe is a console-subsystem redirector which
    # spawns base python.exe WITH a console window.  Launch the base GUI
    # pythonw.exe directly and add the venv site-packages in our bootstrap,
    # so neither service nor renderer ever creates a console.
    base = getattr(sys, "_base_executable", sys.executable)
    candidate = Path(base).with_name("pythonw.exe")
    if candidate.exists():
        return str(candidate)
    raise RuntimeError(f"base GUI pythonw.exe not found beside {base}")


def _pythonw_command(script: str, args: list[str]) -> list[str]:
    """Direct GUI-subsystem Python + venv site bootstrap; no redirector child."""
    venv_site = str(Path(sys.prefix) / "Lib" / "site-packages")
    bootstrap = (
        "import runpy,sys,site;"
        "venv=sys.argv[1];script=sys.argv[2];sys.argv=[script]+sys.argv[3:];"
        "site.addsitedir(venv);runpy.run_path(script,run_name='__main__')"
    )
    return [_pythonw(), "-c", bootstrap, venv_site, script, *args]


def _child_env() -> dict[str, str] | None:
    """Give detached frozen children a fresh onefile extraction.

    PyInstaller normally treats a re-launched sys.executable as a worker
    sharing the parent's temporary directory. The long-lived service and
    renderer must outlive this short-lived launcher, so each needs its own
    top-level extraction and cleanup lifecycle.
    """
    if not FROZEN:
        return None
    env = os.environ.copy()
    env["PYINSTALLER_RESET_ENVIRONMENT"] = "1"
    return env


def _pid_alive(pid: int) -> bool:
    if os.name == "nt":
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
    try:
        os.kill(int(pid), 0)
        return True
    except OSError:
        return False


def _launch_renderer(home: Path, url: str, *, reset_ui: bool = False) -> dict:
    pidfile = home / "renderer.pid"
    if pidfile.exists():
        try:
            old = int(pidfile.read_text(encoding="utf-8").strip())
            if _pid_alive(old):
                return {"launched": False, "already_running": True, "renderer_pid": old}
            pidfile.unlink()
        except Exception:  # noqa: BLE001
            try:
                pidfile.unlink()
            except OSError:
                pass
    log = open(home / "renderer.log", "ab", buffering=0)
    overlay_args = ["--home", str(home), "--url", url]
    if reset_ui:
        overlay_args.append("--reset-ui")
    if FROZEN:
        cmd = [sys.executable, "overlay", *overlay_args]
    else:
        cmd = _pythonw_command(str(ROOT / "scripts" / "agent_panel_overlay.py"), overlay_args)
    kwargs = {"stdin": subprocess.DEVNULL, "stdout": log, "stderr": log, "close_fds": True,
              "env": _child_env()}
    if os.name == "nt":
        kwargs["creationflags"] = 0x00000008 | 0x00000200 | 0x08000000
    else:
        kwargs["start_new_session"] = True
    proc = subprocess.Popen(cmd, **kwargs)
    log.close()
    deadline = time.time() + (15.0 if FROZEN else 5.0)
    while time.time() < deadline:
        if pidfile.exists():
            try:
                pid = int(pidfile.read_text(encoding="utf-8").strip())
                launcher = {"executable": sys.executable} if FROZEN else {"pythonw": _pythonw()}
                return {"launched": True, "renderer_pid": pid, **launcher}
            except Exception:  # noqa: BLE001
                pass
        time.sleep(0.08)
    return {"launched": False, "launcher_pid": proc.pid, "note": "renderer pid file not observed; see renderer.log"}


def main(argv=None) -> int:
    raw_argv = list(sys.argv[1:] if argv is None else argv)
    # `overlay` is an internal frozen-mode command: dispatch before argparse so
    # the renderer keeps its dedicated options and can also run from source.
    if raw_argv and raw_argv[0] == "overlay":
        from scripts.agent_panel_overlay import main as overlay_main
        return overlay_main(raw_argv[1:])
    if FROZEN and not raw_argv:
        raw_argv = ["start"]
    ap = argparse.ArgumentParser(description="Independent protocol-driven multi-source Agent Live Panel")
    ap.add_argument("--home", default=None, help="state directory (default AGENT_PANEL_HOME or LOCALAPPDATA/AgentPanel)")
    ap.add_argument("--url", default=None)
    ap.add_argument("--version", action="version", version=f"%(prog)s {SERVICE_VERSION}")
    sub = ap.add_subparsers(dest="cmd", required=True)
    for name in ("start", "serve", "status", "stop", "snapshot", "wait"):
        p = sub.add_parser(name)
        if name in ("start", "serve"):
            # None means "derive from --url/service.json, otherwise default";
            # this lets an explicit --port replace stale discovery state.
            p.add_argument("--port", type=int, default=None)
            p.add_argument("--host", default="127.0.0.1")
        if name == "start":
            p.add_argument("--no-overlay", action="store_true", help="headless service only; do not launch tray/panel")
            p.add_argument("--reset-ui", action="store_true", help="reset collapsed/docked/position UI shell state")
        if name == "wait":
            p.add_argument("--timeout", type=float, default=8.0)
        if name == "snapshot":
            p.add_argument("--agent-id", default=None, help="only this identity; requires a service that confirms the filter")
    pe = sub.add_parser("events", help="incrementally list durable public events")
    pe.add_argument("--since-seq", type=int, default=0)
    pe.add_argument("--limit", type=int, default=500)
    pe.add_argument("--agent-id", default=None)
    ph = sub.add_parser("heartbeat", help="ephemeral per-identity online presence")
    ph.add_argument("--source", required=True)
    ph.add_argument("--state", choices=["running", "idle"], default="running")
    ph.add_argument("--agent-id", default=None)
    ph.add_argument("--agent-name", default=None)
    ph.add_argument("--parent-agent-id", default=None)
    pm = sub.add_parser("mode", help="request/release/list presentation mode leases")
    pm.add_argument("--action", choices=["request", "release", "status"], default="status")
    pm.add_argument("--mode", choices=available_modes())
    pm.add_argument("--requester", default="agent_panel_cli")
    pm.add_argument("--ttl-ms", type=int, default=60000)
    pm.add_argument("--lease-id", default=None)
    p = sub.add_parser("publish")
    p.add_argument("--source", required=True)
    p.add_argument("--channel", required=True)
    p.add_argument("--title", default="")
    p.add_argument("--text", required=True)
    p.add_argument("--kind", default="state", choices=["state", "event", "message"])
    p.add_argument("--slot", default="main")
    p.add_argument("--priority", default="normal")
    p.add_argument("--ttl-ms", type=int, default=None)
    p.add_argument("--data-json", default="{}")
    p.add_argument("--correlation-id", default=None)
    p.add_argument("--agent-id", default=None)
    p.add_argument("--agent-name", default=None)
    p.add_argument("--parent-agent-id", default=None)
    args = ap.parse_args(raw_argv)
    home = Path(args.home) if args.home else default_home()
    url = _url(args, home)
    if args.cmd in ("start", "serve") and args.port is None:
        # `serve` keeps its historical standalone default. `start` follows its
        # explicit --url / durable service.json port so spawned and polled
        # endpoints cannot diverge.
        args.port = ((urllib.parse.urlsplit(url).port or DEFAULT_PORT)
                     if args.cmd == "start" else DEFAULT_PORT)
    if args.cmd == "serve":
        return serve(home, host=args.host, port=args.port)
    if args.cmd == "start":
        existing = _health(url)
        if existing and existing.get("service") == SERVICE_NAME:
            renderer = {"launched": False, "skipped": True} if args.no_overlay else _launch_renderer(home, url, reset_ui=args.reset_ui)
            print(json.dumps({"ok": True, "already_running": True, **existing, "renderer": renderer}, ensure_ascii=False))
            return 0
        home.mkdir(parents=True, exist_ok=True)
        log = open(home / "service.log", "ab", buffering=0)
        if FROZEN:
            cmd = [sys.executable, "--home", str(home), "serve", "--port", str(args.port)]
        else:
            cmd = _pythonw_command(str(Path(__file__).resolve()),
                                   ["--home", str(home), "serve", "--port", str(args.port)])
        kwargs = {"stdin": subprocess.DEVNULL, "stdout": log, "stderr": log, "close_fds": True,
                  "env": _child_env()}
        if os.name == "nt":
            kwargs["creationflags"] = 0x00000008 | 0x00000200 | 0x08000000  # DETACHED|NEW_PROCESS_GROUP|NO_WINDOW
        else:
            kwargs["start_new_session"] = True
        proc = subprocess.Popen(cmd, **kwargs)
        log.close()
        deadline = time.time() + 8.0
        while time.time() < deadline:
            info = _health(url)
            if info and info.get("service") == SERVICE_NAME:
                renderer = {"launched": False, "skipped": True} if args.no_overlay else _launch_renderer(home, url, reset_ui=args.reset_ui)
                print(json.dumps({"ok": True, "already_running": False, **info, "renderer": renderer}, ensure_ascii=False))
                return 0
            time.sleep(0.08)
        print(json.dumps({"ok": False, "error": "service did not become healthy", "launcher_pid": proc.pid}, ensure_ascii=False))
        return 1
    if args.cmd == "status":
        info = _health(url)
        print(json.dumps(info or {"status": "stopped", "url": url}, ensure_ascii=False, indent=1))
        return 0 if info else 1
    if args.cmd == "wait":
        deadline = time.time() + args.timeout
        while time.time() < deadline:
            info = _health(url)
            if info:
                print(json.dumps(info, ensure_ascii=False))
                return 0
            time.sleep(0.1)
        return 1
    if args.cmd == "stop":
        try:
            try:
                (home / "renderer.stop").write_text("stop", encoding="utf-8")
            except OSError:
                pass
            info = request_json(url, read_token(home), "POST", "/api/v1/shutdown", {}, timeout=2.0)
            print(json.dumps({"ok": True, "stopping": url}, ensure_ascii=False))
            return 0
        except PanelUnavailable as exc:
            # A stopped local service can present as either a refused connection
            # or a short connect timeout on Windows. Only call it already
            # stopped when the unauthenticated health probe also fails and this
            # state home is not pointing at a live service process.
            reachable_probe_failed = False
            if exc.status is None and exc.reason in {"connection_refused", "timeout", "unavailable"}:
                alive = False
                try:
                    recorded = int((home / "service.pid").read_text(encoding="utf-8").strip())
                    alive = recorded > 0 and _pid_alive(recorded)
                except (OSError, ValueError):
                    pass
                reachable_probe_failed = _health(url) is None and not alive
            if reachable_probe_failed:
                print(json.dumps({"ok": True, "already_stopped": True, "detail": str(exc)}, ensure_ascii=False))
                return 0
            print(json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False), file=sys.stderr)
            return 2
    try:
        token = read_token(home)
        if args.cmd == "publish":
            data = json.loads(args.data_json)
            out = publish_once(url, token, source=args.source, channel=args.channel, title=args.title,
                               text=args.text, kind=args.kind, slot=args.slot, data=data, ttl_ms=args.ttl_ms,
                               priority=args.priority, correlation_id=args.correlation_id,
                               agent_id=args.agent_id, agent_name=args.agent_name,
                               parent_agent_id=args.parent_agent_id)
            print(json.dumps(out, ensure_ascii=False))
            return 0
        if args.cmd == "snapshot":
            path = "/api/v1/snapshot"
            if args.agent_id is not None:
                path += "?" + urllib.parse.urlencode({"agent_id": args.agent_id})
            out = request_json(url, token, "GET", path, timeout=2.0)
            if args.agent_id is not None and (not isinstance(out, dict) or out.get("agent_id") != args.agent_id):
                raise PanelUnavailable("panel did not confirm the agent_id filter; this service does not support identity snapshots")
            print(json.dumps(out, ensure_ascii=False, indent=1))
            return 0
        if args.cmd == "events":
            query = {"since_seq": args.since_seq, "limit": args.limit}
            if args.agent_id is not None:
                query["agent_id"] = args.agent_id
            out = request_json(url, token, "GET", "/api/v1/events?" + urllib.parse.urlencode(query), timeout=2.0)
            if args.agent_id is not None and (not isinstance(out, dict) or out.get("agent_id") != args.agent_id):
                raise PanelUnavailable("panel did not confirm the agent_id filter; this service does not support identity events")
            print(json.dumps(out, ensure_ascii=False))
            return 0
        if args.cmd == "heartbeat":
            out = heartbeat_once(url, token, source=args.source, state=args.state, agent_id=args.agent_id,
                                 agent_name=args.agent_name, parent_agent_id=args.parent_agent_id)
            print(json.dumps(out, ensure_ascii=False))
            return 0
        if args.cmd == "mode":
            if args.action == "request":
                if not args.mode:
                    raise ValueError("mode --action request requires --mode")
                out = request_json(url, token, "POST", "/api/v1/mode/request",
                                   {"mode": args.mode, "requester": args.requester, "ttl_ms": args.ttl_ms})
            elif args.action == "release":
                payload = {"lease_id": args.lease_id} if args.lease_id else {"requester": args.requester}
                out = request_json(url, token, "POST", "/api/v1/mode/release", payload)
            else:
                out = request_json(url, token, "GET", "/api/v1/mode")
            print(json.dumps(out, ensure_ascii=False, indent=1))
            return 0
    except (PanelUnavailable, ValueError, OSError) as exc:
        print(json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False), file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
