"""Data-driven, mode-aware renderer for the independent Agent Live Panel.

Normal modes are deliberately *message feeds*, not permanent dashboards.  Only
public events that actually arrived are shown, in arrival order, as wrapped
paragraphs.  Newly arrived messages reveal their paragraphs with a short
typewriter animation.  No placeholder lanes, synthetic "current focus" box or
private reasoning are rendered.
"""
from __future__ import annotations

import os
import json
import re
import time
from dataclasses import dataclass, replace
from functools import lru_cache
from typing import Any, Mapping

from PIL import Image, ImageDraw

from .modes import ALL_MODES, available_modes
from .protocol import MAX_TEXT_CHARS
from .win_overlay import fit_text, load_font


@dataclass(frozen=True)
class PanelMessage:
    """One actual public message, already normalized for display."""

    key: str
    seq: int
    source: str
    channel: str
    label: str
    text: str
    paragraphs: tuple[str, ...]
    received_wall_ms: int
    age_ms: int
    tone: str
    status: str = ""
    origin: str = ""
    entrance_wall_ms: int = 0
    # Additive identity fields.  Defaults keep every legacy constructor and
    # old, identity-less snapshot behaving exactly like the single legacy feed.
    agent_id: str = "@legacy"
    agent_name: str = ""
    parent_agent_id: str | None = None


LEGACY_AGENT_ID = "@legacy"
ALL_AGENTS = "*"
ALL_CHANNEL_LABEL = "全部（总览）"
# Keep the old label reserved too so a real Agent named "全部" stays
# disambiguated even though the aggregate row now says "全部（总览）".
_RESERVED_CHANNEL_LABELS = frozenset({ALL_CHANNEL_LABEL, "全部"})
_AGENT_ID_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:@+/=-]{0,127}")


def valid_agent_id(value: Any) -> bool:
    """True for an explicit, non-reserved Agent instance key."""
    return (isinstance(value, str) and value != LEGACY_AGENT_ID
            and _AGENT_ID_RE.fullmatch(value) is not None)


def short_agent_id(agent_id: str, length: int = 8) -> str:
    """Compact public id used only for display/disambiguation."""
    text = str(agent_id or "")
    if text == LEGACY_AGENT_ID:
        return "legacy"
    return text[: max(4, int(length))]


def _encoded_key(parts: list[Any]) -> str:
    """Unambiguous stable key for identities that may contain ':' or '['."""
    return json.dumps(parts, ensure_ascii=False, separators=(",", ":"))


def _message_key(agent_id: str, base_key: str) -> str:
    return _encoded_key(["message", agent_id, str(base_key)])


def _watchdog_key(agent_id: str, seq: int, occurrence_seen: int) -> str:
    return _encoded_key(["watchdog", agent_id, int(seq), int(occurrence_seen)])


def is_watchdog_key(key: str) -> bool:
    """Recognize both legacy `watchdog:` keys and unambiguous encoded keys."""
    if not isinstance(key, str):
        return False
    if key.startswith("watchdog:"):
        return True
    if not key.startswith("["):
        return False
    try:
        parsed = json.loads(key)
    except (TypeError, ValueError):
        return False
    return (isinstance(parsed, list) and len(parsed) == 4
            and parsed[0] == "watchdog" and isinstance(parsed[1], str))


def _clean_agent_name(value: Any) -> str:
    if not isinstance(value, str):
        return ""
    return " ".join(value.replace("\r", " ").replace("\n", " ").split())[:120].strip()


def _event_agent_id(event: Mapping[str, Any]) -> str:
    raw = event.get("agent_id")
    return raw if valid_agent_id(raw) else LEGACY_AGENT_ID


def _agent_channel_of(event: Mapping[str, Any]) -> str | None:
    """Return the Agent channel an event belongs to, or None for non-Agent feeds.

    Explicit valid identities always belong to their Agent.  Unattributed
    legacy *Agent* events (DSH's durable `dsh.agent` reports) go to the internal
    `@legacy` channel; voice/game/panel events without an identity are not
    Agent channels and only appear in the `*` overview / their normal modes.
    """
    raw = event.get("agent_id")
    if valid_agent_id(raw):
        return raw
    if event.get("source") == "dsh.agent":
        return LEGACY_AGENT_ID
    return None


@dataclass(frozen=True)
class AgentChannel:
    """One actual Agent channel in tree order (never a display-name key)."""

    agent_id: str
    name: str
    parent_agent_id: str | None = None
    root_agent_id: str | None = None
    depth: int = 0
    online: bool | None = None
    presence: str = ""
    last_wall_ms: int = 0

    @property
    def display_name(self) -> str:
        return self.name


@dataclass(frozen=True)
class ChannelMenuItem:
    """A stable-key menu row; key is `*` or an Agent id, never its name."""

    key: str
    label: str
    depth: int = 0
    online: bool | None = None
    has_children: bool = False
    expanded: bool = False


@dataclass(frozen=True)
class MotionCard:
    """One renderable card in a live entrance/TTL/eviction animation."""

    message: PanelMessage
    opacity: float = 1.0
    collapse: float = 1.0
    phase: str = "holding"
    progress: float = 0.0


@dataclass(frozen=True)
class PanelView:
    status: str
    seq: int
    mode: str = "agent"
    messages: tuple[PanelMessage, ...] = ()
    # Present only while entrance/exit motion is active. The static path uses
    # messages directly; transient ghosts never become queue members.
    motion_cards: tuple[MotionCard, ...] = ()
    watchdog: PanelMessage | None = None
    # >0 while at least one message should animate; 0 means fully settled.
    animation_ms: int = 0
    collapsed: bool = False
    docked_edge: str | None = None
    control_side: str = "left"
    ui_revision: int = 0
    menu_open: bool = False
    hover_action: str | None = None
    pressed_action: str | None = None
    # None derives opacity from `collapsed` (static callers/tests). The live
    # shell supplies an explicit animated value for fade-out/in of the body.
    body_opacity: float | None = None
    # Agent channel catalogue (tree ordered) and the locally selected slice.
    # `selected_agent_id == "*"` is the independent complete overview queue.
    agent_channels: tuple[AgentChannel, ...] = ()
    selected_agent_id: str = "*"
    show_agent_names: bool = False
    channel_menu_open: bool = False
    channel_page: int = 0
    # None keeps raw/unowned PanelViews fully expanded (old callers); the live
    # PanelUiModel always supplies its explicit expansion set (empty = default
    # subtree-collapsed view).
    channel_menu_expanded: tuple[str, ...] | None = None
    # DSH's live main-view Session (if its browser bridge has reported one).
    # `revision` advances only when the selected Session changes; title/name
    # edits alone never steal a locally pinned Agent channel.
    dsh_current_agent_id: str | None = None
    dsh_current_revision: int = 0

    @property
    def lanes(self) -> tuple[tuple[str, str], ...]:
        """Compatibility view for diagnostics/tests; normal UI uses messages."""
        return tuple((message.label, message.text) for message in self.messages)


MODE_LABELS = {"debug": "Debug", "reasoning": "推理", "agent": "Agent", "game": "游戏", "concise": "简洁"}
TAB_MODES = ALL_MODES

# Skydive-inspired palette, sampled from OpenAI's official Meet Skydive art:
# charcoal #232325, near-white #e9e9eb, action blue #539af8 / #349ffd, with
# lighter sky #89cafd and cyan highlights #6edffe. The stream keeps the calm
# charcoal surfaces and uses the blue family for flow/status accents.
SKY_DEEP = (0, 51, 109)
SKY_BLUE = (83, 154, 248)
SKY_BRIGHT = (52, 159, 253)
SKY_CYAN = (110, 223, 254)
SKY_LIGHT = (137, 202, 253)
INK = (24, 25, 28)
CHARCOAL = (35, 35, 37)
TEXT_LIGHT = (233, 233, 235)
TEXT_MUTED = (153, 164, 181)
CONTROL_WINDOW_WIDTH = 160
CONTROL_WINDOW_HEIGHT = 264
CONTROL_COLUMN_X = 112
CONTROL_COLUMN_WIDTH = 44
CONTROL_COLUMN_TOP = 1
CONTROL_COLUMN_BOTTOM = 73
CONTROL_COLUMN_HEIGHT = CONTROL_COLUMN_BOTTOM - CONTROL_COLUMN_TOP
CONTROL_COLUMN_BOTTOM_TOP = CONTROL_WINDOW_HEIGHT - CONTROL_COLUMN_HEIGHT - 4
CONTROL_COLUMN_RIGHT = CONTROL_COLUMN_X + CONTROL_COLUMN_WIDTH
CONTROL_BUTTON_WIDTH = 34  # original button size; do NOT enlarge to absorb gap
CONTROL_BUTTON_HEIGHT = 30
# v1.12: no capsule backing. Buttons stay their original compact size; gaps are
# computed from these actual button rects (local x117..151), never from the
# invisible capsule-column bounds112..156.
CONTROL_BUTTON_LEFT = 117
CONTROL_BUTTON_TOP = 5
CONTROL_BUTTON_GAP = 4
CONTROL_MENU_TOP = 80
# Narrow dropdown right-aligned under the canonical capsule. At the default
# right attachment the feed ends 14px before the capsule; only ~10px of the
# transient chooser's dark backing meets the feed's outer border while open.
CONTROL_MENU_WIDTH = 68
CONTROL_MENU_ROW_HEIGHT = 32
CONTROL_MENU_ROW_GAP = 4
# The detached controls no longer reserve chrome inside the body. Cards start
# close to the top edge and use the compact 3-slot rhythm.
FEED_TOP_PADDING = 22
FEED_BOTTOM_PADDING = 20
# Horizontal inset of the visible card surface inside the transparent body
# window. Button attachment is measured against this visible card edge.
FEED_CARD_SIDE_INSET = 32
# Default live geometry. User selected width1080px after reviewing1155:
# reduced240px (18.2%) from original1320, inside the requested1/8..1/5 range.
# Height stays640; with22/20 padding cards get598px vertical room.
DEFAULT_OVERLAY_WIDTH = 1080
DEFAULT_OVERLAY_HEIGHT = 640
_SOURCE_NAMES = {
    "nitrogen.game": "游戏运行时", "lumine2": "Lumine2", "deepseek.tactics": "DeepSeek 战术",
    "deepseek.strategy": "DeepSeek 战略大脑", "deepseek": "DeepSeek", "dsh.agent": "DSH Agent",
    "dsh.system": "DSH 系统", "voice.stt": "实时语音转写", "agent.panel": "面板服务",
    # Legacy source id retained so migrated history still renders cleanly.
    "nitrogen.panel": "面板服务",
}

# Display-only condensation. Producers are also asked to send shorter summaries.
_MAX_SUMMARY_CHARS = 160
_AGENT_MAX_MESSAGES = 3
_REASONING_MAX_MESSAGES = 3
_GAME_MAX_MESSAGES = 3
_CONCISE_MAX_MESSAGES = 1
_DEBUG_MAX_MESSAGES = 9
_VOICE_FRESH_MS = 45_000

_AGENT_PRIMARY = ("agent.activity", "agent.plan", "agent.result")
_TERMINAL_STATUSES = {"blocked", "failed", "error", "partial", "completed", "done", "unreported"}
_PREFIX_RE = re.compile(r"^(?:【已完成】|已完成|正在做|进展|进度|接下来|下一步)\s*[:：]\s*")
_SENTENCE_END_RE = re.compile(r"(?<=[。！？!?；;])")


def _now_ms() -> int:
    return int(time.time() * 1000)


def _latest(states: list[dict], channels: tuple[str, ...]) -> dict | None:
    found = [s for s in states if s.get("channel") in channels]
    return max(found, key=lambda s: int(s.get("seq", 0)), default=None)


def _age_s(event: Mapping[str, Any], now_ms: int) -> float:
    return max(0.0, (now_ms - int(event.get("received_wall_ms", now_ms))) / 1000.0)


def _source(event: Mapping[str, Any]) -> str:
    return _SOURCE_NAMES.get(str(event.get("source")), str(event.get("source")))


def _clean_public_text(text: str) -> str:
    """Collapse presentation whitespace and drop redundant status prefixes."""
    clean = " ".join(str(text or "").replace("\r", " ").replace("\n", " ").split())
    for _ in range(3):
        updated = _PREFIX_RE.sub("", clean, count=1).strip()
        if updated == clean:
            break
        clean = updated
    return clean


