"""Small stdlib client + non-blocking publisher used by game runtimes and DSH tools."""
from __future__ import annotations

import json
import queue
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

from .protocol import PROTOCOL
from .service import default_home


class PanelUnavailable(RuntimeError):
    """The panel could not complete a request.

    ``reason`` lets lifecycle callers distinguish a refused connection from an
    authentication error or timeout. Only a refused loopback connection means
    that the service was already stopped.
    """

    def __init__(self, message: str, *, status: int | None = None,
                 reason: str = "unavailable") -> None:
        super().__init__(message)
        self.status = status
        self.reason = reason


def read_token(home: str | Path | None = None) -> str:
    path = Path(home) if home is not None else default_home()
    return (path / "write_token.txt").read_text(encoding="utf-8").strip()


def _authenticated_base_url(base_url: str) -> str:
    """Allow credentials only for a plain local loopback HTTP base URL."""
    raw = str(base_url or "").strip()
    try:
        parsed = urllib.parse.urlsplit(raw)
        parsed.port  # raises ValueError for an invalid or out-of-range port
    except ValueError as exc:
        raise PanelUnavailable("invalid panel URL; refusing to send credentials",
                               reason="invalid_url") from exc
    host = (parsed.hostname or "").lower()
    if (parsed.scheme != "http" or host not in {"127.0.0.1", "localhost"}
            or parsed.username is not None or parsed.password is not None
            or parsed.path not in ("", "/") or parsed.query or parsed.fragment):
        raise PanelUnavailable(
            "refusing to send panel credentials to a non-loopback or malformed URL",
            reason="non_loopback",
        )
    return raw.rstrip("/")


