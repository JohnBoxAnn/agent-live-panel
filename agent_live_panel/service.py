"""Independent loopback HTTP/SSE service for the shared Agent Live Panel."""
from __future__ import annotations

import hmac
import json
import os
import re
import secrets
import signal
import socket
import sqlite3
import sys
import threading
import time
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

from .protocol import (
    LEGACY_AGENT_ID, PROTOCOL, PanelConflictError, PanelProtocolError,
    normalize_agent_identity, validate_agent_filter, validate_event,
)
from .modes import available_modes
from .store import PanelStore

SERVICE_NAME = "agent-live-panel"
SERVICE_VERSION = "0.1.0"
DEFAULT_PORT = 32178
DEFAULT_MODE = "agent"
PRESENCE_TTL_MS = 5000


class _PresenceMap(dict):
    """Presence keyed by (agent_id, source), with legacy source-only access.

    Pre-identity code (and existing tests) read ``runtime._presence[source]``;
    that spelling addresses the reserved legacy bucket. All service writes use
    explicit (agent_id, source) tuples.
    """

    @staticmethod
    def _key(key):
        if isinstance(key, str):
            return (LEGACY_AGENT_ID, key)
        return key

    def __getitem__(self, key):
        return super().__getitem__(self._key(key))

    def __setitem__(self, key, value):
        super().__setitem__(self._key(key), value)

    def __delitem__(self, key):
        super().__delitem__(self._key(key))

    def __contains__(self, key):
        return super().__contains__(self._key(key))

    def get(self, key, default=None):
        return super().get(self._key(key), default)

    def pop(self, key, *args):
        return super().pop(self._key(key), *args)

    def setdefault(self, key, default=None):
        return super().setdefault(self._key(key), default)


def default_home() -> Path:
    override = os.environ.get("AGENT_PANEL_HOME")
    if override:
        return Path(override)
    base = os.environ.get("LOCALAPPDATA") or str(Path.home())
    return Path(base) / "AgentPanel"