def _clip_summary(text: str, limit: int = _MAX_SUMMARY_CHARS) -> str:
    """Keep historical long messages readable, trimming at a natural boundary."""
    if len(text) <= limit:
        return text
    head = text[:limit]
    for marks in ("。！？!?；;", "，,、：:"):
        positions = [head.rfind(mark) for mark in marks]
        pos = max(positions)
        if pos >= int(limit * 0.55):
            if marks[0] == "。":
                return head[: pos + 1].rstrip()
            return head[:pos].rstrip() + "…"
    return text[: limit - 1].rstrip() + "…"


def _paragraphs(text: str) -> tuple[str, ...]:
    """Split a public summary into the paragraphs revealed one after another."""
    pieces = [piece.strip() for piece in _SENTENCE_END_RE.split(text) if piece.strip()]
    return tuple(pieces) or ((text.strip(),) if text.strip() else ())


def _message_text(event: Mapping[str, Any], *, limit: int = _MAX_SUMMARY_CHARS) -> str:
    raw = str(event.get("text") or "").strip()
    if not raw:
        # Generic protocol titles are metadata, not a second copy of the content.
        title = str(event.get("title") or "").strip()
        if title.startswith("DSH Agent"):
            title = ""
        raw = title
    return _clip_summary(_clean_public_text(raw), limit)


def _tone_label(event: Mapping[str, Any], *, diagnostic: bool = False) -> tuple[str, str]:
    source, channel = str(event.get("source") or ""), str(event.get("channel") or "")
    data = event.get("data") if isinstance(event.get("data"), dict) else {}
    status = str(data.get("status") or "").lower()
    if diagnostic:
        return "neutral", f"{source} · {channel}"
    if channel == "agent.activity":
        if status in {"blocked", "failed", "error"}:
            return "blocked", "受阻"
        if status == "partial":
            return "partial", "部分完成"
        return "activity", "进展"
    if channel == "agent.plan":
        return "plan", "下一步"
    if channel == "agent.result":
        if status in {"completed", "done"}:
            return "result", "已完成"
        if status == "partial":
            return "partial", "部分完成"
        if status in {"blocked", "failed", "error"}:
            return "blocked", "受阻"
        if status == "unreported":
            return "unreported", "未汇报"
        return "result", "结果"
    if channel == "agent.rationale":
        return "neutral", "补充说明"
    if channel == "voice.transcript":
        return "voice", "语音"
    if channel == "voice.partial":
        return "voice", "正在识别"
    if channel in {"game.action", "game.control"}:
        return "game", "实况"
    if channel in {"game.strategy", "strategy.intent"}:
        return "strategy", "公开意图"
    if channel in {"game.plan", "game.tactics"}:
        return "tactics", "战术计划"
    if channel.startswith("system."):
        return "system", channel.replace("system.", "系统 · ")
    return "neutral", _SOURCE_NAMES.get(source, source or channel)


def _snapshot_event_rows(raw: Any) -> list[Mapping[str, Any]]:
    """Tolerantly read an event list or identity-bucketed mapping of events."""
    if isinstance(raw, Mapping):
        if any(key in raw for key in ("seq", "event_id", "channel", "source", "text")):
            return [raw]
        rows: list[Mapping[str, Any]] = []
        for bucket in raw.values():
            rows.extend(_snapshot_event_rows(bucket))
        return rows
    if isinstance(raw, (list, tuple)):
        return [item for item in raw if isinstance(item, Mapping)]
    return []


def _int_field(event: Mapping[str, Any], name: str, default: int = 0) -> int:
    value = event.get(name)
    if isinstance(value, bool) or value is None:
        return default
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _all_active_events(snapshot: Mapping[str, Any]) -> list[dict[str, Any]]:
    """Union states, global recent and per-identity recent, deduped by id/seq."""
    seen_ids: set[str] = set()
    seen_seqs: set[int] = set()
    events: list[dict[str, Any]] = []
    for bucket in ("states", "recent", "agent_recent"):
        for row in _snapshot_event_rows(snapshot.get(bucket)):
            event = dict(row)
            raw_id = event.get("event_id")
            event_id = str(raw_id).strip() if raw_id is not None else ""
            raw_seq = event.get("seq")
            seq_marker: int | None = None
            if raw_seq is not None and not isinstance(raw_seq, bool):
                try:
                    seq_marker = int(raw_seq)
                except (TypeError, ValueError):
                    seq_marker = None
            duplicate = ((event_id and event_id in seen_ids)
                         or (seq_marker is not None and seq_marker in seen_seqs))
            if duplicate:
                continue
            if event_id:
                seen_ids.add(event_id)
            if seq_marker is not None:
                seen_seqs.add(seq_marker)
            events.append(event)
    return sorted(events, key=lambda e: (_int_field(e, "received_wall_ms"),
                                         _int_field(e, "seq")))


def _agent_directory_entries(snapshot: Mapping[str, Any]) -> list[dict[str, Any]]:
    """Tolerantly read `snapshot.agents` as a list, id-keyed mapping or single row."""
    raw = snapshot.get("agents")
    entries: list[dict[str, Any]] = []
    if isinstance(raw, Mapping):
        values = list(raw.values())
        if values and all(isinstance(value, Mapping) for value in values):
            for key, value in raw.items():
                item = dict(value)
                item.setdefault("agent_id", key)
                entries.append(item)
        elif any(key in raw for key in ("agent_id", "id", "name")):
            entries.append(dict(raw))
        else:
            for key, value in raw.items():
                if isinstance(value, Mapping):
                    item = dict(value)
                    item.setdefault("agent_id", key)
                    entries.append(item)
    elif isinstance(raw, (list, tuple)):
        entries = [dict(item) for item in raw if isinstance(item, Mapping)]
    return entries


def _agent_online(info: Mapping[str, Any]) -> bool | None:
    online = info.get("online")
    if isinstance(online, bool):
        return online
    presence = str(info.get("presence") or info.get("state") or "").strip().lower()
    if presence in {"online", "running", "active"}:
        return True
    if presence in {"offline", "idle", "stopped", "expired"}:
        return False
    return None


def _valid_parent(value: Any, agent_id: str) -> str | None:
    return value if valid_agent_id(value) and value != agent_id else None


def _build_agent_channels(snapshot: Mapping[str, Any],
                          events: list[dict[str, Any]]) -> tuple[AgentChannel, ...]:
    """Derive the full channel directory from snapshot.agents + all visible events.

    Never derived from the currently selected three messages.  Insertion order
    is stable (directory order first, then first event appearance) so a new
    channel appends without stealing or reordering the current selection.
    """
    order: list[str] = []
    meta: dict[str, dict[str, Any]] = {}

    def ensure(agent_id: str) -> dict[str, Any]:
        if agent_id not in meta:
            order.append(agent_id)
            meta[agent_id] = {
                "dir_name": "", "dir_title": "", "dir_fallback_title": "",
                "event_name": "", "event_name_order": (-1, -1),
                "dir_parent": None, "has_dir_parent": False,
                "event_parent": None, "online": None, "presence": "",
                "last_wall_ms": 0, "has_online": False,
            }
        return meta[agent_id]

    directory_parents: list[str] = []
    for entry in _agent_directory_entries(snapshot):
        aid = entry.get("agent_id", entry.get("id"))
        if not isinstance(aid, str) or not valid_agent_id(aid):
            continue
        info = ensure(aid)
        name = _clean_agent_name(entry.get("agent_name", entry.get("name")))
        if name:
            info["dir_name"] = name
        title = _clean_agent_name(entry.get("title"))
        if title:
            info["dir_title"] = title
        fallback_title = _clean_agent_name(entry.get("fallback_title"))
        if fallback_title:
            info["dir_fallback_title"] = fallback_title
        for key in ("parent_agent_id", "parent"):
            if key in entry:
                info["has_dir_parent"] = True
                info["dir_parent"] = _valid_parent(entry.get(key), aid)
                if info["dir_parent"] is not None and info["dir_parent"] not in directory_parents:
                    directory_parents.append(info["dir_parent"])
                break
        online = _agent_online(entry)
        if online is not None:
            info["online"] = online
            info["has_online"] = True
        presence = entry.get("presence", entry.get("state"))
        if isinstance(presence, str):
            info["presence"] = presence.strip().lower()[:32]
        try:
            info["last_wall_ms"] = max(0, int(entry.get("last_wall_ms") or 0))
        except (TypeError, ValueError):
            pass

    referenced_parents: list[str] = list(directory_parents)
    for event in events:
        cid = _agent_channel_of(event)
        if cid is None:
            continue
        if cid == LEGACY_AGENT_ID:
            info = ensure(cid)
            continue
        info = ensure(cid)
        name = _clean_agent_name(event.get("agent_name"))
        if name:
            order_token = (int(event.get("received_wall_ms", 0) or 0), int(event.get("seq", 0) or 0))
            if order_token >= info["event_name_order"]:
                info["event_name"] = name
                info["event_name_order"] = order_token
        parent = _valid_parent(event.get("parent_agent_id"), cid)
        if parent is not None:
            info["event_parent"] = parent
            if parent not in referenced_parents:
                referenced_parents.append(parent)
    # Forward reference fallback when the snapshot has no agents directory yet:
    # a referenced parent still gets a stable channel/root placeholder.
    for parent in referenced_parents:
        if parent not in meta:
            ensure(parent)

    parents: dict[str, str | None] = {}
    for cid in order:
        if cid == LEGACY_AGENT_ID:
            parents[cid] = None
            continue
        info = meta[cid]
        candidate = info["dir_parent"] if info["has_dir_parent"] else info["event_parent"]
        parents[cid] = candidate if candidate in meta and candidate != cid else None

    index = {cid: i for i, cid in enumerate(order)}
    children: dict[str, list[str]] = {cid: [] for cid in order}
    roots: list[str] = []
    for cid in order:
        parent = parents[cid]
        if parent is not None and parent in index and parent != cid:
            children[parent].append(cid)
        else:
            roots.append(cid)
    ordered: list[tuple[str, int, str]] = []
    visited: set[str] = set()

    def visit(cid: str, depth: int, root: str) -> None:
        if cid in visited:
            return
        visited.add(cid)
        ordered.append((cid, depth, root))
        for child in children[cid]:
            visit(child, depth + 1, root)

    for root in roots:
        visit(root, 0, root)
    # Malformed cycles (server rejects them) still render deterministically.
    for cid in order:
        if cid not in visited:
            visit(cid, 0, cid)

    base_names: dict[str, str] = {}
    for cid in order:
        if cid == LEGACY_AGENT_ID:
            base_names[cid] = "旧数据"
            continue
        info = meta[cid]
        # Real DSH Session title wins. Until the title provider has produced
        # one, prefer the DSH client's human fallback ("新会话" / workspace
        # basename), then the runtime display name and finally the short id.
        base_names[cid] = (info["dir_title"] or info["dir_fallback_title"]
                           or info["dir_name"] or info["event_name"]
                           or f"Agent {short_agent_id(cid)}")
    groups: dict[str, list[str]] = {}
    for cid in order:
        groups.setdefault(base_names[cid].casefold(), []).append(cid)
    display_names: dict[str, str] = {}
    for cid in order:
        base = base_names[cid]
        peers = groups[base.casefold()]
        reserved_collision = base.casefold() in {label.casefold() for label in _RESERVED_CHANNEL_LABELS}
        if cid == LEGACY_AGENT_ID or (len(peers) <= 1 and not reserved_collision):
            display_names[cid] = base
            continue
        width = 4
        longest = max(len(peer) for peer in peers)
        while width < longest:
            shorts = [peer[:width] for peer in peers]
            if len(set(shorts)) == len(shorts):
                break
            width += 1
        # Prefix the short stable id so even a maximally long duplicate name
        # that gets ellipsized in the narrow menu still disambiguates rows.
        display_names[cid] = f"{cid[:max(4, width)]} · {base}"

    result: list[AgentChannel] = []
    for cid, depth, root in ordered:
        info = meta[cid]
        if cid == LEGACY_AGENT_ID:
            result.append(AgentChannel(agent_id=cid, name=display_names[cid], parent_agent_id=None,
                                       root_agent_id=cid, depth=depth, online=None, presence="",
                                       last_wall_ms=0))
            continue
        result.append(AgentChannel(
            agent_id=cid, name=display_names[cid], parent_agent_id=parents[cid],
            root_agent_id=root, depth=depth,
            online=info["online"] if info["has_online"] else None,
            presence=info["presence"], last_wall_ms=info["last_wall_ms"],
        ))
    return tuple(result)