def request_json(base_url: str, token: str, method: str, path: str, payload: Any | None = None,
                 *, timeout: float = 2.0, auth: bool = True) -> Any:
    base_url = _authenticated_base_url(base_url) if auth else base_url.rstrip("/")
    headers = {"Accept": "application/json"}
    if auth:
        headers["Authorization"] = "Bearer " + token
    data = None
    if payload is not None:
        data = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        headers["Content-Type"] = "application/json; charset=utf-8"
    req = urllib.request.Request(base_url + path, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", "replace")
        raise PanelUnavailable(f"HTTP {exc.code}: {body[:300]}",
                               status=exc.code, reason="http_error") from exc
    except urllib.error.URLError as exc:
        underlying = exc.reason
        if (isinstance(underlying, ConnectionRefusedError)
                or getattr(underlying, "winerror", None) == 10061):
            reason = "connection_refused"
        elif isinstance(underlying, TimeoutError):
            reason = "timeout"
        else:
            reason = "unavailable"
        raise PanelUnavailable(f"panel unavailable: {exc}", reason=reason) from exc
    except TimeoutError as exc:
        raise PanelUnavailable(f"panel unavailable: {exc}", reason="timeout") from exc
    except OSError as exc:
        refused = isinstance(exc, ConnectionRefusedError) or getattr(exc, "winerror", None) == 10061
        raise PanelUnavailable(f"panel unavailable: {exc}",
                               reason="connection_refused" if refused else "unavailable") from exc


def _identity_fields(agent_id: Any = None, agent_name: Any = None,
                     parent_agent_id: Any = None) -> dict[str, Any]:
    """Additive wire fields: absent means legacy / unspecified, never explicit null."""
    fields: dict[str, Any] = {}
    if agent_id is not None:
        fields["agent_id"] = agent_id
    if agent_name is not None:
        fields["agent_name"] = agent_name
    if parent_agent_id is not None:
        fields["parent_agent_id"] = parent_agent_id
    return fields


def _require_identity_echo(obj: Any, *, agent_id: Any = None, agent_name: Any = None,
                          parent_agent_id: Any = None) -> None:
    """A legacy server silently drops unknown identity fields; that is not success.

    Only requests with an explicit agent_id are checked, so old identity-less
    clients keep working against old services. When a new server echoes the
    identity, the effective registry values must match what was declared.
    """
    if agent_id is None:
        return
    if not isinstance(obj, dict) or obj.get("agent_id") != agent_id:
        raise PanelUnavailable("panel did not echo the explicit agent_id; identity publishing is unsupported by this service")
    if isinstance(agent_name, str):
        expected_name = " ".join(agent_name.split()) or None
        if expected_name is not None and obj.get("agent_name") != expected_name:
            raise PanelUnavailable("panel did not echo agent_name for the explicit identity")
    if parent_agent_id is not None and obj.get("parent_agent_id") != parent_agent_id:
        raise PanelUnavailable("panel did not echo parent_agent_id for the explicit identity")


class PanelPublisher:
    """Best-effort bounded async publisher. Slow/down panel never blocks control."""

    def __init__(self, base_url: str, token: str, *, max_queue: int = 128, timeout: float = 1.0):
        self.base_url, self.token, self.timeout = base_url.rstrip("/"), token, float(timeout)
        self._queue: queue.Queue = queue.Queue(maxsize=max(4, int(max_queue)))
        self._stop = threading.Event()
        self.stats = {"queued": 0, "sent": 0, "deduplicated": 0, "dropped": 0, "errors": 0}
        self._thread = threading.Thread(target=self._run, name="agent-panel-publisher", daemon=True)
        self._thread.start()

    def publish(self, *, source: str, channel: str, text: str, title: str = "", kind: str = "state",
                 slot: str = "main", data: dict | None = None, ttl_ms: int | None = None,
                 priority: str = "normal", correlation_id: str | None = None,
                 agent_id: str | None = None, agent_name: str | None = None,
                 parent_agent_id: str | None = None) -> bool:
        event = {"protocol": PROTOCOL, "source": source, "channel": channel, "kind": kind, "slot": slot,
                 "title": title, "text": text, "data": data or {}, "visibility": "public", "priority": priority,
                 "ttl_ms": ttl_ms, "correlation_id": correlation_id}
        event.update(_identity_fields(agent_id, agent_name, parent_agent_id))
        try:
            self._queue.put_nowait(event)
            self.stats["queued"] += 1
            return True
        except queue.Full:
            self.stats["dropped"] += 1
            return False

    def _run(self) -> None:
        while not self._stop.is_set() or not self._queue.empty():
            try:
                event = self._queue.get(timeout=0.1)
            except queue.Empty:
                continue
            try:
                result = request_json(self.base_url, self.token, "POST", "/api/v1/publish", event, timeout=self.timeout)
                if "agent_id" in event:
                    _require_identity_echo(
                        result.get("event") if isinstance(result, dict) else None,
                        agent_id=event.get("agent_id"), agent_name=event.get("agent_name"),
                        parent_agent_id=event.get("parent_agent_id"))
                self.stats["sent"] += 1
                if result.get("deduplicated"):
                    self.stats["deduplicated"] += 1
            except Exception:  # noqa: BLE001 - observation cannot break control
                self.stats["errors"] += 1

    def flush(self, timeout: float = 1.0) -> None:
        deadline = time.monotonic() + timeout
        while not self._queue.empty() and time.monotonic() < deadline:
            time.sleep(0.02)

    def close(self) -> None:
        self.flush(timeout=0.6)
        self._stop.set()
        self._thread.join(timeout=1.0)


def publish_once(base_url: str, token: str, *, source: str, channel: str, text: str, title: str = "",
                 kind: str = "state", slot: str = "main", data: dict | None = None,
                 ttl_ms: int | None = None, priority: str = "normal", correlation_id: str | None = None,
                 agent_id: str | None = None, agent_name: str | None = None,
                 parent_agent_id: str | None = None) -> dict:
    event = {"protocol": PROTOCOL, "source": source, "channel": channel, "kind": kind, "slot": slot,
             "title": title, "text": text, "data": data or {}, "visibility": "public", "priority": priority,
             "ttl_ms": ttl_ms, "correlation_id": correlation_id}
    event.update(_identity_fields(agent_id, agent_name, parent_agent_id))
    result = request_json(base_url, token, "POST", "/api/v1/publish", event)
    _require_identity_echo(result.get("event") if isinstance(result, dict) else None,
                           agent_id=agent_id, agent_name=agent_name, parent_agent_id=parent_agent_id)
    return result


def heartbeat_once(base_url: str, token: str, *, source: str, state: str = "running",
                   agent_id: str | None = None, agent_name: str | None = None,
                   parent_agent_id: str | None = None) -> dict:
    payload: dict[str, Any] = {"source": source, "state": state}
    payload.update(_identity_fields(agent_id, agent_name, parent_agent_id))
    result = request_json(base_url, token, "POST", "/api/v1/heartbeat", payload)
    _require_identity_echo(result, agent_id=agent_id, agent_name=agent_name, parent_agent_id=parent_agent_id)
    return result


__all__ = ["PanelPublisher", "PanelUnavailable", "read_token", "request_json", "publish_once",
           "heartbeat_once", "PROTOCOL"]
