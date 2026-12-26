"""Public wire contract for the standalone Agent Live Panel service.

Producers publish *public-facing operational state*, never private chain of
thought.  The same JSON envelope is accepted from game runtimes, DeepSeek
strategists, DSH tools, the human and future speech-to-text adapters.
"""
from __future__ import annotations

import hashlib
import json
import re
import time
import uuid
from typing import Any

PROTOCOL = "agent_panel.v1"
MAX_PAYLOAD_BYTES = 32_768
MAX_TEXT_CHARS = 1200
MAX_TITLE_CHARS = 160
LEGACY_AGENT_ID = "@legacy"
MAX_AGENT_NAME_CHARS = 120
_NAME = re.compile(r"^[a-z][a-z0-9_.-]{1,63}$")
_AGENT_ID = re.compile(r"\A[A-Za-z0-9][A-Za-z0-9_.:@+/=-]{0,127}\Z")
_SERVER_DERIVED_EVENT_FIELDS = ("root_agent_id", "depth", "children")
_KINDS = {"state", "event", "message"}
_FORBIDDEN_KEYS = {
    "reasoning", "chain_of_thought", "chain-of-thought", "thinking", "hidden_reasoning",
    "raw_prompt", "raw_completion", "authorization", "password", "secret", "token", "api_key",
}
_VOLATILE_HASH_KEYS = re.compile(
    r"^(?:timestamp|time|ts|client_time_ms|received_wall_ms|server_time_wall_ms|expires_wall_ms|expires_ms|"
    r"last_seen_wall_ms|elapsed|elapsed_ms|elapsed_s|elapsed_seconds|uptime|uptime_ms|uptime_s|"
    r"age|age_ms|age_s|heartbeat|heartbeat_seq|heartbeat_count|heartbeat_id|tick|tick_count|poll_count|"
    r"created_at|started_at|finished_at|updated_at|generated_at|observed_at)$",
    re.I,
)


class PanelProtocolError(ValueError):
    pass


class PanelConflictError(PanelProtocolError):
    """A validly shaped write conflicts with the durable agent registry."""


def normalize_agent_id(value: Any) -> str:
    """Normalize a wire identity: only absence/null maps to the legacy bucket."""
    if value is None:
        return LEGACY_AGENT_ID
    if not isinstance(value, str) or _AGENT_ID.fullmatch(value) is None:
        raise PanelProtocolError(
            "agent_id must match ^[A-Za-z0-9][A-Za-z0-9_.:@+/=-]{0,127}$; "
            "explicit '@legacy', empty, whitespace and non-string values are rejected")
    return value


def normalize_agent_name(value: Any) -> str | None:
    """Normalize the optional display-only name (trim + collapse whitespace)."""
    if value is None:
        return None
    if not isinstance(value, str):
        raise PanelProtocolError("agent_name must be a string")
    normalized = " ".join(value.split())
    if len(normalized) > MAX_AGENT_NAME_CHARS:
        raise PanelProtocolError(f"agent_name must be at most {MAX_AGENT_NAME_CHARS} chars after whitespace normalization")
    return normalized or None


def validate_agent_filter(value: Any) -> str:
    """Validate an explicit read-side identity filter (legacy bucket is queryable)."""
    if not isinstance(value, str) or not value:
        raise PanelProtocolError("agent_id filter must be a non-empty identity")
    if value == LEGACY_AGENT_ID:
        return value
    return normalize_agent_id(value)


def normalize_agent_identity(agent_id: Any = None, agent_name: Any = None,
                             parent_agent_id: Any = None) -> tuple[str, str | None, str | None]:
    """Validate the three additive identity fields shared by events and heartbeats."""
    explicit_agent = agent_id is not None
    normalized_id = normalize_agent_id(agent_id)
    normalized_name = normalize_agent_name(agent_name)
    normalized_parent: str | None = None
    if parent_agent_id is not None:
        if not explicit_agent:
            raise PanelProtocolError("parent_agent_id requires an explicit non-legacy agent_id")
        if not isinstance(parent_agent_id, str) or _AGENT_ID.fullmatch(parent_agent_id) is None:
            raise PanelProtocolError("parent_agent_id must be a valid non-legacy agent_id")
        if parent_agent_id == normalized_id:
            raise PanelProtocolError("parent_agent_id cannot reference the agent itself")
        normalized_parent = parent_agent_id
    return normalized_id, normalized_name, normalized_parent


def _number(value: Any, name: str, lo: int, hi: int) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or not lo <= value <= hi:
        raise PanelProtocolError(f"{name} must be an integer in {lo}..{hi}")
    return value


def _safe_data(value: Any, *, depth: int = 0) -> Any:
    if depth > 5:
        raise PanelProtocolError("data nesting too deep")
    if isinstance(value, dict):
        for k, v in value.items():
            if not isinstance(k, str) or k.lower() in _FORBIDDEN_KEYS:
                raise PanelProtocolError(f"private/forbidden data field is not publishable: {k!r}")
            _safe_data(v, depth=depth + 1)
        return value
    if isinstance(value, list):
        if len(value) > 100:
            raise PanelProtocolError("data list too long")
        for item in value:
            _safe_data(item, depth=depth + 1)
        return value
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    raise PanelProtocolError(f"data value is not plain JSON: {type(value).__name__}")


