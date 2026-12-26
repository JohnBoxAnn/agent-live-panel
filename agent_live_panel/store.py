"""Durable SQLite event log + agent registry + derived snapshot for the panel service."""
from __future__ import annotations

import json
import sqlite3
import threading
import time
from pathlib import Path
from typing import Any

from .protocol import (
    LEGACY_AGENT_ID, PROTOCOL, PanelConflictError, PanelProtocolError, event_content_hash,
    normalize_agent_id, normalize_agent_identity, validate_agent_filter, validate_event,
)

ONLINE_TTL_MS = 5000


class PanelStore:
    def __init__(self, path: str | Path, *, max_history: int = 5000, snapshot_recent: int = 24,
                 dedupe_window_ms: int = 30_000):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.max_history = int(max_history)
        self.snapshot_recent = int(snapshot_recent)
        self.dedupe_window_ms = max(0, int(dedupe_window_ms))
        self._lock = threading.RLock()
        self._db = sqlite3.connect(str(self.path), check_same_thread=False, timeout=10.0)
        self._db.row_factory = sqlite3.Row
        self._select_event = (
            "SELECT e.*, a.agent_id AS _registry_agent_id, a.name AS _registry_name, "
            "a.parent_agent_id AS _registry_parent FROM events e "
            "LEFT JOIN agents a ON a.agent_id=e.agent_id "
        )
        with self._lock:
            self._db.execute("PRAGMA journal_mode=WAL")
            self._db.execute("PRAGMA synchronous=NORMAL")
            self._db.execute("""
                CREATE TABLE IF NOT EXISTS events (
                    seq INTEGER PRIMARY KEY AUTOINCREMENT,
                    event_id TEXT UNIQUE NOT NULL,
                    source TEXT NOT NULL, channel TEXT NOT NULL, kind TEXT NOT NULL, slot TEXT NOT NULL,
                    title TEXT NOT NULL, text TEXT NOT NULL, data_json TEXT NOT NULL,
                    visibility TEXT NOT NULL, priority TEXT NOT NULL, ttl_ms INTEGER,
                    correlation_id TEXT, client_time_ms INTEGER, received_wall_ms INTEGER NOT NULL,
                    expires_ms INTEGER, content_hash TEXT, last_seen_wall_ms INTEGER,
                    duplicate_count INTEGER NOT NULL DEFAULT 0
                )
            """)
            columns = {row[1] for row in self._db.execute("PRAGMA table_info(events)").fetchall()}
            for name, declaration in (
                ("content_hash", "TEXT"), ("last_seen_wall_ms", "INTEGER"),
                ("duplicate_count", "INTEGER NOT NULL DEFAULT 0"),
                # Lossless additive migration for pre-identity databases: old
                # rows become the reserved legacy bucket, their text/times/hash
                # are untouched, and old event ids/seqs remain valid.
                ("agent_id", f"TEXT NOT NULL DEFAULT '{LEGACY_AGENT_ID}'"),
                ("agent_name", "TEXT"), ("parent_agent_id", "TEXT"),
            ):
                if name not in columns:
                    self._db.execute(f"ALTER TABLE events ADD COLUMN {name} {declaration}")
            self._db.execute("""
                CREATE TABLE IF NOT EXISTS agents (
                    agent_id TEXT PRIMARY KEY,
                    name TEXT,
                    title TEXT,
                    fallback_title TEXT,
                    parent_agent_id TEXT,
                    first_wall_ms INTEGER NOT NULL,
                    last_wall_ms INTEGER NOT NULL
                )
            """)
            agent_columns = {row[1] for row in self._db.execute("PRAGMA table_info(agents)").fetchall()}
            for name in ("title", "fallback_title"):
                if name not in agent_columns:
                    self._db.execute(f"ALTER TABLE agents ADD COLUMN {name} TEXT")
            self._db.execute("""
                CREATE TABLE IF NOT EXISTS dsh_context (
                    singleton INTEGER PRIMARY KEY CHECK (singleton = 1),
                    current_agent_id TEXT,
                    revision INTEGER NOT NULL DEFAULT 0,
                    observed_wall_ms INTEGER NOT NULL DEFAULT 0
                )
            """)
            self._db.execute("INSERT OR IGNORE INTO dsh_context(singleton) VALUES(1)")
            # Defensive normalization for logs touched by a partial migration.
            self._db.execute("UPDATE events SET agent_id=? WHERE agent_id IS NULL", (LEGACY_AGENT_ID,))
            # Backfill existing logs once with the same stable content digest.
            # Legacy rows keep the exact pre-identity digest; if a non-legacy
            # row somehow lacks one, its identity is included.
            for row in self._db.execute("SELECT * FROM events WHERE content_hash IS NULL OR last_seen_wall_ms IS NULL").fetchall():
                raw = dict(row)
                digest = event_content_hash({**raw, "agent_id": raw.get("agent_id") or LEGACY_AGENT_ID,
                                             "data": json.loads(raw["data_json"])})
                self._db.execute("UPDATE events SET content_hash=?, last_seen_wall_ms=COALESCE(last_seen_wall_ms, received_wall_ms) WHERE seq=?",
                                 (digest, raw["seq"]))
            self._db.execute("CREATE INDEX IF NOT EXISTS idx_events_expires ON events(expires_ms)")
            self._db.execute("CREATE INDEX IF NOT EXISTS idx_events_source ON events(source,channel,slot,seq)")
            self._db.execute("CREATE INDEX IF NOT EXISTS idx_events_hash_recent ON events(content_hash,last_seen_wall_ms)")
            self._db.execute("CREATE INDEX IF NOT EXISTS idx_events_hash_recent_agent ON events(agent_id,content_hash,last_seen_wall_ms)")
            self._db.execute("CREATE INDEX IF NOT EXISTS idx_events_agent_seq ON events(agent_id,seq)")
            self._db.commit()

    def close(self) -> None:
        with self._lock:
            self._db.close()

    # ------------------------------------------------------------ agent registry
    def _parent_chain_contains(self, start: str, target: str) -> bool:
        """Would following parent links from ``start`` ever reach ``target``?"""
        seen: set[str] = set()
        current: str | None = start
        while current is not None and current not in seen:
            if current == target:
                return True
            seen.add(current)
            row = self._db.execute("SELECT parent_agent_id FROM agents WHERE agent_id=?", (current,)).fetchone()
            if row is None:
                return False
            current = row["parent_agent_id"]
        return False

    def _prepare_agent_locked(self, agent_id: str, name: str | None,
                              parent_agent_id: str | None, now_ms: int) -> dict[str, Any]:
        """Validate a registry write and apply it. Caller owns commit/rollback.

        All conflict checks happen before any registry or event mutation so a
        rejected transaction cannot consume seq, change names or refresh dedupe.
        """
        existing = self._db.execute("SELECT * FROM agents WHERE agent_id=?", (agent_id,)).fetchone()
        current_parent = existing["parent_agent_id"] if existing is not None else None
        if current_parent is not None:
            # A bound parent is immutable; omission/null is an attempted clear
            # (root declaration), not an "unspecified" no-op.
            if parent_agent_id != current_parent:
                if parent_agent_id is None:
                    raise PanelConflictError(
                        f"agent {agent_id!r} already has parent {current_parent!r}; clearing parent_agent_id is not allowed")
                raise PanelConflictError(
                    f"agent {agent_id!r} already has parent {current_parent!r}; cannot rebind to {parent_agent_id!r}")
        elif parent_agent_id is not None:
            # First legal non-null parent binds, even if this agent first
            # appeared as a root. Reject self (defensive) and indirect cycles;
            # a forward reference to an unregistered parent is allowed.
            if parent_agent_id == agent_id or self._parent_chain_contains(parent_agent_id, agent_id):
                raise PanelConflictError(
                    f"binding parent {parent_agent_id!r} for agent {agent_id!r} would create a parent cycle")
        effective_name = name if name is not None else (existing["name"] if existing is not None else None)
        effective_parent = current_parent if current_parent is not None else parent_agent_id
        if existing is None:
            self._db.execute(
                "INSERT INTO agents(agent_id,name,parent_agent_id,first_wall_ms,last_wall_ms) VALUES(?,?,?,?,?)",
                (agent_id, effective_name, effective_parent, now_ms, now_ms))
        else:
            self._db.execute(
                "UPDATE agents SET name=?,parent_agent_id=?,last_wall_ms=? WHERE agent_id=?",
                (effective_name, effective_parent, now_ms, agent_id))
        return {"agent_id": agent_id, "agent_name": effective_name, "parent_agent_id": effective_parent}

    def register_agent(self, agent_id: Any, *, agent_name: Any = None, parent_agent_id: Any = None,
                       now_ms: int | None = None) -> dict[str, Any]:
        """Upsert a non-legacy agent's durable identity from a heartbeat."""
        normalized_id, normalized_name, normalized_parent = normalize_agent_identity(
            agent_id, agent_name, parent_agent_id)
        if normalized_id == LEGACY_AGENT_ID:
            raise PanelProtocolError("the reserved @legacy bucket is not a registered agent")
        stamp = int(time.time() * 1000) if now_ms is None else int(now_ms)
        with self._lock:
            try:
                result = self._prepare_agent_locked(normalized_id, normalized_name, normalized_parent, stamp)
                self._db.commit()
                return result
            except Exception:
                self._db.rollback()
                raise

    @staticmethod
    def _session_label(value: Any) -> str | None:
        """Normalize an optional display-only DSH title without rejecting a poll.

        The DSH session list is untrusted presentation metadata, not identity.
        Non-strings and blank values are ignored; long values are bounded to the
        same 120-character budget as Agent display names.
        """
        if not isinstance(value, str):
            return None
        cleaned = " ".join(value.replace("\r", " ").replace("\n", " ").split()).strip()
        return cleaned[:120] or None

    def sync_session_context(self, payload: Any, now_ms: int | None = None) -> dict[str, Any]:
        """Synchronize DSH's selected Session and durable titles.

        DSH's browser client is the only source of which Session is currently
        in its main view.  This metadata is separate from Agent heartbeats and
        events: it neither marks an Agent online nor writes a public event.
        Titles update existing Agent channels plus the current Agent; an unknown
        non-current Session is deliberately not added to the channel tree.
        """
        if not isinstance(payload, dict):
            raise PanelProtocolError("session context must be a JSON object")
        view_ready = payload.get("view_ready") is True
        raw_current = payload.get("current_agent_id")
        current: str | None = None
        if raw_current is not None:
            current = normalize_agent_id(raw_current)
            if current == LEGACY_AGENT_ID:
                raise PanelProtocolError("current_agent_id must identify a non-legacy Agent")
        raw_sessions = payload.get("sessions", [])
        if not isinstance(raw_sessions, list):
            raise PanelProtocolError("sessions must be an array")
        if len(raw_sessions) > 400:
            raise PanelProtocolError("sessions must contain at most 400 entries")
        sessions: list[dict[str, Any]] = []
        seen: set[str] = set()
        for raw in raw_sessions:
            if not isinstance(raw, dict):
                raise PanelProtocolError("each session entry must be an object")
            agent_id = normalize_agent_id(raw.get("agent_id"))
            if agent_id == LEGACY_AGENT_ID:
                raise PanelProtocolError("session entries require a non-legacy agent_id")
            if agent_id in seen:
                raise PanelProtocolError(f"duplicate session entry for {agent_id!r}")
            seen.add(agent_id)
            parent = raw.get("parent_agent_id")
            parent_id: str | None = None
            if parent is not None:
                parent_id = normalize_agent_id(parent)
                if parent_id == LEGACY_AGENT_ID:
                    raise PanelProtocolError("session parent_agent_id must be non-legacy")
                if parent_id == agent_id:
                    raise PanelProtocolError("session parent_agent_id cannot reference its own Agent")
            sessions.append({
                "agent_id": agent_id,
                "title": self._session_label(raw.get("title")),
                "fallback_title": self._session_label(raw.get("fallback_title")),
                "parent_agent_id": parent_id,
            })
        stamp = int(time.time() * 1000) if now_ms is None else int(now_ms)
        with self._lock:
            try:
                existing = {
                    row["agent_id"]: dict(row)
                    for row in self._db.execute("SELECT * FROM agents").fetchall()
                }
                by_id = {entry["agent_id"]: entry for entry in sessions}
                if current is not None and current not in by_id:
                    by_id[current] = {"agent_id": current, "title": None,
                                      "fallback_title": None, "parent_agent_id": None}
                for agent_id, entry in by_id.items():
                    row = existing.get(agent_id)
                    is_current = current is not None and agent_id == current
                    if row is None and not is_current:
                        # Titles for Sessions that never used the panel must
                        # not create empty channels; only the current Session
                        # gets a placeholder so it can be followed immediately.
                        continue
                    title = entry["title"]
                    fallback_title = entry["fallback_title"]
                    parent_id = entry["parent_agent_id"]
                    if row is None:
                        name = fallback_title or title or "当前会话"
                        if parent_id is not None and self._parent_chain_contains(parent_id, agent_id):
                            raise PanelConflictError("session parent binding would create a cycle")
                        self._db.execute(
                            "INSERT INTO agents(agent_id,name,title,fallback_title,parent_agent_id,"
                            "first_wall_ms,last_wall_ms) VALUES(?,?,?,?,?,?,?)",
                            (agent_id, name, title, fallback_title, parent_id, stamp, stamp))
                        existing[agent_id] = {
                            "agent_id": agent_id, "name": name, "title": title,
                            "fallback_title": fallback_title, "parent_agent_id": parent_id,
                        }
                        continue
                    effective_title = title if title is not None else row.get("title")
                    effective_fallback = fallback_title if fallback_title is not None else row.get("fallback_title")
                    effective_parent = row.get("parent_agent_id")
                    if parent_id is not None:
                        if effective_parent is not None and effective_parent != parent_id:
                            raise PanelConflictError(
                                f"agent {agent_id!r} already has parent {effective_parent!r}; "
                                f"cannot rebind to {parent_id!r}")
                        if effective_parent is None and self._parent_chain_contains(parent_id, agent_id):
                            raise PanelConflictError(
                                f"binding parent {parent_id!r} for agent {agent_id!r} would create a parent cycle")
                        effective_parent = parent_id
                    if is_current:
                        self._db.execute(
                            "UPDATE agents SET title=?,fallback_title=?,parent_agent_id=?,"
                            "last_wall_ms=MAX(last_wall_ms,?) WHERE agent_id=?",
                            (effective_title, effective_fallback, effective_parent, stamp, agent_id))
                    elif (effective_title != row.get("title") or effective_fallback != row.get("fallback_title")
                          or effective_parent != row.get("parent_agent_id")):
                        self._db.execute(
                            "UPDATE agents SET title=?,fallback_title=?,parent_agent_id=? WHERE agent_id=?",
                            (effective_title, effective_fallback, effective_parent, agent_id))
                context = self._db.execute("SELECT * FROM dsh_context WHERE singleton=1").fetchone()
                revision = int(context["revision"] or 0) if context is not None else 0
                old_current = context["current_agent_id"] if context is not None else None
                clear_current = view_ready and current is None
                if current is not None and current != old_current:
                    revision += 1
                    self._db.execute(
                        "UPDATE dsh_context SET current_agent_id=?,revision=?,observed_wall_ms=? WHERE singleton=1",
                        (current, revision, stamp))
                elif clear_current and old_current is not None:
                    revision += 1
                    self._db.execute(
                        "UPDATE dsh_context SET current_agent_id=NULL,revision=?,observed_wall_ms=? "
                        "WHERE singleton=1", (revision, stamp))
                elif current is not None or clear_current:
                    self._db.execute(
                        "UPDATE dsh_context SET observed_wall_ms=? WHERE singleton=1", (stamp,))
                self._db.commit()
            except Exception:
                self._db.rollback()
                raise
        effective_current = current if current is not None else (
            None if view_ready else (context["current_agent_id"] if context is not None else None))
        return {"ok": True, "current_agent_id": effective_current, "revision": revision}

    # ------------------------------------------------------------------- events
    def append(self, obj: dict[str, Any]) -> dict[str, Any]:
        now_ms = int(time.time() * 1000)
        event = validate_event(obj, received_wall_ms=now_ms)
        agent_id = event["agent_id"]
        digest = event["content_hash"]
        ttl = event["ttl_ms"]
        expires = None if ttl is None else now_ms + int(ttl)
        with self._lock:
            try:
                if agent_id != LEGACY_AGENT_ID:
                    identity = self._prepare_agent_locked(
                        agent_id, event["agent_name"], event["parent_agent_id"], now_ms)
                else:
                    identity = {"agent_id": LEGACY_AGENT_ID, "agent_name": event["agent_name"],
                                "parent_agent_id": None}
                if self.dedupe_window_ms > 0:
                    # Recent means still active (unexpired), same normalized
                    # identity, and touched within the sliding window. The
                    # agent_id predicate is mandatory even though non-legacy
                    # hashes already embed it.
                    row = self._db.execute(
                        "SELECT * FROM events WHERE agent_id=? AND content_hash=? AND (expires_ms IS NULL OR expires_ms>?) "
                        "AND last_seen_wall_ms IS NOT NULL AND last_seen_wall_ms>=? ORDER BY seq DESC LIMIT 1",
                        (agent_id, digest, now_ms, now_ms - self.dedupe_window_ms)).fetchone()
                    if row is not None:
                        # A refresh is a new logical occurrence even if wall time
                        # has not advanced yet; keep refreshes strictly ordered.
                        seen_ms = max(now_ms, int(row["last_seen_wall_ms"]) + 1)
                        renewed_expires = None if row["ttl_ms"] is None else seen_ms + int(row["ttl_ms"])
                        self._db.execute(
                            "UPDATE events SET last_seen_wall_ms=?, duplicate_count=duplicate_count+1, expires_ms=? WHERE seq=?",
                            (seen_ms, renewed_expires, row["seq"]))
                        self._db.commit()
                        saved = self._db.execute(self._select_event + "WHERE e.seq=?", (row["seq"],)).fetchone()
                        out = self._row(saved)
                        out["expires_wall_ms"] = renewed_expires
                        out["deduplicated"] = True
                        return out
                cur = self._db.execute("""
                    INSERT INTO events(event_id,source,channel,kind,slot,title,text,data_json,visibility,priority,
                                       ttl_ms,correlation_id,client_time_ms,received_wall_ms,expires_ms,
                                       content_hash,last_seen_wall_ms,duplicate_count,agent_id,agent_name,parent_agent_id)
                    VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                """, (event["event_id"], event["source"], event["channel"], event["kind"], event["slot"],
                      event["title"], event["text"], json.dumps(event["data"], ensure_ascii=False, separators=(",", ":")),
                      event["visibility"], event["priority"], ttl, event["correlation_id"], event["client_time_ms"],
                      now_ms, expires, digest, now_ms, 0, agent_id, event["agent_name"], event["parent_agent_id"]))
                seq = int(cur.lastrowid)
                count = int(self._db.execute("SELECT COUNT(*) FROM events").fetchone()[0])
                if count > self.max_history:
                    # History pruning never touches the durable agent registry.
                    self._db.execute("DELETE FROM events WHERE seq <= ?", (seq - self.max_history,))
                self._db.commit()
                saved = self._db.execute(self._select_event + "WHERE e.seq=?", (seq,)).fetchone()
                out = self._row(saved)
            except Exception:
                self._db.rollback()
                raise
        out["expires_wall_ms"] = expires
        out["last_seen_wall_ms"] = now_ms
        out["duplicate_count"] = 0
        out["deduplicated"] = False
        # The registry is authoritative for the effective identity echo.
        out["agent_id"] = identity["agent_id"]
        out["agent_name"] = identity["agent_name"]
        out["parent_agent_id"] = identity["parent_agent_id"]
        return out

    @staticmethod
    def _row(row: sqlite3.Row) -> dict[str, Any]:
        out = dict(row)
        out["data"] = json.loads(out.pop("data_json"))
        out["protocol"] = PROTOCOL
        out.setdefault("agent_id", LEGACY_AGENT_ID)
        out.setdefault("agent_name", None)
        out.setdefault("parent_agent_id", None)
        if "_registry_agent_id" in out:
            registered = out.pop("_registry_agent_id")
            registry_name = out.pop("_registry_name")
            registry_parent = out.pop("_registry_parent")
            if registered is not None:
                # Renames/rebindings are registry metadata: every returned
                # event for that agent reflects the current display name and
                # the immutable bound parent. The stored publish-time values
                # remain in the row as a fallback for forward references.
                if registry_name is not None:
                    out["agent_name"] = registry_name
                out["parent_agent_id"] = registry_parent
        return out

    # ---------------------------------------------------------------- snapshots
    @staticmethod
    def _agents_directory(rows: list[sqlite3.Row], activity: dict[str, dict[str, int]],
                          now_ms: int) -> list[dict[str, Any]]:
        by_id = {row["agent_id"]: dict(row) for row in rows}
        children: dict[str, list[str]] = {aid: [] for aid in by_id}
        for aid, row in by_id.items():
            parent = row["parent_agent_id"]
            if parent in children:
                children[parent].append(aid)
        directory: list[dict[str, Any]] = []
        for aid in sorted(by_id):
            row = by_id[aid]
            root = aid
            depth = 0
            seen = {aid}
            current = row["parent_agent_id"]
            while current is not None and current not in seen:
                depth += 1
                root = current
                seen.add(current)
                parent_row = by_id.get(current)
                if parent_row is None:
                    # Forward reference: the referenced parent has not
                    # registered yet; it is still the top of this chain.
                    break
                current = parent_row["parent_agent_id"]
            latest_event = int(activity.get(aid, {}).get("last_wall_ms", 0))
            online = latest_event > 0 and (now_ms - latest_event) < ONLINE_TTL_MS
            directory.append({
                "id": aid, "agent_id": aid, "name": row["name"],
                "title": row["title"], "fallback_title": row["fallback_title"],
                "parent_agent_id": row["parent_agent_id"], "root_agent_id": root,
                "depth": depth, "children": sorted(children[aid]),
                "online": online, "presence": "running" if online else "offline",
                "first_wall_ms": int(row["first_wall_ms"]),
                "last_wall_ms": max(int(row["last_wall_ms"]), latest_event),
            })
        return directory

    def snapshot(self, agent_id: str | None = None) -> dict[str, Any]:
        now_ms = int(time.time() * 1000)
        if agent_id is not None:
            agent_id = validate_agent_filter(agent_id)
        with self._lock:
            where = "WHERE (e.expires_ms IS NULL OR e.expires_ms > ?)"
            params: list[Any] = [now_ms]
            if agent_id is not None:
                # Identity filter is applied in SQL BEFORE the row limit and
                # before the recent-event cap, never by slicing a global view.
                where += " AND e.agent_id=?"
                params.append(agent_id)
            # Scan the complete retained history: pruning caps the table at
            # max_history, and a smaller fixed window lets one busy identity
            # hide the old reports of another from its snapshot bucket.
            row_limit = max(2000, self.max_history, self.snapshot_recent)
            rows = self._db.execute(
                self._select_event + where + " ORDER BY e.seq DESC LIMIT ?",
                tuple(params) + (row_limit,)).fetchall()
            # The SSE cursor is a durable high-water mark over the whole log,
            # including expired rows. Using only active rows would make a new
            # stream's initial cursor move backwards and replay expired events.
            global_max = int(self._db.execute(
                "SELECT COALESCE(MAX(seq),0) FROM events").fetchone()[0])
            agent_rows = self._db.execute("SELECT * FROM agents ORDER BY agent_id").fetchall()
            current_row = self._db.execute("SELECT * FROM dsh_context WHERE singleton=1").fetchone()
        # rows newest first. Latest state per (agent_id,source,channel,slot) wins.
        states: dict[tuple[str, str, str, str], dict[str, Any]] = {}
        recent: list[dict[str, Any]] = []
        recent_by_agent: dict[str, list[dict[str, Any]]] = {}
        sources: dict[str, dict[str, Any]] = {}
        activity: dict[str, dict[str, int]] = {}
        for row in rows:
            event = self._row(row)
            current_agent = event["agent_id"]
            info = activity.setdefault(current_agent, {"last_wall_ms": 0})
            info["last_wall_ms"] = max(info["last_wall_ms"], int(event["received_wall_ms"]))
            src = sources.setdefault(event["source"], {"source": event["source"], "last_wall_ms": event["received_wall_ms"],
                                                       "channels": set(), "count": 0})
            src["channels"].add(event["channel"])
            src["count"] += 1
            if event["kind"] == "state":
                key = (current_agent, event["source"], event["channel"], event["slot"])
                if key not in states:
                    states[key] = event
            else:
                # Legacy global view keeps its newest snapshot_recent cap.
                if len(recent) < self.snapshot_recent:
                    recent.append(event)
                # Additive identity-fair view: cap independently per bucket so
                # one Agent's burst cannot evict every event of another.
                bucket = recent_by_agent.setdefault(current_agent, [])
                if len(bucket) < self.snapshot_recent:
                    bucket.append(event)
        for src in sources.values():
            src["channels"] = sorted(src["channels"])
            src["age_ms"] = max(0, now_ms - src["last_wall_ms"])
            src["online"] = src["age_ms"] < ONLINE_TTL_MS
        agents = self._agents_directory(agent_rows, activity, now_ms)
        current_session: dict[str, Any] | None = None
        if current_row is not None and current_row["current_agent_id"]:
            current_id = str(current_row["current_agent_id"])
            current_agent = next((entry for entry in agents if entry["id"] == current_id), None)
            current_session = {
                "agent_id": current_id,
                "revision": int(current_row["revision"]),
                "observed_wall_ms": int(current_row["observed_wall_ms"]),
                "name": current_agent.get("name") if current_agent else None,
                "title": current_agent.get("title") if current_agent else None,
                "fallback_title": current_agent.get("fallback_title") if current_agent else None,
            }
        if agent_id is not None:
            # A filtered snapshot scopes its identity-indexed outputs. The
            # registry's derived tree fields were computed from the full graph
            # so root/depth/children stay truthful for the selected identity.
            agents = [entry for entry in agents if entry["id"] == agent_id]
            # DSH's selected Session is another identity-indexed datum: a
            # filtered reader must not learn that another Agent is current.
            if current_session is not None and current_session["agent_id"] != agent_id:
                current_session = None
        # deterministic display order: states oldest update first, identity first
        return {"protocol": PROTOCOL, "server_time_wall_ms": now_ms, "seq": global_max,
                "states": sorted(states.values(), key=lambda e: (e["agent_id"], e["source"], e["channel"], e["slot"])),
                "recent": list(reversed(recent)),
                # Rows were scanned newest first; each bucket is returned in
                # chronological order with its newest event last.
                "agent_recent": {aid: list(reversed(recent_by_agent[aid]))
                                 for aid in sorted(recent_by_agent)},
                "sources": sources, "agents": agents,
                "current_session": current_session}

    def events_since(self, since_seq: int = 0, *, limit: int = 500,
                     agent_id: str | None = None) -> list[dict[str, Any]]:
        limit = max(1, min(1000, int(limit)))
        if agent_id is not None:
            agent_id = validate_agent_filter(agent_id)
        sql = self._select_event + "WHERE e.seq > ?"
        params: list[Any] = [int(since_seq)]
        if agent_id is not None:
            # Filter before LIMIT so other agents' interleaved rows can never
            # consume this agent's page capacity.
            sql += " AND e.agent_id=?"
            params.append(agent_id)
        sql += " ORDER BY e.seq ASC LIMIT ?"
        params.append(limit)
        with self._lock:
            rows = self._db.execute(sql, tuple(params)).fetchall()
        return [self._row(r) for r in rows]

    def counts(self) -> dict[str, int]:
        with self._lock:
            total = int(self._db.execute("SELECT COUNT(*) FROM events").fetchone()[0])
            states = int(self._db.execute(
                "SELECT COUNT(*) FROM (SELECT 1 FROM events WHERE kind='state' AND (expires_ms IS NULL OR expires_ms>?) "
                "GROUP BY agent_id,source,channel,slot)",
                (int(time.time() * 1000),)).fetchone()[0])
            mx = int(self._db.execute("SELECT COALESCE(MAX(seq),0) FROM events").fetchone()[0])
        return {"events": total, "active_states": states, "max_seq": mx}