def _is_auto_runtime(event: Mapping[str, Any]) -> bool:
    data = event.get("data") if isinstance(event.get("data"), dict) else {}
    return data.get("origin") == "runtime_watchdog"


def _status(event: Mapping[str, Any]) -> str:
    data = event.get("data") if isinstance(event.get("data"), dict) else {}
    return str(data.get("status") or "").lower()


def _agent_feed(events: list[dict[str, Any]], now_ms: int) -> list[dict[str, Any]]:
    """Three-slot rolling feed of actual public Agent messages.

    A new real report retires only the oldest slot: [A, B] + C -> [B, C].
    This is true for progress, plans and terminal results alike, across task
    initialization too. Runtime watchdog pulses are liveness only: they never
    occupy, replace, evict or clear any slot while real reports exist.
    """
    semantic = [e for e in events if _agent_channel_of(e) is not None
                and e.get("channel") in _AGENT_PRIMARY]
    reports: list[dict] = []
    automatic: list[dict] = []
    for event in semantic:
        origin = (event.get("data") or {}).get("origin") if isinstance(event.get("data"), dict) else None
        if origin == "explicit_report":
            reports.append(event)
        elif _is_auto_runtime(event):
            # Automatic *terminal* outcomes (the honest "未汇报" fallback) are
            # real visible results. Generic runtime activity pulses are only
            # liveness and never enter the rolling message queue.
            if event.get("channel") == "agent.result" or _status(event) in _TERMINAL_STATUSES:
                reports.append(event)
            else:
                automatic.append(event)
    reports.sort(key=lambda e: (_int_field(e, "received_wall_ms"), _int_field(e, "seq")))
    latest_auto = _pick_watchdog(automatic)
    base: list[dict] = []
    if reports:
        # Only a real report advances the two-slot queue. No epoch reset and no
        # watchdog substitution: one new real report evicts exactly one old.
        base = reports[-_AGENT_MAX_MESSAGES:]
    else:
        # No real report is active: show the honest generic fallback. When
        # reports exist the automatic candidate is carried separately as
        # PanelView.watchdog so the motion layer can admit each refreshed
        # occurrence once, without ever wiping real history.
        # Legacy/subagent states from older bridge versions are never revived.
        base = [latest_auto] if latest_auto is not None else []
    voice: list[dict] = []
    for event in events:
        if event.get("channel") not in {"voice.transcript", "voice.partial"}:
            continue
        age = now_ms - int(event.get("received_wall_ms", now_ms))
        if 0 <= age <= _VOICE_FRESH_MS and str(event.get("text") or "").strip():
            voice.append(event)
    combined = sorted(base + voice, key=lambda e: (_int_field(e, "received_wall_ms"),
                                                    _int_field(e, "seq")))
    return combined[-_AGENT_MAX_MESSAGES:] if len(combined) > _AGENT_MAX_MESSAGES else combined


def _watchdog_rank(event: Mapping[str, Any]) -> tuple[int, int]:
    last_seen = event.get("last_seen_wall_ms")
    if last_seen is None:
        last_seen = event.get("received_wall_ms")
    return (_int_field({"value": last_seen}, "value"), _int_field(event, "seq"))


def _pick_watchdog(events: list[dict[str, Any]]) -> dict[str, Any] | None:
    """Single selection rule shared by fallback messages and PanelView.watchdog."""
    return max(events, key=_watchdog_rank, default=None)


def _latest_watchdog_event(events: list[dict[str, Any]]) -> dict[str, Any] | None:
    """Latest generic runtime pulse (not the honest terminal 'unreported')."""
    automatic = [e for e in events if _agent_channel_of(e) is not None
                 and e.get("channel") in _AGENT_PRIMARY and _is_auto_runtime(e)
                 and e.get("channel") != "agent.result" and _status(e) not in _TERMINAL_STATUSES]
    return _pick_watchdog(automatic)


def _fresh_voice(event: Mapping[str, Any], now_ms: int) -> bool:
    if event.get("channel") not in {"voice.transcript", "voice.partial"}:
        return False
    if not str(event.get("text") or "").strip():
        return False
    age = now_ms - int(event.get("received_wall_ms", now_ms))
    return 0 <= age <= _VOICE_FRESH_MS


def _selected_events(events: list[dict[str, Any]], mode: str, now_ms: int) -> list[dict[str, Any]]:
    if mode == "agent":
        return _agent_feed(events, now_ms)
    if mode == "reasoning":
        allowed = {"game.strategy", "strategy.intent", "game.plan", "game.tactics"}
        picked = [e for e in events if e.get("channel") in allowed or _fresh_voice(e, now_ms)]
        return picked[-_REASONING_MAX_MESSAGES:]
    if mode == "game":
        picked = [e for e in events if str(e.get("channel", "")).startswith("game.")]
        return picked[-_GAME_MAX_MESSAGES:]
    if mode == "concise":
        picked = [e for e in events if e.get("channel") != "agent.rationale"
                  and not str(e.get("channel", "")).startswith("system.")
                  and (not str(e.get("channel", "")).startswith("voice.") or _fresh_voice(e, now_ms))]
        # Concise is a single headline, not a compact version of the full feed.
        # Ignore generic liveness pulses whenever any actual public message is
        # available; keep the heartbeat only as a last-resort empty-state line.
        substantive = [
            e for e in picked
            if not (_is_auto_runtime(e) and e.get("channel") != "agent.result"
                    and _status(e) not in _TERMINAL_STATUSES)
        ]
        return (substantive or picked)[-_CONCISE_MAX_MESSAGES:]
    # Debug is the only diagnostic surface: include everything public, oldest first.
    return events[-_DEBUG_MAX_MESSAGES:]


def _message_from_event(event: Mapping[str, Any], now_ms: int, *, diagnostic: bool = False,
                        limit: int = _MAX_SUMMARY_CHARS, agent_name: str | None = None) -> PanelMessage | None:
    text = _message_text(event, limit=limit)
    if not text:
        return None
    tone, label = _tone_label(event, diagnostic=diagnostic)
    received = int(event.get("received_wall_ms", now_ms))
    auto_generic = _is_auto_runtime(event) and event.get("channel") != "agent.result" and _status(event) not in _TERMINAL_STATUSES
    base_key = str(event.get("event_id") or event.get("seq") or received)
    key = base_key
    agent_id = _event_agent_id(event)
    entrance = received
    display_received = received
    if auto_generic:
        # Every accepted dedupe refresh gets a strictly newer last_seen from
        # the store. It is the same visible occurrence while still on screen,
        # and a fresh occurrence after it has been rotated out.
        occurrence_seen = int(event.get("last_seen_wall_ms") or received)
        if agent_id == LEGACY_AGENT_ID:
            key = f"watchdog:{int(event.get('seq', 0))}:{occurrence_seen}"
        else:
            key = _watchdog_key(agent_id, int(event.get("seq", 0)), occurrence_seen)
        entrance = occurrence_seen
        # Raw snapshots are stateless: keep the original received time/age.
        # The occurrence's last_seen only marks its key and entrance origin;
        # visible elapsed time always derives from the durable original
        # receipt, so a dedupe refresh cannot reset the timer to "刚刚".
    elif agent_id != LEGACY_AGENT_ID:
        # Stable cache/queue key contains the durable identity, never its name.
        key = _message_key(agent_id, base_key)
    shown_name = _clean_agent_name(agent_name) or _clean_agent_name(event.get("agent_name"))
    if agent_id != LEGACY_AGENT_ID and not shown_name:
        shown_name = f"Agent {short_agent_id(agent_id)}"
    parent = _valid_parent(event.get("parent_agent_id"), agent_id) if agent_id != LEGACY_AGENT_ID else None
    return PanelMessage(
        key=key, seq=int(event.get("seq", 0)),
        source=str(event.get("source") or ""), channel=str(event.get("channel") or ""),
        label=label, text=text, paragraphs=_paragraphs(text), received_wall_ms=display_received,
        age_ms=max(0, now_ms - display_received), tone=tone, status=_status(event),
        origin=str((event.get("data") or {}).get("origin") or ""),
        entrance_wall_ms=entrance,
        agent_id=agent_id, agent_name=shown_name, parent_agent_id=parent,
    )


def channel_views_from_snapshot(snapshot: Mapping[str, Any], *, now_wall_ms: int | None = None,
                                mode_override: str | None = None,
                                presentation: Mapping[str, Any] | None = None) -> dict[str, PanelView]:
    """Build the independent candidate view of `*` and every Agent channel.

    Identity filtering happens *before* the mode feed trims to its capacity,
    so one Agent's newer reports can never push another Agent's own cards out.
    The `*` overview is its own complete queue built by the original rules.
    """
    now_ms = _now_ms() if now_wall_ms is None else int(now_wall_ms)
    sources = snapshot.get("sources") or {}
    online = sum(bool((info or {}).get("online")) for info in sources.values())
    pres = presentation if presentation is not None else (snapshot.get("presentation") or {})
    mode = mode_override or str(pres.get("mode") or "agent")
    if mode not in MODE_LABELS or mode not in available_modes():
        mode = "agent"
    events = _all_active_events(snapshot)
    channels = _build_agent_channels(snapshot, events)
    names = {channel.agent_id: channel.name for channel in channels}
    show_names = len(channels) > 1
    raw_current = snapshot.get("current_session")
    current_id: str | None = None
    current_revision = 0
    if isinstance(raw_current, Mapping):
        candidate = raw_current.get("agent_id")
        if valid_agent_id(candidate) and any(channel.agent_id == candidate for channel in channels):
            current_id = candidate
        try:
            current_revision = max(0, int(raw_current.get("revision") or 0))
        except (TypeError, ValueError):
            current_revision = 0
    diagnostic = mode == "debug"
    clean_status = (f"● DEBUG  ·  {online} 源  ·  seq {int(snapshot.get('seq', 0))}" if diagnostic
                    else f"● {online} 源  ·  {int(snapshot.get('seq', 0))}")

    def build(selected: list[dict[str, Any]], watchdog_event: dict[str, Any] | None,
              selected_agent_id: str) -> PanelView:
        messages: list[PanelMessage] = []
        for event in selected:
            aid = _event_agent_id(event)
            message = _message_from_event(
                event, now_ms, diagnostic=diagnostic,
                limit=MAX_TEXT_CHARS if diagnostic else _MAX_SUMMARY_CHARS,
                agent_name=names.get(aid) if aid != LEGACY_AGENT_ID else None,
            )
            if message is not None:
                messages.append(message)
        watchdog_message = None
        if watchdog_event is not None:
            waid = _event_agent_id(watchdog_event)
            watchdog_message = _message_from_event(
                watchdog_event, now_ms,
                agent_name=names.get(waid) if waid != LEGACY_AGENT_ID else None,
            )
        return PanelView(status=clean_status, seq=int(snapshot.get("seq", 0)), mode=mode,
                         messages=tuple(messages), watchdog=watchdog_message,
                         agent_channels=channels, selected_agent_id=selected_agent_id,
                         show_agent_names=show_names,
                         dsh_current_agent_id=current_id,
                         dsh_current_revision=current_revision)

    overview_selected = _selected_events(events, mode, now_ms)
    overview_watchdog = _latest_watchdog_event(events) if mode == "agent" else None
    views: dict[str, PanelView] = {"*": build(overview_selected, overview_watchdog, "*")}
    if mode != "agent":
        return views
    for channel in channels:
        cid = channel.agent_id
        filtered = [event for event in events if _agent_channel_of(event) == cid]
        views[cid] = build(_agent_feed(filtered, now_ms), _latest_watchdog_event(filtered), cid)
    return views


def view_from_snapshot(snapshot: Mapping[str, Any], *, now_wall_ms: int | None = None,
                       mode_override: str | None = None,
                       presentation: Mapping[str, Any] | None = None,
                       selected_agent_id: str = "*",
                       agent_channel: str | None = None) -> PanelView:
    if agent_channel is not None:
        # Friendly alias for callers that name the selected Agent channel.
        selected_agent_id = agent_channel
    views = channel_views_from_snapshot(snapshot, now_wall_ms=now_wall_ms,
                                        mode_override=mode_override, presentation=presentation)
    overview = views["*"]
    # With zero/one actual Agent channel there is nothing to switch: old
    # two-button, label-free appearance and the legacy `*` queue stay intact.
    if (len(overview.agent_channels) > 1 and isinstance(selected_agent_id, str)
            and selected_agent_id != "*" and selected_agent_id in views):
        return views[selected_agent_id]
    return overview