class PanelRuntime:
    def __init__(self, state_dir: str | Path, *, host: str = "127.0.0.1", port: int = DEFAULT_PORT):
        self.home = Path(state_dir)
        self.home.mkdir(parents=True, exist_ok=True)
        self.host, self.port = host, int(port)
        self.token_path = self.home / "write_token.txt"
        self.token = self._load_or_create_token()
        self.store = PanelStore(self.home / "panel.sqlite3")
        self.started_mono = time.monotonic()
        self.stop_event = threading.Event()
        self.server: ThreadingHTTPServer | None = None
        self._mode_lock = threading.RLock()
        self._mode_leases: list[dict[str, Any]] = []
        self._mode_seq = 0
        self._presence_lock = threading.Lock()
        # Ephemeral liveness only: heartbeats never enter the durable event log
        # and never overwrite the Agent's meaningful public message.
        self._presence: dict[tuple[str, str], dict[str, Any]] = _PresenceMap()

    def _load_or_create_token(self) -> str:
        if self.token_path.exists():
            token = self.token_path.read_text(encoding="utf-8").strip()
            if len(token) >= 24:
                return token
        token = secrets.token_urlsafe(32)
        self.token_path.write_text(token + "\n", encoding="utf-8")
        try:
            os.chmod(self.token_path, 0o600)
        except OSError:
            pass
        return token

    def authorized(self, headers) -> bool:
        value = headers.get("Authorization", "")
        if value.lower().startswith("bearer "):
            candidate = value[7:].strip()
        else:
            candidate = headers.get("X-Panel-Token", "").strip()
        return bool(candidate) and hmac.compare_digest(candidate, self.token)

    def health(self) -> dict[str, Any]:
        return {"status": "ok", "service": SERVICE_NAME, "version": SERVICE_VERSION, "protocol": PROTOCOL,
                "pid": os.getpid(), "host": self.host, "port": self.port,
                "uptime_s": round(time.monotonic() - self.started_mono, 3), **self.store.counts(),
                "features": {"agent_identity": True, "agent_registry": True, "identity_echo": True,
                             "agent_filters": ["snapshot", "events", "stream"],
                             "dsh_session_follow": True}}

    # ------------------------------------------------------- presentation modes
    def _prune_modes_locked(self) -> None:
        now = int(time.time() * 1000)
        self._mode_leases = [x for x in self._mode_leases if x["expires_wall_ms"] is None or x["expires_wall_ms"] > now]

    def presentation(self) -> dict[str, Any]:
        with self._mode_lock:
            self._prune_modes_locked()
            active = self._mode_leases[-1] if self._mode_leases else None
            return {"mode": active["mode"] if active else DEFAULT_MODE, "default": DEFAULT_MODE,
                    "available": list(available_modes()), "active_lease_id": active["lease_id"] if active else None,
                    "leases": [dict(x) for x in self._mode_leases]}

    def request_mode(self, mode: Any, requester: Any, ttl_ms: Any = 60_000) -> dict[str, Any]:
        modes = available_modes()
        if mode not in modes:
            raise PanelProtocolError(f"mode must be one of {modes}")
        if not isinstance(requester, str) or not re.match(r"^[a-zA-Z0-9_.-]{2,64}$", requester):
            raise PanelProtocolError("requester must be 2..64 characters [a-zA-Z0-9_.-]")
        if isinstance(ttl_ms, bool) or not isinstance(ttl_ms, int) or not 1000 <= ttl_ms <= 86_400_000:
            raise PanelProtocolError("ttl_ms must be an integer in 1000..86400000")
        now = int(time.time() * 1000)
        with self._mode_lock:
            self._prune_modes_locked()
            # One live request per requester: a new request replaces its old one.
            self._mode_leases = [x for x in self._mode_leases if x["requester"] != requester]
            self._mode_seq += 1
            lease = {"lease_id": secrets.token_urlsafe(12), "mode": mode, "requester": requester,
                     "request_seq": self._mode_seq, "requested_wall_ms": now, "expires_wall_ms": now + ttl_ms}
            self._mode_leases.append(lease)
            state = self.presentation()
        self.store.append({"source": "agent.panel", "channel": "system.mode", "kind": "event", "slot": "main",
                           "title": "面板模式请求", "text": f"{requester} 请求 {mode} 模式；当前 {state['mode']} 模式",
                           "data": {"event": "request", "mode": mode, "requester": requester, "active": state["mode"]},
                           "priority": "low", "ttl_ms": 10000})
        return {"ok": True, **lease, "active_mode": state["mode"], "presentation": state}

    def release_mode(self, *, lease_id: Any = None, requester: Any = None) -> dict[str, Any]:
        if not isinstance(lease_id, str) and not isinstance(requester, str):
            raise PanelProtocolError("provide lease_id or requester")
        with self._mode_lock:
            self._prune_modes_locked()
            before = len(self._mode_leases)
            self._mode_leases = [x for x in self._mode_leases
                                 if not ((lease_id is not None and x["lease_id"] == lease_id)
                                         or (requester is not None and x["requester"] == requester))]
            removed = before - len(self._mode_leases)
            state = self.presentation()
        if removed:
            self.store.append({"source": "agent.panel", "channel": "system.mode", "kind": "event", "slot": "main",
                               "title": "面板模式释放", "text": f"释放后回落到 {state['mode']} 模式",
                               "data": {"event": "release", "requester": requester, "lease_id": lease_id,
                                        "active": state["mode"]}, "priority": "low", "ttl_ms": 10000})
        return {"ok": True, "released": removed, "active_mode": state["mode"], "presentation": state}

    def snapshot(self, agent_id: str | None = None) -> dict[str, Any]:
        if agent_id is not None:
            agent_id = validate_agent_filter(agent_id)
        snap = self.store.snapshot(agent_id=agent_id)
        snap["presentation"] = self.presentation()
        if agent_id is not None:
            snap["agent_id"] = agent_id  # explicit filter echo for capability checks
        now_ms = int(snap["server_time_wall_ms"])
        with self._presence_lock:
            presence = {key: dict(info) for key, info in self._presence.items()
                        if agent_id is None or key[0] == agent_id}
        # Per-agent liveness: any fresh running heartbeat for that identity
        # promotes the directory entry; stale presence for A never clears B.
        agents_by_id = {entry["id"]: entry for entry in snap.get("agents", [])}
        for (presence_agent, source), info in presence.items():
            entry = agents_by_id.get(presence_agent)
            if entry is None:
                continue
            age_ms = max(0, now_ms - int(info["last_wall_ms"]))
            online = info.get("state") == "running" and age_ms < PRESENCE_TTL_MS
            entry["last_wall_ms"] = max(int(entry.get("last_wall_ms", 0)), int(info["last_wall_ms"]))
            if online:
                entry["online"] = True
                entry["presence"] = "running"
        # Legacy sources aggregate remains keyed only by source. Multiple
        # identities sharing one producer are rolled up without dropping the
        # still-running identity when another idles or expires.
        by_source: dict[str, list[dict[str, Any]]] = {}
        for (presence_agent, source), info in presence.items():
            by_source.setdefault(source, []).append(info)
        for source, infos in by_source.items():
            fresh_running = any(
                info.get("state") == "running"
                and max(0, now_ms - int(info["last_wall_ms"])) < PRESENCE_TTL_MS
                for info in infos)
            latest = max(infos, key=lambda info: int(info["last_wall_ms"]))
            age_ms = max(0, now_ms - int(latest["last_wall_ms"]))
            current = snap["sources"].get(source)
            if current is None:
                current = {"source": source, "last_wall_ms": latest["last_wall_ms"],
                           "channels": [], "count": 0, "age_ms": age_ms, "online": False}
                snap["sources"][source] = current
            if int(latest["last_wall_ms"]) >= int(current.get("last_wall_ms", 0)):
                current["last_wall_ms"] = latest["last_wall_ms"]
                current["age_ms"] = age_ms
            current["online"] = bool(fresh_running or current.get("online"))
            current["presence"] = "running" if current["online"] else "offline"
        return snap

    def heartbeat(self, source: Any, state: Any = "running", agent_id: Any = None,
                  agent_name: Any = None, parent_agent_id: Any = None) -> dict[str, Any]:
        if not isinstance(source, str) or not re.match(r"^[a-z][a-z0-9_.-]{1,63}$", source):
            raise PanelProtocolError("source must be a lowercase public source id")
        if state not in {"running", "idle"}:
            raise PanelProtocolError("state must be running or idle")
        normalized_id, normalized_name, normalized_parent = normalize_agent_identity(
            agent_id, agent_name, parent_agent_id)
        now_ms = int(time.time() * 1000)
        # Registration and presence are one critical section so concurrent
        # running/idle heartbeats for the same key cannot interleave and let an
        # older running write overwrite a later idle. Lock order is always
        # presence -> store. snapshot() releases the store lock before taking
        # the presence lock, so it can never build the opposite chain.
        with self._presence_lock:
            if normalized_id != LEGACY_AGENT_ID:
                # A heartbeat carries durable identity metadata too: first
                # parent binding is immutable, renames are allowed, cycles
                # conflict. A conflict raises before presence is touched.
                identity = self.store.register_agent(
                    normalized_id, agent_name=normalized_name, parent_agent_id=normalized_parent, now_ms=now_ms)
            else:
                identity = {"agent_id": LEGACY_AGENT_ID, "agent_name": normalized_name, "parent_agent_id": None}
            key = (normalized_id, source)
            if state == "idle":
                self._presence.pop(key, None)
            else:
                self._presence[key] = {"last_wall_ms": now_ms, "state": state}
        return {"ok": True, "source": source, "state": state, "wall_ms": now_ms, "ttl_ms": PRESENCE_TTL_MS,
                "agent_id": identity["agent_id"], "agent_name": identity["agent_name"],
                "parent_agent_id": identity["parent_agent_id"]}