def _stable_hash_data(value: Any) -> Any:
    """Drop clock/counter metadata that necessarily changes on every report."""
    if isinstance(value, dict):
        return {k: _stable_hash_data(v) for k, v in sorted(value.items())
                if not _VOLATILE_HASH_KEYS.match(str(k))}
    if isinstance(value, list):
        return [_stable_hash_data(item) for item in value]
    return value


def event_content_hash(event: dict[str, Any]) -> str:
    """Stable SHA-256 of what was publicly said, independent of transport time.

    Excluded: event_id/protocol/client_time/received/expiry/TTL/correlation and
    volatile data keys such as elapsed_ms or timestamp.  The authoritative time
    is assigned by the panel service when an occurrence is actually accepted.
    """
    data = event.get("data") if isinstance(event.get("data"), dict) else {}
    payload = {
        "source": event.get("source"), "channel": event.get("channel"), "kind": event.get("kind"),
        "slot": event.get("slot"), "title": event.get("title", ""), "text": event.get("text", ""),
        "data": _stable_hash_data(data),
    }
    agent_id = event.get("agent_id")
    # ``@legacy`` deliberately keeps the pre-identity digest so rows written by
    # older services stay dedupe-compatible. Display names and parent links are
    # presentation/registry metadata and never participate in the hash.
    if isinstance(agent_id, str) and agent_id and agent_id != LEGACY_AGENT_ID:
        payload["agent_id"] = agent_id
    canonical = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def validate_event(obj: Any, *, received_wall_ms: int | None = None) -> dict[str, Any]:
    """Validate/normalize one event. Only visibility=public is accepted."""
    if not isinstance(obj, dict):
        raise PanelProtocolError("event must be a JSON object")
    for derived in _SERVER_DERIVED_EVENT_FIELDS:
        if derived in obj:
            raise PanelProtocolError(f"{derived} is derived by the panel and cannot be supplied by clients")
    protocol = obj.get("protocol", PROTOCOL)
    if protocol != PROTOCOL:
        raise PanelProtocolError(f"unsupported protocol {protocol!r}; expected {PROTOCOL!r}")
    source = obj.get("source")
    channel = obj.get("channel")
    if not isinstance(source, str) or not _NAME.match(source):
        raise PanelProtocolError("source must match ^[a-z][a-z0-9_.-]{1,63}$")
    if not isinstance(channel, str) or not _NAME.match(channel):
        raise PanelProtocolError("channel must match ^[a-z][a-z0-9_.-]{1,63}$")
    kind = obj.get("kind", "event")
    if kind not in _KINDS:
        raise PanelProtocolError(f"kind must be one of {sorted(_KINDS)}")
    visibility = obj.get("visibility", "public")
    if visibility != "public":
        raise PanelProtocolError("only visibility='public' summaries may enter the shared panel; private chain-of-thought is forbidden")
    title = obj.get("title", "")
    text = obj.get("text", "")
    if not isinstance(title, str) or len(title) > MAX_TITLE_CHARS:
        raise PanelProtocolError(f"title must be a string of at most {MAX_TITLE_CHARS} chars")
    if not isinstance(text, str) or len(text) > MAX_TEXT_CHARS:
        raise PanelProtocolError(f"text must be a string of at most {MAX_TEXT_CHARS} chars")
    title, text = title.strip(), text.strip()
    data = obj.get("data", {})
    if data is None:
        data = {}
    if not isinstance(data, dict):
        raise PanelProtocolError("data must be an object")
    _safe_data(data)
    if not title and not text and not data:
        raise PanelProtocolError("event needs title, text or data")
    slot = obj.get("slot", "main")
    if not isinstance(slot, str) or not _NAME.match(slot):
        raise PanelProtocolError("slot must be a short lowercase identifier")
    ttl_ms = obj.get("ttl_ms")
    if ttl_ms is not None:
        ttl_ms = _number(ttl_ms, "ttl_ms", 20, 86_400_000)
    correlation_id = obj.get("correlation_id")
    if correlation_id is not None and (not isinstance(correlation_id, str) or len(correlation_id) > 128):
        raise PanelProtocolError("correlation_id must be a short string")
    priority = obj.get("priority", "normal")
    if priority not in {"low", "normal", "high", "critical"}:
        raise PanelProtocolError("priority must be low/normal/high/critical")
    agent_id, agent_name, parent_agent_id = normalize_agent_identity(
        obj.get("agent_id"), obj.get("agent_name"), obj.get("parent_agent_id"))
    raw = json.dumps(data, ensure_ascii=False, separators=(",", ":"))
    if len(raw.encode("utf-8")) > MAX_PAYLOAD_BYTES:
        raise PanelProtocolError("data payload too large")
    now_ms = int(time.time() * 1000) if received_wall_ms is None else int(received_wall_ms)
    event = {
        "protocol": PROTOCOL, "event_id": str(obj.get("event_id") or uuid.uuid4()),
        "source": source, "channel": channel, "kind": kind, "slot": slot,
        "title": title, "text": text, "data": data, "visibility": "public", "priority": priority,
        "ttl_ms": ttl_ms, "correlation_id": correlation_id,
        "client_time_ms": obj.get("client_time_ms"), "received_wall_ms": now_ms,
        "agent_id": agent_id, "agent_name": agent_name, "parent_agent_id": parent_agent_id,
    }
    event["content_hash"] = event_content_hash(event)
    return event