# ------------------------------------------------------------------ animation


_ANIM_LEAD_MS = 60
_ANIM_SEGMENT_MS = 260
_ANIM_GAP_MS = 90
_ANIM_BUDGET_MS = 1500
# At or above this opacity the 8-bit alpha LUT is the identity for every
# channel value. Treating that visual-complete tail as fully opaque is
# pixel-identical and lets the animation clock stop a little early.
ALPHA_FULL_THRESHOLD = 254.5 / 255.0


@lru_cache(maxsize=256)
def paragraph_schedule(paragraphs: tuple[str, ...]) -> tuple[tuple[int, int], ...]:
    """Return (start_ms, duration_ms) for each paragraph's fade-in-and-settle.

    Each complete sentence arrives as a readable unit (no eye-chasing
    per-character typing): ease-out fade plus a 6 px rise over 260 ms, with a
    short gap before the next sentence.  The whole entrance is budgeted to at
    most 1.5 s; any remaining paragraphs settle immediately when it expires.
    """
    schedule: list[tuple[int, int]] = []
    cursor = _ANIM_LEAD_MS
    budget_end = _ANIM_LEAD_MS + _ANIM_BUDGET_MS
    for _ in paragraphs:
        start = min(cursor, budget_end)
        remaining = max(0, budget_end - start)
        schedule.append((start, min(_ANIM_SEGMENT_MS, remaining)))
        cursor += _ANIM_SEGMENT_MS + _ANIM_GAP_MS
    return tuple(schedule)


@lru_cache(maxsize=256)
def message_animation_ms(message: PanelMessage) -> int:
    schedule = paragraph_schedule(message.paragraphs)
    return schedule[-1][0] + schedule[-1][1] if schedule else 0


def _animation_origin(message: PanelMessage) -> int:
    return int(message.entrance_wall_ms or message.received_wall_ms)


def animation_frame(view: PanelView, now_wall_ms: int) -> PanelView:
    """Return a per-frame view while any newly received message is animating.

    The live shell's snapshot thread calls this at ~20 Hz.  `animation_ms` is
    the only field that changes per frame, which makes the layered overlay
    repaint smoothly.  Once finished the value settles to 0 (static view).
    """
    reduced = os.environ.get("AGENT_PANEL_REDUCED_MOTION", "").strip().lower() in {"1", "true", "yes", "on"}
    if reduced or view.mode == "debug" or view.collapsed or view.docked_edge:
        return replace(view, animation_ms=0) if view.animation_ms else view
    active = False
    for message in view.messages:
        elapsed = int(now_wall_ms) - _animation_origin(message)
        if elapsed < message_animation_ms(message):
            active = True
            break
    if not active:
        return replace(view, animation_ms=0) if view.animation_ms else view
    return replace(view, animation_ms=int(now_wall_ms))


def fade_opacity(age_s: float, *, hold_s: float = 1.5, fade_s: float = 7.0, floor: float = 0.08) -> float:
    """Legacy age-fade curve retained for external callers.

    The current concise renderer deliberately does not fade: once text dimmed
    below high contrast it became unreadable. The card stays fully opaque until
    a newer substantive message replaces it.
    """
    if age_s <= hold_s:
        return 1.0
    return max(floor, 1.0 - (age_s - hold_s) / max(0.1, fade_s) * (1.0 - floor))


def format_relative_age(age_ms: int) -> str:
    """Format an age in the largest whole unit below one year.

    Thresholds: <1s 刚刚, <1min seconds, <1h minutes, <24h hours, <30d days,
    <365d months (30-day months), then years. Values are floored, so a unit
    changes only after a full next unit has elapsed.
    """
    age_s = max(0, int(age_ms)) // 1000
    if age_s < 1:
        return "刚刚"
    if age_s < 60:
        return f"{age_s} 秒前"
    if age_s < 3600:
        return f"{age_s // 60} 分钟前"
    if age_s < 86_400:
        return f"{age_s // 3600} 小时前"
    days = age_s // 86_400
    if days < 30:
        return f"{days} 天前"
    if days < 365:
        return f"{days // 30} 个月前"
    return f"{days // 365} 年前"


# ------------------------------------------------------------------ rendering


_TONES: dict[str, tuple[int, int, int]] = {
    "activity": SKY_BLUE, "plan": SKY_LIGHT, "result": SKY_CYAN,
    "partial": (255, 196, 120), "blocked": (255, 139, 139), "unreported": (255, 139, 139),
    "voice": (165, 183, 255), "game": (79, 176, 254), "strategy": (155, 175, 255),
    "tactics": SKY_LIGHT, "system": (135, 148, 170), "neutral": (160, 182, 210),
}


@lru_cache(maxsize=1024)
def _wrap_text(text: str, font, max_width: int) -> tuple[str, ...]:
    """Wrap by measured glyph width; cached as a reusable layout asset."""
    lines: list[str] = []
    current = ""
    for char in str(text):
        if char == "\n":
            if current:
                lines.append(current.rstrip())
                current = ""
            continue
        candidate = current + char
        if current and font.getlength(candidate) > max_width:
            lines.append(current.rstrip())
            current = char.lstrip()
        else:
            current = candidate
    if current.strip():
        lines.append(current.rstrip())
    return tuple(lines or [""])


def _clamp01(value: float) -> float:
    return max(0.0, min(1.0, value))


def _dim(rgb: tuple[int, int, int], opacity: float, backdrop: tuple[int, int, int] = (35, 35, 37)) -> tuple[int, int, int]:
    strength = 0.34 + 0.66 * _clamp01(opacity)
    return tuple(int(backdrop[i] + (rgb[i] - backdrop[i]) * strength) for i in range(3))  # type: ignore[return-value]


def _draw_timeline(draw: ImageDraw.ImageDraw, view: PanelView, width: int, height: int,
                   start_y: int | None = None, tail_newer: bool = False) -> int:
    white = TEXT_LIGHT
    muted_rgb = TEXT_MUTED
    label_f = load_font("msyhbd.ttc", 20)
    meta_f = load_font("msyh.ttc", 18)
    body_f = load_font("msyh.ttc", 26)
    x0, x1 = FEED_CARD_SIDE_INSET, width - FEED_CARD_SIDE_INSET
    body_x = 74
    right_pad = 58
    text_width = width - body_x - right_pad
    line_h = 34
    # Headerless, footerless feed. Controls live in another window, so there
    # is no 82px top strip reserving their old space anymore.
    top_limit, bottom_limit = (FEED_TOP_PADDING if start_y is None else int(start_y)), height - FEED_BOTTOM_PADDING
    available = bottom_limit - top_limit
    card_pad_top, meta_h, gap, card_pad_bottom, gap_between = 14, 21, 6, 14, 10

    # Wrap first, then keep as many newest messages as fit without shrinking text.
    prepared: list[dict[str, Any]] = []
    for message in view.messages:
        wrapped = [list(_wrap_text(paragraph, body_f, text_width)) for paragraph in message.paragraphs]
        prepared.append({"message": message, "wrapped": wrapped})

    def total_height(item: dict[str, Any]) -> int:
        count = sum(len(lines) for lines in item["wrapped"])
        return card_pad_top + meta_h + gap + count * line_h + card_pad_bottom

    while len(prepared) > 1 and sum(total_height(item) for item in prepared) + gap_between * (len(prepared) - 1) > available:
        prepared.pop(0)
    if not prepared:
        return top_limit
    # Even one very long message must fit: cap whole lines and mark the trim.
    item = prepared[0]
    max_lines = max(1, (available - card_pad_top - meta_h - gap - card_pad_bottom) // line_h)
    all_lines = [(pi, li, line) for pi, lines in enumerate(item["wrapped"]) for li, line in enumerate(lines)]
    if len(all_lines) > max_lines and len(prepared) == 1:
        overflow = len(all_lines) - max_lines
        drop_paragraph_indices = set()
        for pi, li, line in reversed(all_lines):
            if overflow <= 0:
                break
            # Trim from the tail, leaving an ellipsis on the final visible line.
            if li == len(item["wrapped"][pi]) - 1:
                item["wrapped"][pi].pop()
                overflow -= 1
                if not item["wrapped"][pi]:
                    drop_paragraph_indices.add(pi)
        item["wrapped"] = [lines for pi, lines in enumerate(item["wrapped"]) if pi not in drop_paragraph_indices]
        # Ensure a visible ellipsis on the last paragraph that remains.
        if item["wrapped"]:
            last_lines = item["wrapped"][-1]
            if last_lines:
                last_lines[-1] = last_lines[-1].rstrip("…") + "…"

    y = top_limit
    newest_index = len(prepared) - 1
    for index, item in enumerate(prepared):
        message: PanelMessage = item["message"]
        tone_rgb = _TONES.get(message.tone, _TONES["neutral"])
        is_newest = index == newest_index and not tail_newer
        opacity = 1.0
        older_dim = 1.0 if is_newest else 0.88
        card_h = total_height(item)
        card_bottom = y + card_h
        # Subtle message card; older messages recede just slightly.
        fill_rgb = (40, 42, 47) if is_newest else (30, 32, 36)
        # Glass cards: deliberately translucent so the transparent outer
        # window lets the desktop show through. Raised only enough to keep
        # near-white text readable over bright backgrounds.
        draw.rounded_rectangle((x0, y, x1, card_bottom), radius=18,
                               fill=(*fill_rgb, 190 if is_newest else 170),
                               outline=(*_dim(tone_rgb, opacity * (0.48 if is_newest else 0.25)), 255), width=1)
        elapsed = None
        if view.animation_ms > 0:
            elapsed = view.animation_ms - _animation_origin(message)
        animation_total = message_animation_ms(message)
        is_animating = elapsed is not None and 0 <= elapsed < animation_total
        rail_top, rail_bottom = y + 18, card_bottom - 18
        if is_animating:
            # The accent rail itself fills downward, reinforcing the flow of
            # new information without perpetual looping motion.
            overall = _clamp01(elapsed / max(1, animation_total))
            raised = 1.0 - (1.0 - overall) ** 3
            filled_to = rail_top + (rail_bottom - rail_top) * raised
            if int(round(filled_to)) - rail_top >= 2:
                draw.rounded_rectangle((48, rail_top, 53, int(round(filled_to))), radius=2,
                                       fill=(*_dim(tone_rgb, opacity * older_dim), 255))
            else:
                draw.ellipse((48, rail_top, 53, rail_top + 5), fill=(*_dim(tone_rgb, opacity * older_dim), 255))
        else:
            draw.rounded_rectangle((48, rail_top, 53, rail_bottom), radius=2,
                                   fill=(*_dim(tone_rgb, opacity * older_dim), 255))
        label_color = _dim(tone_rgb, opacity * older_dim)
        meta_center = y + card_pad_top + meta_h // 2
        draw.text((70, meta_center), message.label, font=label_f, fill=(*label_color, 255), anchor="lm")
        age_text = format_relative_age(message.age_ms)
        # The transient chooser occupies the top-right strip; hide only the
        # covered meta labels while it is open instead of clipping them.
        hide_meta = (view.menu_open or view.channel_menu_open) and index == 0
        if view.show_agent_names and not hide_meta and message.agent_id != LEGACY_AGENT_ID and message.agent_name:
            # Light identity label lives strictly between the tone label and
            # the freshness label. It is ellipsized inside that budget, so it
            # can never move the age or squeeze the message body.
            label_w = draw.textlength(message.label, font=label_f)
            age_w = draw.textlength(age_text, font=meta_f)
            age_left = (x1 - 26) - age_w
            name_left = 70 + label_w + 10
            name_right = age_left - 8
            max_name_w = int(name_right - name_left)
            if max_name_w >= 18:
                shown_name = fit_text(draw, message.agent_name, meta_f, max_name_w)
                if shown_name and shown_name != "…":
                    draw.text((name_right, meta_center), shown_name, font=meta_f,
                              fill=(*_dim((166, 188, 220), opacity * older_dim), 255), anchor="rm")
        if not hide_meta:
            draw.text((x1 - 26, meta_center), age_text, font=meta_f,
                      fill=(*_dim(muted_rgb, opacity * older_dim), 255), anchor="rm")

        body_top = y + card_pad_top + meta_h + gap
        text_color = _dim(white, opacity * (1.0 if is_newest else 0.92))
        schedule = paragraph_schedule(message.paragraphs)
        line_cursor = 0
        active_caret: tuple[float, float] | None = None
        for p_index, lines in enumerate(item["wrapped"]):
            start, duration = schedule[p_index] if p_index < len(schedule) else (0, 0)
            if elapsed is None or duration <= 0 or elapsed >= start + duration:
                alpha, offset_y, revealing = 1.0, 0, False
            elif elapsed < start:
                # Between sentences: a quiet static caret marks where the next
                # complete sentence will arrive. It never blinks or loops.
                if active_caret is None and elapsed >= 0:
                    active_caret = (float(body_x), body_top + line_cursor * line_h + line_h / 2)
                break
            else:
                progress = _clamp01((elapsed - start) / max(1, duration))
                eased = 1.0 - (1.0 - progress) ** 3
                alpha, offset_y, revealing = eased, int(round((1.0 - eased) * 6)), True
            glyph_alpha = int(round(255 * alpha))
            if glyph_alpha > 0:
                for line_index, line in enumerate(lines):
                    center_y = body_top + (line_cursor + line_index) * line_h + line_h / 2 + offset_y
                    draw.text((body_x, center_y), line, font=body_f, fill=(*text_color, glyph_alpha), anchor="lm")
            if revealing:
                last_center = body_top + (line_cursor + len(lines) - 1) * line_h + line_h / 2 + offset_y
                active_caret = (body_x + draw.textlength(lines[-1], font=body_f), last_center)
                line_cursor += len(lines)
                break
            line_cursor += len(lines)
        if active_caret is not None:
            cx, cy = active_caret
            # Static accent caret while paragraphs are arriving; gone at rest.
            draw.rounded_rectangle((cx + 4, cy - 13, cx + 7, cy + 13), radius=1,
                                   fill=(*_dim(tone_rgb, max(0.72, opacity)), 255))
        y = card_bottom + gap_between
    return y - gap_between


_CONCISE_PAD_Y = 15
_CONCISE_LINE_H = 34
_CONCISE_BODY_SIZE = 26
_CONCISE_MAX_LINES = 2
_CONCISE_BODY_X = FEED_CARD_SIDE_INSET + 42
_CONCISE_RIGHT_PAD = 34


@lru_cache(maxsize=256)
def _concise_layout(text: str, width: int) -> tuple[tuple[str, ...], int, bool]:
    body_f = load_font("msyh.ttc", _CONCISE_BODY_SIZE)
    text_width = max(80, width - _CONCISE_BODY_X - _CONCISE_RIGHT_PAD)
    lines = list(_wrap_text(text, body_f, text_width))
    truncated = len(lines) > _CONCISE_MAX_LINES
    if truncated:
        lines = lines[:_CONCISE_MAX_LINES]
    return tuple(lines), _CONCISE_PAD_Y * 2 + len(lines) * _CONCISE_LINE_H, truncated


def _concise_natural_height(message: PanelMessage, width: int) -> int:
    return _concise_layout(message.text, width)[1]


def _draw_concise_card(draw: ImageDraw.ImageDraw, message: PanelMessage, width: int, top: int) -> int:
    x0, x1 = FEED_CARD_SIDE_INSET, width - FEED_CARD_SIDE_INSET
    body_f = load_font("msyh.ttc", _CONCISE_BODY_SIZE)
    text_width = max(80, width - _CONCISE_BODY_X - _CONCISE_RIGHT_PAD)
    lines, card_h, truncated = _concise_layout(message.text, width)
    lines = list(lines)
    if truncated:
        lines[-1] = fit_text(draw, lines[-1] + "…", body_f, text_width)
    card_bottom = top + card_h
    tone_rgb = _TONES.get(message.tone, _TONES["neutral"])
    draw.rounded_rectangle(
        (x0, top, x1, card_bottom), radius=18,
        fill=(40, 42, 47, 205),
        outline=(*tone_rgb, 180), width=1,
    )
    draw.rounded_rectangle(
        (48, top + _CONCISE_PAD_Y, 53, card_bottom - _CONCISE_PAD_Y), radius=2,
        fill=(*tone_rgb, 255),
    )
    for index, line in enumerate(lines):
        center_y = top + _CONCISE_PAD_Y + index * _CONCISE_LINE_H + _CONCISE_LINE_H // 2
        draw.text((_CONCISE_BODY_X, center_y), line, font=body_f,
                  fill=(*TEXT_LIGHT, 255), anchor="lm")
    return card_h


def _draw_concise(draw: ImageDraw.ImageDraw, view: PanelView, width: int, height: int) -> None:
    """Draw the settled concise stack: up to three compact cards at rest.

    The newest card stays at full contrast indefinitely. Older cards can
    briefly remain in this stack during the shared retention window before
    fading; concise motion uses the same compact card layers via `_motion_layers`.
    """
    y = FEED_TOP_PADDING
    for message in view.messages:
        card_h = _draw_concise_card(draw, message, width, y)
        y += card_h + 10


_DEBUG_TEXT_X = 74
_DEBUG_TEXT_RIGHT = 58
_DEBUG_TOP = 22
_DEBUG_BOTTOM = 20
_DEBUG_TOKEN_RE = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_./:@+\-]*|\s+|.", re.DOTALL)
_DEBUG_CLOSING_PUNCTUATION = frozenset("，。！？；：、）】》」』〉〕,.!?;:%)]}")