def make_handler(runtime: PanelRuntime):
    class Handler(BaseHTTPRequestHandler):
        server_version = "AgentPanel/1"

        def log_message(self, fmt, *args):  # quiet; lifecycle goes to service.log
            return

        def _json(self, code: int, obj: Any) -> None:
            body = json.dumps(obj, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)

        def _auth(self) -> bool:
            if runtime.authorized(self.headers):
                return True
            self._json(401, {"ok": False, "error": "unauthorized: read write_token.txt for the local bearer token"})
            return False

        @staticmethod
        def _agent_filter(query):
            values = query.get("agent_id")
            if not values:
                return None
            if len(values) > 1:
                raise PanelProtocolError("agent_id filter must be supplied at most once")
            # keep_blank_values=True makes ?agent_id= an explicit invalid
            # identity instead of silently turning it into the global view.
            return validate_agent_filter(values[0])

        def do_GET(self):
            parsed = urllib.parse.urlsplit(self.path)
            if parsed.path == "/health":
                return self._json(200, runtime.health())
            if not self._auth():
                return
            query = urllib.parse.parse_qs(parsed.query, keep_blank_values=True)
            try:
                agent_filter = self._agent_filter(query)
            except PanelProtocolError as exc:
                return self._json(422, {"ok": False, "error": str(exc)})
            if parsed.path == "/api/v1/snapshot":
                try:
                    return self._json(200, runtime.snapshot(agent_id=agent_filter))
                except PanelProtocolError as exc:
                    return self._json(422, {"ok": False, "error": str(exc)})
            if parsed.path == "/api/v1/mode":
                return self._json(200, runtime.presentation())
            if parsed.path == "/api/v1/events":
                try:
                    since = int((query.get("since_seq") or ["0"])[0])
                    limit = int((query.get("limit") or ["500"])[0])
                    evs = runtime.store.events_since(since, limit=limit, agent_id=agent_filter)
                except (ValueError, PanelProtocolError) as exc:
                    return self._json(422, {"ok": False, "error": str(exc)})
                result = {"protocol": PROTOCOL, "events": evs, "last_seq": evs[-1]["seq"] if evs else since}
                if agent_filter is not None:
                    result["agent_id"] = agent_filter
                return self._json(200, result)
            if parsed.path == "/api/v1/stream":
                return self._stream(query, agent_filter)
            return self._json(404, {"ok": False, "error": "not found"})

        def _stream(self, query, agent_filter=None):
            since = query.get("since_seq")
            cursor = None
            if since is not None:
                try:
                    cursor = int(since[0])
                except (ValueError, TypeError):
                    return self._json(422, {"ok": False, "error": "since_seq must be an integer"})
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream; charset=utf-8")
            self.send_header("Cache-Control", "no-cache")
            self.send_header("Connection", "keep-alive")
            self.end_headers()
            try:
                if cursor is None:
                    snap = runtime.snapshot(agent_id=agent_filter)
                    cursor = int(snap["seq"])
                    payload = json.dumps(snap, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
                    self.wfile.write(b"event: snapshot\ndata: " + payload + b"\n\n")
                    self.wfile.flush()
                last_keepalive = time.monotonic()
                while not runtime.stop_event.is_set():
                    # With an explicit identity the same filter is applied to
                    # every incremental page, so no other agent's event can
                    # cross this SSE connection.
                    evs = runtime.store.events_since(cursor, limit=500, agent_id=agent_filter)
                    for e in evs:
                        cursor = max(cursor, int(e["seq"]))
                        data = json.dumps(e, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
                        self.wfile.write(f"id: {e['seq']}\nevent: update\ndata: ".encode() + data + b"\n\n")
                    if evs:
                        self.wfile.flush()
                    elif time.monotonic() - last_keepalive >= 1.0:
                        self.wfile.write(b": keepalive\n\n")
                        self.wfile.flush()
                        last_keepalive = time.monotonic()
                    runtime.stop_event.wait(0.2)
            except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, OSError):
                return

        def do_POST(self):
            parsed = urllib.parse.urlsplit(self.path)
            try:
                length = int(self.headers.get("Content-Length", "0"))
            except ValueError:
                if not self._auth():
                    return
                return self._json(400, {"ok": False, "error": "bad content length"})
            if length <= 0 or length > 131_072:
                if not self._auth():
                    return
                return self._json(413, {"ok": False, "error": "body must be 1..131072 bytes"})
            # Read the declared body before sending the authorization response.
            # Closing a socket with unread body bytes can reset the connection
            # and make the client miss the intended 401.
            raw = self.rfile.read(length)
            if not self._auth():
                return
            if parsed.path == "/api/v1/shutdown":
                self._json(200, {"ok": True, "shutdown": True})
                threading.Thread(target=self.server.shutdown, daemon=True).start()
                return
            if parsed.path in ("/api/v1/mode/request", "/api/v1/mode/release"):
                try:
                    obj = json.loads(raw.decode("utf-8"))
                    if parsed.path.endswith("/request"):
                        result = runtime.request_mode(obj.get("mode"), obj.get("requester"), obj.get("ttl_ms", 60_000))
                    else:
                        result = runtime.release_mode(lease_id=obj.get("lease_id"), requester=obj.get("requester"))
                except (UnicodeDecodeError, json.JSONDecodeError, PanelProtocolError) as exc:
                    return self._json(422, {"ok": False, "error": str(exc)})
                except AttributeError:
                    return self._json(422, {"ok": False, "error": "JSON object required"})
                return self._json(200, result)
            if parsed.path == "/api/v1/heartbeat":
                try:
                    obj = json.loads(raw.decode("utf-8"))
                    if isinstance(obj, dict) and any(key in obj for key in ("root_agent_id", "depth", "children")):
                        raise PanelProtocolError("root_agent_id/depth/children are derived by the panel and cannot be supplied by clients")
                    result = runtime.heartbeat(
                        obj.get("source"), obj.get("state", "running"), agent_id=obj.get("agent_id"),
                        agent_name=obj.get("agent_name"), parent_agent_id=obj.get("parent_agent_id"))
                except PanelConflictError as exc:
                    return self._json(409, {"ok": False, "error": str(exc), "code": "agent_parent_conflict"})
                except (UnicodeDecodeError, json.JSONDecodeError, PanelProtocolError) as exc:
                    return self._json(422, {"ok": False, "error": str(exc)})
                except AttributeError:
                    return self._json(422, {"ok": False, "error": "JSON object required"})
                return self._json(200, result)
            if parsed.path == "/api/v1/session-context":
                try:
                    obj = json.loads(raw.decode("utf-8"))
                    result = runtime.store.sync_session_context(obj)
                except PanelConflictError as exc:
                    return self._json(409, {"ok": False, "error": str(exc), "code": "agent_parent_conflict"})
                except (UnicodeDecodeError, json.JSONDecodeError, PanelProtocolError) as exc:
                    return self._json(422, {"ok": False, "error": str(exc)})
                return self._json(200, result)
            if parsed.path not in ("/api/v1/publish", "/api/v1/events"):
                return self._json(404, {"ok": False, "error": "not found"})
            try:
                obj = json.loads(raw.decode("utf-8"))
                event = runtime.store.append(obj)
                deduplicated = bool(event.pop("deduplicated", False))
            except PanelConflictError as exc:
                return self._json(409, {"ok": False, "error": str(exc), "code": "agent_parent_conflict"})
            except (UnicodeDecodeError, json.JSONDecodeError, PanelProtocolError) as exc:
                return self._json(422, {"ok": False, "error": str(exc)})
            except sqlite3.IntegrityError as exc:
                return self._json(422, {"ok": False, "error": f"event_id conflict: {exc}"})
            return self._json(200 if deduplicated else 201,
                              {"ok": True, "deduplicated": deduplicated, "event": event})

    return Handler


def serve(state_dir: str | Path, *, host: str = "127.0.0.1", port: int = DEFAULT_PORT, ready_file: str | Path | None = None) -> int:
    if host not in ("127.0.0.1", "localhost"):
        raise ValueError("Agent Panel is local-only; refuse non-loopback bind")
    runtime = PanelRuntime(state_dir, host="127.0.0.1", port=port)
    try:
        server = ThreadingHTTPServer((host, port), make_handler(runtime))
    except OSError as exc:
        runtime.store.close()
        print(f"bind failed {host}:{port}: {exc}", file=sys.stderr)
        return 2
    runtime.server = server
    server.daemon_threads = True

    def stop_handler(signum, frame):
        runtime.stop_event.set()
        threading.Thread(target=server.shutdown, daemon=True).start()

    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            signal.signal(sig, stop_handler)
        except (ValueError, OSError):
            pass
    runtime.home.joinpath("service.json").write_text(json.dumps(runtime.health(), ensure_ascii=False), encoding="utf-8")
    runtime.home.joinpath("service.pid").write_text(str(os.getpid()), encoding="utf-8")
    if ready_file:
        Path(ready_file).write_text(json.dumps(runtime.health(), ensure_ascii=False), encoding="utf-8")
    print(json.dumps(runtime.health(), ensure_ascii=False), flush=True)
    try:
        server.serve_forever(poll_interval=0.2)
    finally:
        runtime.stop_event.set()
        server.server_close()
        runtime.store.close()
        print("service stopped", flush=True)
    return 0


__all__ = ["PanelRuntime", "serve", "default_home", "DEFAULT_PORT", "SERVICE_NAME", "SERVICE_VERSION"]