@dataclass(frozen=True)
class _DebugMetrics:
    meta_size: int
    meta_h: int
    body_size: int
    line_h: int
    pad_top: int
    pad_bottom: int
    meta_gap: int
    gap: int

    @property
    def base_height(self) -> int:
        return self.pad_top + self.meta_h + self.meta_gap + self.line_h + self.pad_bottom


_DEBUG_NORMAL = _DebugMetrics(meta_size=15, meta_h=18, body_size=18, line_h=22,
                              pad_top=4, pad_bottom=4, meta_gap=2, gap=4)
_DEBUG_COMPACT = _DebugMetrics(meta_size=14, meta_h=16, body_size=17, line_h=20,
                               pad_top=4, pad_bottom=4, meta_gap=1, gap=4)


@dataclass(frozen=True)
class DebugCardLayout:
    message: PanelMessage
    top: int
    bottom: int
    lines: tuple[str, ...]
    natural_lines: int
    hidden_chars: int


@dataclass(frozen=True)
class DebugLayout:
    cards: tuple[DebugCardLayout, ...]
    metrics: _DebugMetrics
    text_x: int
    text_width: int


@lru_cache(maxsize=512)
def _wrap_debug_text(text: str, font, max_width: int) -> tuple[str, ...]:
    """Pixel wrap with ASCII word tokens and per-character CJK wrapping."""
    lines: list[str] = []
    leading_space: list[bool] = []
    current = ""
    current_leading_space = False
    pending_space = False

    def push(line: str, had_leading_space: bool) -> None:
        lines.append(line.rstrip())
        leading_space.append(had_leading_space)

    for token in _DEBUG_TOKEN_RE.findall(str(text)):
        if token.isspace():
            pending_space = bool(current)
            continue
        separator = " " if pending_space and current else ""
        candidate = current + separator + token
        if font.getlength(candidate) <= max_width:
            current = candidate
            pending_space = False
            continue
        break_had_space = pending_space
        if current:
            push(current, current_leading_space)
            current = ""
        current_leading_space = bool(lines) and break_had_space
        pending_space = False
        if font.getlength(token) <= max_width:
            current = token
        else:
            chunks = _wrap_text(token, font, max_width)
            for chunk in chunks[:-1]:
                push(chunk, current_leading_space)
                current_leading_space = False
            current = chunks[-1] if chunks else ""
    if current:
        push(current, current_leading_space)
    # Do not strand closing punctuation at the start of a new line. Move
    # the preceding glyph down with it only when the moved pair still fits.
    for index in range(1, len(lines)):
        if lines[index] and lines[index][0] in _DEBUG_CLOSING_PUNCTUATION:
            previous = lines[index - 1].rstrip()
            if previous:
                space = " " if leading_space[index] else ""
                moved = previous[-1] + space + lines[index]
                raw_shortened = previous[:-1]
                shortened = raw_shortened.rstrip()
                if shortened and font.getlength(moved) <= max_width:
                    lines[index - 1] = shortened
                    lines[index] = moved
                    leading_space[index] = raw_shortened.endswith(" ")
    # Avoid a two-glyph tail: rebalance a very short final line by moving
    # complete glyphs down from the previous line while they still fit.
    while len(lines) > 1 and lines[-1] and font.getlength(lines[-1]) < max_width * 0.25:
        previous = lines[-2].rstrip()
        if len(previous) <= 1 or previous[-1] in _DEBUG_CLOSING_PUNCTUATION:
            break
        space = " " if leading_space[-1] else ""
        candidate = previous[-1] + space + lines[-1]
        if font.getlength(candidate) > max_width:
            break
        raw_shortened = previous[:-1]
        lines[-2] = raw_shortened.rstrip()
        lines[-1] = candidate
        leading_space[-1] = raw_shortened.endswith(" ")
    # A rebalanced tail may not start with closing punctuation either; try
    # once more now that its width has changed.
    for index in range(1, len(lines)):
        if lines[index] and lines[index][0] in _DEBUG_CLOSING_PUNCTUATION:
            previous = lines[index - 1].rstrip()
            if previous:
                space = " " if leading_space[index] else ""
                moved = previous[-1] + space + lines[index]
                raw_shortened = previous[:-1]
                shortened = raw_shortened.rstrip()
                if shortened and font.getlength(moved) <= max_width:
                    lines[index - 1] = shortened
                    lines[index] = moved
                    leading_space[index] = raw_shortened.endswith(" ")
    return tuple(lines or [""])


def _debug_visible_chars(text: str) -> int:
    return sum(1 for char in text if not char.isspace())


def _debug_trim_line(line: str, hidden_chars: int, font, max_width: int) -> tuple[str, int]:
    """Trim one final line for the suffix and count every glyph it removed."""
    original = line.rstrip()
    reported = hidden_chars
    while True:
        suffix = f" … 余{reported}字"
        available = max_width - font.getlength(suffix)
        trimmed = original
        while trimmed and font.getlength(trimmed) > available:
            trimmed = trimmed[:-1].rstrip()
        removed = _debug_visible_chars(original) - _debug_visible_chars(trimmed)
        updated = hidden_chars + removed
        if updated == reported:
            return trimmed + suffix, reported
        reported = updated


def _debug_attention(message: PanelMessage) -> int:
    if message.status in {"blocked", "failed", "error", "unreported"}:
        return 2
    if message.status == "partial":
        return 1
    return 0


def _debug_layout(view: PanelView, width: int, height: int) -> DebugLayout:
    """Compute the debug cards and their most useful visible body lines.

    Every one of the latest nine events gets its metadata line and at least
    one complete wrapped body line. Remaining whole-line height is allocated
    round-robin, prioritising attention states and then newer messages.
    """
    messages = tuple(view.messages[-_DEBUG_MAX_MESSAGES:])
    text_width = max(80, int(width) - _DEBUG_TEXT_X - _DEBUG_TEXT_RIGHT)
    if not messages:
        return DebugLayout(cards=(), metrics=_DEBUG_NORMAL, text_x=_DEBUG_TEXT_X,
                           text_width=text_width)
    count = len(messages)
    metrics = _DEBUG_NORMAL
    for candidate in (_DEBUG_NORMAL, _DEBUG_COMPACT):
        metrics = candidate
        used = _DEBUG_TOP + _DEBUG_BOTTOM + count * candidate.base_height + (count - 1) * candidate.gap
        if used <= height:
            break
    body_font = load_font("msyh.ttc", metrics.body_size)
    wrapped = [_wrap_debug_text(message.text, body_font, text_width) for message in messages]
    allocated = [1] * count
    base_total = count * metrics.base_height + (count - 1) * metrics.gap
    spare = int(height) - _DEBUG_TOP - _DEBUG_BOTTOM - base_total
    extra_lines = max(0, spare // metrics.line_h)
    while extra_lines > 0:
        candidates = [index for index in range(count) if allocated[index] < len(wrapped[index])]
        if not candidates:
            break
        candidates.sort(key=lambda index: (_debug_attention(messages[index]), index), reverse=True)
        for index in candidates:
            if extra_lines <= 0:
                break
            allocated[index] += 1
            extra_lines -= 1
    cards: list[DebugCardLayout] = []
    top = _DEBUG_TOP
    for index, message in enumerate(messages):
        natural = wrapped[index]
        visible_count = min(len(natural), allocated[index])
        visible = list(natural[:visible_count])
        hidden_chars = 0
        if visible_count < len(natural):
            shown_chars = _debug_visible_chars("".join(visible))
            hidden_chars = max(1, _debug_visible_chars(message.text) - shown_chars)
            visible[-1], hidden_chars = _debug_trim_line(
                visible[-1], hidden_chars, body_font, text_width)
        card_h = (metrics.pad_top + metrics.meta_h + metrics.meta_gap
                  + len(visible) * metrics.line_h + metrics.pad_bottom)
        cards.append(DebugCardLayout(message=message, top=top, bottom=top + card_h,
                                     lines=tuple(visible), natural_lines=len(natural),
                                     hidden_chars=hidden_chars))
        top += card_h + metrics.gap
    return DebugLayout(cards=tuple(cards), metrics=metrics, text_x=_DEBUG_TEXT_X,
                       text_width=text_width)


def _debug_clock(received_wall_ms: int) -> str:
    try:
        return time.strftime("%H:%M:%S", time.localtime(int(received_wall_ms) / 1000))
    except (OverflowError, OSError, ValueError):
        return ""


def _debug_inline(value: object) -> str:
    """Keep user-supplied metadata on one clamped line (protocol is permissive)."""
    return " ".join(str(value or "").split())


def _debug_tone(message: PanelMessage) -> tuple[int, int, int]:
    if message.origin == "runtime_watchdog":
        return _TONES["system"]
    if message.status in {"blocked", "failed", "error", "unreported"}:
        return _TONES["blocked"]
    if message.status == "partial":
        return _TONES["partial"]
    if message.status in {"completed", "done"}:
        return _TONES["result"]
    if message.status == "in_progress":
        return _TONES["activity"]
    return _TONES["neutral"]


def _draw_debug(draw: ImageDraw.ImageDraw, view: PanelView, width: int, height: int) -> None:
    """Draw a transparent-window stack of compact diagnostic glass cards.

    Each card keeps its own metadata row instead of reserving a global label
    column: seq/source/channel are never crowded out by a long Agent name,
    and the body gets the full width below it. More detail lives in
    `_debug_layout`, including the shared extra-line allocation and ellipsis
    with a remaining-character count.
    """
    layout = _debug_layout(view, width, height)
    if not layout.cards:
        return
    metrics = layout.metrics
    meta_f = load_font("msyhbd.ttc", metrics.meta_size)
    meta_plain_f = load_font("msyh.ttc", metrics.meta_size)
    body_f = load_font("msyh.ttc", metrics.body_size)
    x0, x1 = FEED_CARD_SIDE_INSET, width - FEED_CARD_SIDE_INSET
    right_edge = width - _DEBUG_TEXT_RIGHT
    text_width = layout.text_width
    messages = [card.message for card in layout.cards]
    for index, card in enumerate(layout.cards):
        message = card.message
        previous_id = messages[index - 1].agent_id if index else None
        is_newest = index == len(layout.cards) - 1
        show_name = (bool(message.agent_name) and message.agent_id != LEGACY_AGENT_ID
                     and (index in {0, len(layout.cards) - 1} or previous_id != message.agent_id))
        tone = _debug_tone(message)
        older_dim = 1.0 if is_newest else 0.88
        fill_rgb = (40, 42, 47) if is_newest else (30, 32, 36)
        draw.rounded_rectangle(
            (x0, card.top, x1, card.bottom), radius=12,
            fill=(*fill_rgb, 190 if is_newest else 170),
            outline=(*_dim(tone, older_dim * (0.48 if is_newest else 0.25)), 255), width=1,
        )
        rail_inset = max(8, min(14, (card.bottom - card.top) // 4))
        draw.rounded_rectangle(
            (48, card.top + rail_inset, 53, card.bottom - rail_inset), radius=2,
            fill=(*_dim(tone, older_dim), 255),
        )
        meta_center = card.top + metrics.pad_top + metrics.meta_h // 2
        timestamp = _debug_clock(message.received_wall_ms)
        age_text = format_relative_age(message.age_ms)
        right_suffix = " · ".join(part for part in (timestamp, age_text) if part)
        status_text = _debug_inline(message.status)
        origin_text = ("自动心跳" if message.origin == "runtime_watchdog" else (
            _debug_inline(message.origin) if message.origin and message.origin != "explicit_report" else ""))
        source_text = _debug_inline(message.source)
        channel_text = _debug_inline(message.channel)
        name_text = _debug_inline(message.agent_name)
        base_label = f"{int(message.seq)} · {source_text} · {channel_text}"
        wanted_left = meta_f.getlength(base_label)
        if show_name:
            wanted_left += meta_f.getlength(" · " + name_text)
        left_reserve = min(text_width * 0.60, max(180.0, wanted_left + 16))
        right_budget = text_width - left_reserve
        if right_suffix:
            draw.text((right_edge, meta_center), right_suffix, font=meta_plain_f,
                      fill=(*_dim(TEXT_MUTED, older_dim), 255), anchor="rm")
            cursor = right_edge - meta_plain_f.getlength(right_suffix)
        else:
            cursor = right_edge
        remaining = right_budget - (meta_plain_f.getlength(right_suffix) + (12 if right_suffix else 0))
        shown_status = ""
        shown_origin = ""
        if remaining > 24:
            if status_text and origin_text:
                origin_limit = min(meta_plain_f.getlength(origin_text), max(24.0, remaining * 0.28))
                shown_origin = fit_text(draw, origin_text, meta_plain_f, int(origin_limit))
                origin_w = meta_plain_f.getlength(shown_origin)
                status_limit = max(24.0, remaining - origin_w - 12)
                shown_status = fit_text(draw, status_text, meta_f, int(status_limit))
            elif status_text:
                shown_status = fit_text(draw, status_text, meta_f, int(remaining))
            elif origin_text:
                shown_origin = fit_text(draw, origin_text, meta_plain_f, int(remaining))
        if shown_origin:
            origin_w = meta_plain_f.getlength(shown_origin)
            draw.text((cursor - 12, meta_center), shown_origin, font=meta_plain_f,
                      fill=(*_dim(TEXT_MUTED, older_dim), 255), anchor="rm")
            cursor -= 12 + origin_w
        if shown_status:
            status_w = meta_f.getlength(shown_status)
            draw.text((cursor - 12, meta_center), shown_status, font=meta_f,
                      fill=(*_dim(tone, older_dim), 255), anchor="rm")
            cursor -= 12 + status_w
        left_label = base_label
        if show_name:
            left_label += f" · {name_text}"
        left_width = max(1, int(cursor - 12 - layout.text_x))
        shown_label = fit_text(draw, left_label, meta_f, left_width)
        draw.text((layout.text_x, meta_center), shown_label, font=meta_f,
                  fill=(*_dim(tone, older_dim), 255), anchor="lm")
        body_top = card.top + metrics.pad_top + metrics.meta_h + metrics.meta_gap
        body_color = TEXT_LIGHT if is_newest else (218, 226, 236)
        for line_index, line in enumerate(card.lines):
            center_y = body_top + line_index * metrics.line_h + metrics.line_h / 2
            draw.text((layout.text_x, center_y), line, font=body_f,
                      fill=(*body_color, 255), anchor="lm")


CHANNEL_BUTTON_TOP = CONTROL_BUTTON_TOP + 2 * (CONTROL_BUTTON_HEIGHT + CONTROL_BUTTON_GAP)
CONTROL_MULTI_MENU_TOP = CHANNEL_BUTTON_TOP + CONTROL_BUTTON_HEIGHT + 4  # 107
CONTROL_CHANNEL_MENU_WIDTH = 124
CONTROL_CHANNEL_MENU_ROW_HEIGHT = 24
CONTROL_CHANNEL_MENU_ROW_GAP = 2
CONTROL_CHANNEL_MENU_PAGER_HEIGHT = 20
CHANNEL_MENU_PAGE_SIZE = 5
CONTROL_MULTI_MODE_ROW_HEIGHT = 28
CONTROL_MULTI_MODE_ROW_GAP = 2
_CONTROL_BOTTOM_MARGIN = 4


def channel_button_visible(view: PanelView) -> bool:
    """Third control button exists only with >1 actual Agent channel in Agent mode."""
    return view.mode == "agent" and len(view.agent_channels) > 1


def channel_menu_items(view: PanelView) -> tuple[ChannelMenuItem, ...]:
    """Visible menu rows: aggregate first, then active-root-first Agent tree.

    Root sessions are ordered by online state and latest activity so active
    conversations land on the first page. Subagent branches are collapsed by
    default; only explicitly expanded parents contribute their immediate
    children. `channel_menu_expanded is None` preserves the stateless/raw-view
    behavior of showing the whole tree (used by old direct callers).

    `*` is never a publishing channel: Agents always publish under their own
    identity. The clearer aggregate label keeps that distinction visible.
    """
    channels = list(view.agent_channels)
    if not channels:
        return (ChannelMenuItem(key=ALL_AGENTS, label=ALL_CHANNEL_LABEL),)
    known = {channel.agent_id for channel in channels}
    children: dict[str, list[tuple[int, AgentChannel]]] = {}
    roots: list[tuple[int, AgentChannel]] = []
    for index, channel in enumerate(channels):
        parent = channel.parent_agent_id
        if parent and parent != channel.agent_id and parent in known:
            children.setdefault(parent, []).append((index, channel))
        else:
            roots.append((index, channel))

    def activity_key(entry: tuple[int, AgentChannel]):
        index, channel = entry
        # Legacy data is historical, not a current conversation: keep it last.
        return (0 if channel.agent_id == LEGACY_AGENT_ID else 1,
                1 if channel.online is True else 0,
                int(channel.last_wall_ms or 0), -index)

    def ordered(entries: list[tuple[int, AgentChannel]]) -> list[AgentChannel]:
        return [channel for _, channel in sorted(entries, key=activity_key, reverse=True)]

    expanded_all = view.channel_menu_expanded is None
    expanded = set(view.channel_menu_expanded or ())
    seen: set[str] = set()
    items = [ChannelMenuItem(key=ALL_AGENTS, label=ALL_CHANNEL_LABEL, depth=0, online=None)]
    def visit(channel: AgentChannel, depth: int) -> None:
        if channel.agent_id in seen:
            return
        seen.add(channel.agent_id)
        child_entries = children.get(channel.agent_id, [])
        has_children = bool(child_entries)
        is_expanded = has_children and (expanded_all or channel.agent_id in expanded)
        items.append(ChannelMenuItem(
            key=channel.agent_id, label=channel.name, depth=depth, online=channel.online,
            has_children=has_children, expanded=is_expanded,
        ))
        if is_expanded:
            for child in ordered(child_entries):
                visit(child, depth + 1)

    for root in ordered(roots):
        visit(root, 0)
    # Defensive fallback only for malformed cyclic input that is unreachable
    # from any root: never drop a real Agent and never re-add a collapsed child.
    attached: set[str] = set()
    def mark_attached(channel: AgentChannel) -> None:
        if channel.agent_id in attached:
            return
        attached.add(channel.agent_id)
        for _, child in children.get(channel.agent_id, []):
            mark_attached(child)
    for root in roots:
        mark_attached(root[1])
    for channel in channels:
        if channel.agent_id not in attached:
            visit(channel, 0)
    return tuple(items)


def channel_menu_page_count(view: PanelView) -> int:
    total = len(channel_menu_items(view))
    return max(1, (total + CHANNEL_MENU_PAGE_SIZE - 1) // CHANNEL_MENU_PAGE_SIZE)


def _control_geometry(view: PanelView) -> dict[str, Any]:
    show_channel = channel_button_visible(view)
    bottom_docked = view.docked_edge == "bottom"
    col_top = CONTROL_COLUMN_TOP
    if bottom_docked:
        # Bottom docking flips the column upward; the optional third button
        # needs 30 px more room, so its whole visual column starts 30 px higher.
        col_top = CONTROL_COLUMN_BOTTOM_TOP - (30 if show_channel else 0)
    if show_channel:
        menu_top = 4 if bottom_docked else CONTROL_MULTI_MENU_TOP
        mode_row_h, mode_row_gap = CONTROL_MULTI_MODE_ROW_HEIGHT, CONTROL_MULTI_MODE_ROW_GAP
    else:
        menu_top = (col_top - 180) if bottom_docked else CONTROL_MENU_TOP
        mode_row_h, mode_row_gap = CONTROL_MENU_ROW_HEIGHT, CONTROL_MENU_ROW_GAP
    return {"show_channel": show_channel, "bottom_docked": bottom_docked, "col_top": col_top,
            "menu_top": menu_top, "mode_row_h": mode_row_h, "mode_row_gap": mode_row_gap}


def control_layout(width: int, height: int, view: PanelView) -> dict[str, tuple[int, int, int, int]]:
    """Hit-test rectangles local to the detached vertical mini control window.

    With one actual channel the original two-button/column geometry is kept
    byte-for-byte. With multiple channels a third (channel) button appears in
    Agent mode; mode and channel menus are mutually exclusive and expand to
    the left of the column inside the 160x264 canvas. The channel chooser pages
    long trees and never draws or hit-tests outside the control canvas.
    """
    width = int(width)
    metrics = _control_geometry(view)
    show_channel = bool(metrics["show_channel"])
    col_top = int(metrics["col_top"])
    # User-facing order: collapse/expand on top, mode chooser below it.
    collapse_top = col_top + 4
    menu_btn_top = collapse_top + CONTROL_BUTTON_HEIGHT + CONTROL_BUTTON_GAP
    zones: dict[str, tuple[int, int, int, int]] = {
        "collapse_toggle": (CONTROL_BUTTON_LEFT, collapse_top,
                            CONTROL_BUTTON_LEFT + CONTROL_BUTTON_WIDTH, collapse_top + CONTROL_BUTTON_HEIGHT),
        "mode_menu": (CONTROL_BUTTON_LEFT, menu_btn_top,
                      CONTROL_BUTTON_LEFT + CONTROL_BUTTON_WIDTH, menu_btn_top + CONTROL_BUTTON_HEIGHT),
    }
    channel_top = menu_btn_top + CONTROL_BUTTON_HEIGHT + CONTROL_BUTTON_GAP
    if show_channel:
        zones["channel_menu"] = (CONTROL_BUTTON_LEFT, channel_top,
                                 CONTROL_BUTTON_LEFT + CONTROL_BUTTON_WIDTH, channel_top + CONTROL_BUTTON_HEIGHT)
    if view.menu_open:
        top = int(metrics["menu_top"])
        row_h, row_gap = int(metrics["mode_row_h"]), int(metrics["mode_row_gap"])
        for mode in available_modes():
            zones[f"mode:{mode}"] = (CONTROL_COLUMN_RIGHT - CONTROL_MENU_WIDTH, top,
                                     CONTROL_COLUMN_RIGHT, top + row_h)
            top += row_h + row_gap
    if view.channel_menu_open and show_channel:
        items = channel_menu_items(view)
        pages = max(1, (len(items) + CHANNEL_MENU_PAGE_SIZE - 1) // CHANNEL_MENU_PAGE_SIZE)
        page = max(0, min(pages - 1, int(view.channel_page)))
        x0 = CONTROL_COLUMN_RIGHT - CONTROL_CHANNEL_MENU_WIDTH
        top = int(metrics["menu_top"])
        for item in items[page * CHANNEL_MENU_PAGE_SIZE:(page + 1) * CHANNEL_MENU_PAGE_SIZE]:
            if item.has_children:
                # Arrow sub-zone comes first so hit_action() prefers it over
                # the row body; clicking it toggles without selecting.
                zones[f"tree_toggle:{item.key}"] = (
                    CONTROL_COLUMN_RIGHT - 24, top, CONTROL_COLUMN_RIGHT,
                    top + CONTROL_CHANNEL_MENU_ROW_HEIGHT,
                )
            zones[f"channel:{item.key}"] = (x0, top, CONTROL_COLUMN_RIGHT, top + CONTROL_CHANNEL_MENU_ROW_HEIGHT)
            top += CONTROL_CHANNEL_MENU_ROW_HEIGHT + CONTROL_CHANNEL_MENU_ROW_GAP
        if pages > 1:
            zones["channel_page:prev"] = (x0, top, x0 + 30, top + CONTROL_CHANNEL_MENU_PAGER_HEIGHT)
            zones["channel_page:next"] = (CONTROL_COLUMN_RIGHT - 30, top, CONTROL_COLUMN_RIGHT,
                                          top + CONTROL_CHANNEL_MENU_PAGER_HEIGHT)
    return zones


def hit_action(x: int, y: int, width: int, height: int, view: PanelView) -> str | None:
    for action, (x0, y0, x1, y1) in control_layout(width, height, view).items():
        if x0 <= x <= x1 and y0 <= y <= y1:
            return action
    return None


def render_controls(view: PanelView, *, width: int = CONTROL_WINDOW_WIDTH,
                    height: int = CONTROL_WINDOW_HEIGHT, alpha: int = 248) -> Image.Image:
    """Render the detached, interactive mini control window.

    v1.12: the old charcoal capsule backing is gone (alpha0). The single-channel
    path keeps exactly two translucent glass buttons and the original dropdown;
    multi-channel Agent mode adds the third channel button and its paged tree.
    """
    width, height = int(width), int(height)
    if width < CONTROL_WINDOW_WIDTH or height < CONTROL_WINDOW_HEIGHT:
        raise ValueError("control window too small")
    # `alpha` is the legacy upper bound passed by overlay (248). Fade factors
    # are fixed below so normal and hover states remain visibly translucent.
    img = Image.new("RGBA", (width, height), (0, 0, 0, 0))
    d = ImageDraw.Draw(img, "RGBA")
    layout = control_layout(width, height, view)
    metrics = _control_geometry(view)
    show_channel = bool(metrics["show_channel"])
    # No capsule/backing plate is drawn: the column area stays fully
    # transparent, with each glass button carrying its own translucent fill.
    # The gap remains interactive via control_region_hit/WM_NCHITTEST.
    actions = ["mode_menu", "collapse_toggle"]
    if show_channel:
        actions.append("channel_menu")
    for action in actions:
        rect = layout[action]
        hovered = view.hover_action == action
        pressed = view.pressed_action == action
        active = ((action == "mode_menu" and view.menu_open)
                  or (action == "channel_menu" and (view.channel_menu_open
                                                    or view.selected_agent_id not in ("", "*"))))
        if pressed:
            fill, icon, edge = SKY_CYAN + (214,), (12, 20, 32, 226), SKY_LIGHT + (180,)
        elif hovered or active:
            fill, icon, edge = SKY_BLUE + (198,), (12, 20, 32, 226), SKY_CYAN + (175,)
        else:
            fill, icon, edge = (39, 42, 48, 166), TEXT_LIGHT + (222,), (128, 147, 176, 142)
        d.rounded_rectangle(rect, radius=11, fill=fill, outline=edge, width=1)
        cx, cy = (rect[0] + rect[2]) // 2, (rect[1] + rect[3]) // 2
        if action == "mode_menu":
            for dx in (-7, 0, 7):
                d.ellipse((cx + dx - 2, cy - 2, cx + dx + 2, cy + 2), fill=icon)
        elif action == "channel_menu":
            # Small funnel/branch glyph: identifies the identity/channel filter.
            d.line((cx - 6, cy - 5, cx + 6, cy - 5), fill=icon, width=2)
            d.line((cx - 6, cy - 5, cx - 1, cy + 1), fill=icon, width=2)
            d.line((cx + 6, cy - 5, cx + 1, cy + 1), fill=icon, width=2)
            d.line((cx - 1, cy + 1, cx - 1, cy + 6), fill=icon, width=2)
            d.line((cx + 1, cy + 1, cx + 1, cy + 6), fill=icon, width=2)
        else:
            collapsed = bool(view.collapsed or view.docked_edge)
            d.line((cx - 6, cy, cx + 6, cy), fill=icon, width=2)
            if collapsed:
                d.line((cx, cy - 6, cx, cy + 6), fill=icon, width=2)
    if view.menu_open:
        mode_f = load_font("msyhbd.ttc", 16)
        for mode in available_modes():
            rect = layout[f"mode:{mode}"]
            action = f"mode:{mode}"
            selected = mode == view.mode
            pressed = view.pressed_action == action
            hovered = view.hover_action == action
            if selected or pressed:
                fill, text_fill, edge = SKY_BLUE + (204,), (12, 20, 32, 226), SKY_CYAN + (182,)
            elif hovered:
                fill, text_fill, edge = (34, 64, 108, 188), TEXT_LIGHT + (224,), SKY_BLUE + (182,)
            else:
                fill, text_fill, edge = (36, 38, 43, 174), TEXT_LIGHT + (222,), (99, 112, 133, 156)
            d.rounded_rectangle(rect, radius=10, fill=fill, outline=edge, width=1)
            d.text(((rect[0] + rect[2]) // 2, (rect[1] + rect[3]) // 2), MODE_LABELS[mode],
                   font=mode_f, fill=text_fill, anchor="mm")
    if view.channel_menu_open and show_channel:
        items = channel_menu_items(view)
        pages = max(1, (len(items) + CHANNEL_MENU_PAGE_SIZE - 1) // CHANNEL_MENU_PAGE_SIZE)
        page = max(0, min(pages - 1, int(view.channel_page)))
        row_f = load_font("msyhbd.ttc", 13)
        arrow_f = load_font("msyhbd.ttc", 12)
        selected_key = view.selected_agent_id or "*"
        for item in items[page * CHANNEL_MENU_PAGE_SIZE:(page + 1) * CHANNEL_MENU_PAGE_SIZE]:
            action = f"channel:{item.key}"
            rect = layout[action]
            selected = item.key == selected_key
            pressed = view.pressed_action == action
            hovered = view.hover_action == action
            if selected or pressed:
                fill, text_fill, edge = SKY_BLUE + (204,), (12, 20, 32, 226), SKY_CYAN + (182,)
            elif hovered:
                fill, text_fill, edge = (34, 64, 108, 188), TEXT_LIGHT + (224,), SKY_BLUE + (182,)
            else:
                fill, text_fill, edge = (36, 38, 43, 174), TEXT_LIGHT + (222,), (99, 112, 133, 156)
            d.rounded_rectangle(rect, radius=8, fill=fill, outline=edge, width=1)
            cy = (rect[1] + rect[3]) // 2
            if item.key == "*":
                text_x = rect[0] + 12
            else:
                dot = ((126, 234, 170, 255) if item.online is True
                       else (116, 126, 143, 235) if item.online is False
                       else (166, 178, 198, 235))
                dx0 = rect[0] + 9
                d.ellipse((dx0 - 3, cy - 3, dx0 + 3, cy + 3), fill=dot)
                text_x = rect[0] + 17 + min(max(0, int(item.depth)), 4) * 7
            toggle_gap = 17 if item.has_children else 0
            shown = fit_text(d, item.label, row_f, max(8, rect[2] - 8 - text_x - toggle_gap))
            d.text((text_x, cy), shown, font=row_f, fill=text_fill, anchor="lm")
            if item.has_children:
                # Plain +/- are guaranteed by the CJK UI font (arrows can fall
                # back to a tofu box on Windows).
                d.text((rect[2] - 11, cy), "−" if item.expanded else "+",
                       font=arrow_f, fill=text_fill, anchor="mm")
        if pages > 1:
            page_f = load_font("msyh.ttc", 12)
            for direction, glyph in (("prev", "<"), ("next", ">")):
                action = f"channel_page:{direction}"
                rect = layout[action]
                disabled = (direction == "prev" and page == 0) or (direction == "next" and page >= pages - 1)
                pressed = view.pressed_action == action
                hovered = view.hover_action == action
                if pressed or (hovered and not disabled):
                    fill, edge, glyph_fill = (34, 64, 108, 188), SKY_BLUE + (182,), TEXT_LIGHT + (224,)
                else:
                    fill = (36, 38, 43, 174) if not disabled else (36, 38, 43, 120)
                    edge = (99, 112, 133, 156) if not disabled else (70, 79, 92, 110)
                    glyph_fill = TEXT_LIGHT + (222,) if not disabled else (135, 148, 170, 150)
                d.rounded_rectangle(rect, radius=7, fill=fill, outline=edge, width=1)
                d.text(((rect[0] + rect[2]) // 2, (rect[1] + rect[3]) // 2), glyph,
                       font=page_f, fill=glyph_fill, anchor="mm")
            page_rect = layout["channel_page:prev"]
            text_x = (page_rect[2] + layout["channel_page:next"][0]) // 2
            d.text((text_x, (page_rect[1] + page_rect[3]) // 2), f"{page + 1}/{pages}",
                   font=page_f, fill=TEXT_LIGHT + (218,), anchor="mm")
    return img


# Each entry is a full 1080x640 transparent RGBA layer (~2.6 MiB, up to
# ~169 MiB across 64). Only the currently animating prefix is hot; four slots
# cover mode/width switches while bounding this cache near 11 MiB on the live
# size instead of growing by two orders of magnitude.
@lru_cache(maxsize=4)
def _baked_timeline_prefix(mode: str, width: int, height: int, prefix: tuple[PanelMessage, ...],
                           show_agent_names: bool = False):
    """Pre-bake fully settled older cards reused by every animation frame."""
    layer = Image.new("RGBA", (width, height), (0, 0, 0, 0))
    d = ImageDraw.Draw(layer, "RGBA")
    fake = PanelView(status="", seq=0, mode=mode, messages=prefix, show_agent_names=show_agent_names)
    end_y = _draw_timeline(d, fake, width, height, tail_newer=True)
    return layer, end_y


@lru_cache(maxsize=256)
def _natural_card_height(message: PanelMessage, width: int) -> int:
    """Exact settled height using the compact 3-slot timeline metrics."""
    body_f = load_font("msyh.ttc", 26)
    text_width = width - 74 - 58
    line_count = sum(len(_wrap_text(paragraph, body_f, text_width)) for paragraph in message.paragraphs)
    return 14 + 21 + 6 + line_count * 34 + 14


@lru_cache(maxsize=32)
def _baked_motion_card(mode: str, width: int, message: PanelMessage, is_newest: bool,
                       show_agent_names: bool = False):
    """Reusable full RGBA layer for one settled card (old/mid/new style)."""
    natural_h = _natural_card_height(message, width)
    layer = Image.new("RGBA", (width, natural_h + 24), (0, 0, 0, 0))
    fake = PanelView(status="", seq=0, mode=mode, messages=(message,), animation_ms=0, menu_open=False,
                     show_agent_names=show_agent_names)
    _draw_timeline(ImageDraw.Draw(layer, "RGBA"), fake, width, natural_h + 24,
                   start_y=0, tail_newer=not is_newest)
    return layer


@lru_cache(maxsize=16)
def _baked_concise_card(width: int, message: PanelMessage):
    """Reusable compact-format layer for concise entrance/eviction motion."""
    natural_h = _concise_natural_height(message, width)
    layer = Image.new("RGBA", (width, natural_h + 24), (0, 0, 0, 0))
    _draw_concise_card(ImageDraw.Draw(layer, "RGBA"), message, width, top=0)
    return layer


def _motion_layers(view: PanelView, width: int):
    """Return [(card, layer, natural_h)] with settled cards reused from cache."""
    cards = view.motion_cards
    if view.mode == "concise":
        result = []
        for card in cards:
            normalized = replace(card.message, age_ms=0, entrance_wall_ms=0)
            natural_h = _concise_natural_height(normalized, width)
            layer = _baked_concise_card(width, normalized)
            result.append((card, layer, natural_h))
        return result
    newest_index = max((i for i, card in enumerate(cards) if card.phase == "holding"), default=len(cards) - 1)
    result = []
    for index, card in enumerate(cards):
        message = card.message
        natural_h = _natural_card_height(message, width)
        origin = _animation_origin(message)
        elapsed = view.animation_ms - origin
        entrance_active = view.animation_ms > 0 and 0 <= elapsed < message_animation_ms(message)
        if entrance_active and card.phase == "holding":
            layer = Image.new("RGBA", (width, natural_h + 24), (0, 0, 0, 0))
            fake = replace(view, messages=(message,), animation_ms=view.animation_ms,
                           motion_cards=(), watchdog=None, menu_open=False)
            _draw_timeline(ImageDraw.Draw(layer, "RGBA"), fake, width, natural_h + 24,
                           start_y=0, tail_newer=index != newest_index)
        else:
            normalized = replace(message, age_ms=(message.age_ms // 1000) * 1000, entrance_wall_ms=0)
            layer = _baked_motion_card(view.mode, width, normalized, index == newest_index,
                                       view.show_agent_names)
        result.append((card, layer, natural_h))
    return result


def _composite_motion_cards(img: Image.Image, view: PanelView, width: int, height: int) -> None:
    """Composite cached cards with real entrance/exit opacity and collapse.

    Agent mode gives its three regular slots their natural height; concise has
    one resident compact slot. Fast-evicted ghosts share only the leftover
    space and collapse quickly, so a transient extra layer never clips or
    pushes a resident card offscreen. Both modes use the same layering engine.
    """
    layers = _motion_layers(view, width)
    top_limit, bottom_limit, gap = FEED_TOP_PADDING, height - FEED_BOTTOM_PADDING, 10
    available = max(1, bottom_limit - top_limit)
    allocations: dict[int, int] = {}
    regular_indices: list[int] = []
    pushed_indices: list[int] = []
    for index, (card, _, natural_h) in enumerate(layers):
        if card.phase == "pushed":
            pushed_indices.append(index)
            continue
        factor = 1.0 if card.phase == "holding" else max(0.0, card.collapse)
        alloc = int(round(natural_h * factor))
        if card.opacity > 0.002 and alloc >= 1:
            allocations[index] = min(natural_h, alloc)
            regular_indices.append(index)
    regular_used = sum(allocations[i] for i in regular_indices)
    regular_gaps = max(0, len(regular_indices) - 1) * gap
    pushed_gaps = (len(pushed_indices) + (1 if regular_indices and pushed_indices else 0)) * gap
    share = max(0, available - regular_used - regular_gaps - pushed_gaps)
    if pushed_indices:
        per_ghost = share // len(pushed_indices)
        for index in pushed_indices:
            card, _, natural_h = layers[index]
            if card.opacity <= 0.002:
                continue
            alloc = min(natural_h, int(round(natural_h * max(0.0, card.collapse))), per_ghost)
            if alloc >= 1:
                allocations[index] = alloc
    drawn = [i for i in range(len(layers)) if allocations.get(i, 0) > 0]
    y = top_limit
    first_draw = True
    fade_luts: dict[float, list[int]] = {}
    for index in drawn:
        alloc = allocations[index]
        if y + alloc > bottom_limit:
            break
        card, layer, natural_h = layers[index]
        opacity = max(0.0, min(1.0, card.opacity))
        # Above this point the 8-bit alpha LUT is the identity for every
        # channel value. Treating that tail as fully opaque produces exactly
        # the same pixels without a full-card copy/putalpha per frame.
        if opacity < ALPHA_FULL_THRESHOLD:
            # Crop a collapsing card first so copy/alpha work scales with its
            # visible height instead of the full natural card. Synchronous
            # TTL cards share the same opacity this frame, so reuse one LUT.
            lut = fade_luts.get(opacity)
            if lut is None:
                lut = [int(value * opacity + 0.5) for value in range(256)]
                fade_luts[opacity] = lut
            if alloc >= natural_h:
                piece = layer.copy()
            else:
                piece = layer.crop((0, 0, width, alloc))
            piece.putalpha(piece.getchannel("A").point(lut))
        else:
            piece = layer if alloc >= natural_h else layer.crop((0, 0, width, alloc))
        if first_draw:
            # The base image is fully transparent, so source-over is a plain
            # copy here. Paste avoids one full-width alpha_composite per frame.
            img.paste(piece, (0, y))
            first_draw = False
        else:
            img.alpha_composite(piece, (0, y))
        y += alloc + gap


def render_panel(view: PanelView, *, width: int = 1380, height: int = 620, alpha: int = 232) -> Image.Image:
    width, height, alpha = int(width), int(height), max(80, min(245, int(alpha)))
    if width < 900 or height < 500:
        raise ValueError("agent panel too small")
    # Static callers with no explicit animation derive opacity from collapsed.
    # The live shell supplies a per-frame fade value so the whole body — not
    # merely the button — visibly collapses and expands.
    body_opacity = (0.0 if view.collapsed else 1.0) if view.body_opacity is None else max(0.0, min(1.0, float(view.body_opacity)))
    if view.docked_edge or body_opacity <= 0.001:
        return Image.new("RGBA", (width, height), (0, 0, 0, 0))
    # All modes, including the dense diagnostic feed, use a fully transparent
    # window with separate floating glass cards and no outer slab/contour.
    img = Image.new("RGBA", (width, height), (0, 0, 0, 0))
    d = ImageDraw.Draw(img, "RGBA")

    if not view.messages:
        # A single quiet empty state, never an inventory of missing integrations.
        empty_f = load_font("msyh.ttc", 24)
        d.text((width // 2, height // 2), "暂无公开动态", font=empty_f, fill=(112, 126, 149, 235), anchor="mm")
    elif view.mode == "concise":
        if view.motion_cards:
            _composite_motion_cards(img, view, width, height)
        else:
            _draw_concise(d, view, width, height)
    elif view.mode == "debug":
        _draw_debug(d, view, width, height)
    elif view.motion_cards:
        _composite_motion_cards(img, view, width, height)
    else:
        draw_view = view
        timeline_start_y = None
        # While the newest message reveals sentence-by-sentence, every fully
        # settled older card is baked once (normalized to the displayed
        # second) and alpha-composited instead of redrawing text each frame.
        if view.animation_ms > 0 and len(view.messages) > 1 and view.mode in {"agent", "reasoning", "game"}:
            normalized = tuple(replace(message, age_ms=(message.age_ms // 1000) * 1000)
                               for message in view.messages[:-1])
            prefix, prefix_end_y = _baked_timeline_prefix(view.mode, width, height, normalized,
                                                           view.show_agent_names)
            img.alpha_composite(prefix)
            d = ImageDraw.Draw(img, "RGBA")
            draw_view = replace(view, messages=view.messages[-1:])
            timeline_start_y = prefix_end_y + 10  # same gap_between as the timeline layout
        _draw_timeline(d, draw_view, width, height, start_y=timeline_start_y)

    if body_opacity < 0.995:
        faded = img.getchannel("A").point(lambda value: int(value * body_opacity + 0.5))
        img.putalpha(faded)
    return img


def panel_visual_key(view: PanelView):
    """Return a value equal iff the *feed* renderer would produce same pixels.

    `render_panel` never draws the channel catalogue, global status, sequence
    high-water mark, DSH identifiers or UI revision; those can change at idle
    while the visible feed is identical. The control overlay has its own
    Normalized snapshot and does not use this key. Hidden/docked frames are
    all the same fully transparent image.
    """
    body_opacity = ((0.0 if view.collapsed else 1.0)
                    if view.body_opacity is None else max(0.0, min(1.0, float(view.body_opacity))))
    if view.docked_edge or body_opacity <= 0.001:
        return ("blank",)
    return (view.mode, view.collapsed, view.docked_edge, body_opacity, view.messages,
            view.motion_cards, view.animation_ms, view.menu_open, view.channel_menu_open,
            view.show_agent_names)


__all__ = [
    "PanelMessage", "PanelView", "view_from_snapshot", "render_panel", "fade_opacity",
    "channel_views_from_snapshot", "AgentChannel", "ChannelMenuItem", "LEGACY_AGENT_ID", "ALL_AGENTS",
    "valid_agent_id", "short_agent_id", "channel_button_visible", "channel_menu_items",
    "is_watchdog_key", "ALL_CHANNEL_LABEL",
    "channel_menu_page_count", "CHANNEL_MENU_PAGE_SIZE", "CONTROL_CHANNEL_MENU_WIDTH",
    "CONTROL_MULTI_MENU_TOP", "CHANNEL_BUTTON_TOP",
    "control_layout", "hit_action", "TAB_MODES", "MODE_LABELS", "paragraph_schedule", "render_controls",
    "format_relative_age",
    "CONTROL_WINDOW_WIDTH", "CONTROL_WINDOW_HEIGHT", "CONTROL_COLUMN_X", "CONTROL_COLUMN_RIGHT",
    "CONTROL_COLUMN_TOP", "CONTROL_COLUMN_BOTTOM", "CONTROL_COLUMN_BOTTOM_TOP", "SKY_BLUE", "SKY_CYAN", "CHARCOAL",
    "message_animation_ms", "animation_frame", "MotionCard", "FEED_TOP_PADDING", "FEED_BOTTOM_PADDING",
    "FEED_CARD_SIDE_INSET", "DEFAULT_OVERLAY_WIDTH", "DEFAULT_OVERLAY_HEIGHT",
    "panel_visual_key",
]
