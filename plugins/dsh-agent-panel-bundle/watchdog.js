/** Runtime progress watchdog for the independent Agent Live Panel.
 *
 * System prompts make the Agent report meaningful public progress. This
 * observer is the deterministic safety net around that best-effort behaviour:
 * it watches real DSH lifecycle events and keeps one independent actor per
 * Agent id (root or subagent). Each actor owns its own turn state, heartbeat
 * single-flight, serial auto/unreported queue, counters and disposal state, so
 * two Agents never overwrite or heartbeat each other's channels.
 *
 * It never reads prompts, assistant text, reasoning, tool arguments or tool
 * result content. Only the public tool name and error boolean are observed.
 */

export const SUMMARY_LIMIT = 160;
export const DEFAULTS = Object.freeze({
  startGraceMs: 900,
  autoIntervalMs: 8000,
  autoStateTtlMs: 15000,
  heartbeatIntervalMs: 1500,
  tickMs: 250,
  substantiveMs: 15000,
  requestTimeoutMs: 2500,
});
export const AGENT_ID_RE = /^[A-Za-z0-9][A-Za-z0-9_.:@+/=-]{0,127}$/;
export const LEGACY_AGENT_ID = '@legacy';
export const AGENT_NAME_LIMIT = 120;
const TERMINAL = new Set(['completed', 'partial', 'blocked']);
const PUBLIC_CHANNEL = new Set(['agent.activity', 'agent.plan', 'agent.result', 'agent.rationale']);

function tail(id) {
  return String(id || '').replace(/[^a-zA-Z0-9_-]/g, '').slice(-8) || 'unknown';
}

function errorText(error) {
  return String(error && error.message || error).replace(/[\r\n]+/g, ' ').slice(0, 220);
}

/** Strict public Agent id validation (same rule as the service contract). */
export function isValidAgentId(value) {
  return typeof value === 'string' && value !== LEGACY_AGENT_ID && AGENT_ID_RE.test(value);
}

/** Display-name normalisation: trim, collapse whitespace, cap at 120 chars. */
export function normalizeAgentName(value) {
  if (typeof value !== 'string') return undefined;
  const collapsed = value.replace(/\s+/g, ' ').trim();
  if (!collapsed) return undefined;
  const chars = Array.from(collapsed);
  const text = (chars.length > AGENT_NAME_LIMIT ? chars.slice(0, AGENT_NAME_LIMIT).join('') : collapsed).trim();
  return text || undefined;
}

/** Stable display fallback derived only from the public Agent id. */
export function fallbackAgentName(id) {
  return `Agent ${tail(id)}`;
}

function agentHeader(agent) {
  try {
    const session = agent && agent.session;
    if (session && session.header && typeof session.header === 'object') return session.header;
    if (agent && agent.header && typeof agent.header === 'object') return agent.header;
  } catch { /* shape-only diagnostics; never break progress */ }
  return null;
}

/**
 * Derive the wire identity for a live DSH Agent.
 *
 * - agent_id: Agent.id (never the display name).
 * - agent_name: optional subagents.namesOf(agent).self, sanitised; failure or
 *   absence falls back to "Agent <short id>".
 * - parent_agent_id: ONLY a subagent header's direct parentSession. A bare
 *   parentSession on an ordinary/side/rewind/fork session is not parentage;
 *   ambiguous headers omit the parent declaration instead of guessing.
 * - Agents without a valid id are legacy: identity fields are omitted from the
 *   wire and the service assigns the reserved @legacy bucket.
 */
export function identify(agent, subagents) {
  let rawId;
  try { rawId = agent && agent.id; } catch { rawId = undefined; }
  if (!isValidAgentId(rawId)) return { legacy: true };
  const agentId = rawId;
  let name;
  try {
    const service = typeof subagents === 'function' ? subagents() : subagents;
    if (service && typeof service.namesOf === 'function') {
      const names = service.namesOf(agent);
      name = normalizeAgentName(names && names.self);
    }
  } catch { /* optional service unavailable */ }
  const identity = { legacy: false, agent_id: agentId, agent_name: name || fallbackAgentName(agentId) };
  try {
    const header = agentHeader(agent);
    if (header && header.origin === 'subagent') {
      const parent = header.parentSession;
      if (isValidAgentId(parent) && parent !== agentId) identity.parent_agent_id = parent;
    }
  } catch { /* omit ambiguous parent */ }
  return identity;
}

/** The additive top-level fields for one identified Agent (empty for legacy). */
export function identityPayload(identity) {
  if (!identity || identity.legacy || !isValidAgentId(identity.agent_id)) return {};
  const out = {
    agent_id: identity.agent_id,
    agent_name: normalizeAgentName(identity.agent_name) || fallbackAgentName(identity.agent_id),
  };
  if (isValidAgentId(identity.parent_agent_id) && identity.parent_agent_id !== identity.agent_id) {
    out.parent_agent_id = identity.parent_agent_id;
  }
  return out;
}

/** Check a publish/heartbeat response against the identity the request sent.
 * This mirrors the Python client's additive echo contract: identity-less
 * legacy calls stay valid, while an explicit agent_id must be echoed. A
 * supplied display name must match (normalized), and a non-null parent must
 * match. A root omits parent on the request; the service may echo null or
 * omit it and both remain valid. Returns null when accepted, else a reason. */
export function identityEchoError(actual, expected) {
  if (!expected || expected.agent_id == null) return null;
  if (!actual || typeof actual !== 'object' || actual.agent_id !== expected.agent_id) {
    return 'panel did not echo agent identity fields (agent_id)';
  }
  const expectedName = typeof expected.agent_name === 'string' ? normalizeAgentName(expected.agent_name) : undefined;
  if (expectedName !== undefined && actual.agent_name !== expectedName) {
    return 'panel did not echo agent identity fields (agent_name)';
  }
  if (expected.parent_agent_id != null && actual.parent_agent_id !== expected.parent_agent_id) {
    return 'panel did not echo agent identity fields (parent_agent_id)';
  }
  return null;
}

/** Merge a fresh observation into the last known identity for one Agent.
 * Parentage, once known, is sticky: DSH's projection is immutable and the
 * service rejects clearing/rebinding it with 409. A real display name is not
 * erased by a temporarily missing header/names service fallback; a real fresh
 * (possibly renamed) name still wins. */
function mergeIdentity(previous, next) {
  const prev = previous && !previous.legacy && isValidAgentId(previous.agent_id) ? previous : null;
  const candidate = next && !next.legacy && isValidAgentId(next.agent_id) ? next : null;
  if (!candidate) return prev ? { ...prev } : { legacy: true };
  const id = candidate.agent_id;
  const nextName = normalizeAgentName(candidate.agent_name);
  const nextParent = isValidAgentId(candidate.parent_agent_id) && candidate.parent_agent_id !== id
    ? candidate.parent_agent_id : undefined;
  if (!prev || prev.agent_id !== id) {
    const out = { legacy: false, agent_id: id, agent_name: nextName || fallbackAgentName(id) };
    if (nextParent) out.parent_agent_id = nextParent;
    return out;
  }
  const fallback = fallbackAgentName(id);
  const prevName = normalizeAgentName(prev.agent_name) || fallback;
  const isFallback = (name) => !name || name === fallback;
  let name;
  if (nextName && !isFallback(nextName)) name = nextName;
  else if (!isFallback(prevName)) name = prevName;
  else name = nextName || prevName || fallback;
  const prevParent = isValidAgentId(prev.parent_agent_id) && prev.parent_agent_id !== id
    ? prev.parent_agent_id : undefined;
  const parent = prevParent || nextParent;
  const out = { legacy: false, agent_id: id, agent_name: name };
  if (parent) out.parent_agent_id = parent;
  return out;
}

/** Strip duplicated progress labels and collapse whitespace. */
export function cleanPublicText(value) {
  let text = String(value == null ? '' : value).replace(/\s+/g, ' ').trim();
  const prefix = /^(?:【已完成】|已完成|正在做|进展|进度|接下来|下一步)\s*[:：]\s*/;
  for (let i = 0; i < 3; i++) {
    const next = text.replace(prefix, '').trim();
    if (next === text) break;
    text = next;
  }
  return text;
}

/** Condense a public summary at a natural punctuation boundary. */
export function compactSummary(value, limit = SUMMARY_LIMIT) {
  const text = cleanPublicText(value);
  const chars = Array.from(text);
  if (chars.length <= limit) return { text, truncated: false, originalChars: chars.length };
  const head = chars.slice(0, limit).join('');
  for (const marks of ['。！？!?；;', '，,、：:']) {
    let pos = -1;
    for (const mark of marks) pos = Math.max(pos, head.lastIndexOf(mark));
    if (pos >= Math.floor(limit * 0.55)) {
      return {
        text: marks[0] === '。' ? head.slice(0, pos + 1).trimEnd() : head.slice(0, pos).trimEnd() + '…',
        truncated: true,
        originalChars: chars.length,
      };
    }
  }
  return { text: chars.slice(0, limit - 1).join('').trimEnd() + '…', truncated: true, originalChars: chars.length };
}

/** Stable fallback text. Elapsed time is never Agent content; the panel owns it.
 *
 * Deliberately constant so repeated runtime pulses for the same Agent hash
 * identically and the service deduplicates them instead of animating a new
 * message every pulse.
 */
export function pulseText() {
  return '正在处理当前任务。';
}

/** Legacy helper retained for compatibility. Only a real subagent header
 * classifies a session as a child; a bare parentSession does not. */
export function isPrimaryAgent(agent) {
  try {
    const header = agentHeader(agent);
    return !(header && header.origin === 'subagent');
  } catch {
    return true;
  }
}

/** Safe diagnostics: shape only, never prompt/message/tool content. */
export function describeAgent(agent) {
  const facts = {};
  try {
    facts.keys = Object.keys(agent || {}).slice(0, 24);
    facts.status = agent && (agent.status || agent.state || agent.phase) || null;
    facts.id = tail(agent && agent.id);
    facts.sessionKeys = Object.keys(agent && agent.session || {}).slice(0, 24);
    facts.metaKeys = Object.keys(agent && agent.meta || {}).slice(0, 24);
    facts.headerKeys = Object.keys(agent && agent.session && agent.session.header || {}).slice(0, 24);
  } catch (error) {
    facts.error = errorText(error);
  }
  return JSON.stringify(facts);
}

export class AgentProgressWatchdog {
  constructor(io, options = {}) {
    if (!io || typeof io.publishEvent !== 'function' || typeof io.postHeartbeat !== 'function') {
      throw new TypeError('watchdog needs publishEvent and postHeartbeat');
    }
    this.io = io;
    this.settings = { ...DEFAULTS };
    for (const key of Object.keys(DEFAULTS)) {
      if (Number.isFinite(options[key]) && options[key] >= 0) this.settings[key] = Number(options[key]);
    }
    this.now = typeof options.now === 'function' ? options.now : () => Date.now();
    this.logger = typeof options.logger === 'function' ? options.logger : () => {};
    this._subagents = options.subagents;
    /** Active running turns only (agent id -> turn); settling turns stay owned by their actor queue. */
    this._running = new Map();
    /** Live actors only. An actor is reclaimed after its last turn settles and
     * its per-Agent queue and heartbeat state have drained. */
    this._actors = new Map();
    /** Lightweight durable per-id state: merged identity plus weak references
     * to live Agent shapes seen for this id. Only needed after an actor is
     * reclaimed, to keep parent/name bindings sticky and supersede old refs. */
    this._bindings = new Map();
    /** Weakly marks superseded Agent references so late events cannot mutate a
     * newer turn/identity, without retaining historical Agent objects. */
    this._staleRefs = new WeakSet();
    /** Monotonic capture ordinal used to order concurrent explicit reports. */
    this._reportSeq = 0;
    this._timer = null;
    this._disposed = false;
  }

  log(message) {
    try { this.logger(`[${new Date(this.now()).toISOString()}] ${message}`); } catch { /* diagnostics never break progress */ }
  }

  start() {
    if (this._disposed || this._timer) return;
    this._timer = setInterval(() => { this._tick().catch((error) => this.log(`tick_error ${errorText(error)}`)); }, this.settings.tickMs);
    this._timer.unref?.();
  }

  dispose() {
    this._disposed = true;
    if (this._timer) clearInterval(this._timer);
    this._timer = null;
    this._running.clear();
    for (const actor of this._actors.values()) {
      actor.currentTurn = null;
      actor.agentRef = null;
      actor.heartbeat.pendingRunning = false;
      actor.heartbeat.pendingIdle = false;
      actor.heartbeat.retryAt = 0;
    }
    this._actors.clear();
    this._bindings.clear();
    this._staleRefs = new WeakSet();
  }

  _subagentsService() {
    try { return typeof this._subagents === 'function' ? this._subagents() : this._subagents; } catch { return undefined; }
  }

  _identify(agent) {
    return identify(agent, this._subagentsService());
  }

  _agentId(agent) {
    try {
      const id = agent && agent.id;
      return isValidAgentId(id) ? id : null;
    } catch {
      return null;
    }
  }

  _binding(id) {
    let binding = this._bindings.get(id);
    if (!binding) {
      binding = { identity: undefined, refs: [] };
      this._bindings.set(id, binding);
    }
    return binding;
  }

  _pruneBinding(binding) {
    if (!binding || !Array.isArray(binding.refs)) return;
    binding.refs = binding.refs.filter((weak) => {
      try { return weak.deref() !== undefined; } catch { return false; }
    });
  }

  _rememberRef(binding, ref) {
    if (!binding || !ref || (typeof ref !== 'object' && typeof ref !== 'function')) return;
    this._pruneBinding(binding);
    for (const weak of binding.refs) {
      let live;
      try { live = weak.deref(); } catch { live = undefined; }
      if (live === ref) return;
    }
    try { binding.refs.push(new WeakRef(ref)); } catch { /* non-referenceable shape */ }
  }

  /** Mark every other live shape previously seen for this id as superseded.
   * The chosen ref is kept; dead weak refs disappear without retaining Agents. */
  _markOtherRefsStale(binding, keep) {
    if (!binding) return;
    const remaining = [];
    for (const weak of binding.refs) {
      let ref;
      try { ref = weak.deref(); } catch { ref = undefined; }
      if (!ref) continue;
      if (ref === keep) remaining.push(weak);
      else this._staleRefs.add(ref);
    }
    binding.refs = remaining;
  }

  _mergeActorIdentity(actor, candidate) {
    if (!actor || !candidate || candidate.legacy || candidate.agent_id !== actor.id) return actor && actor.identity;
    const merged = mergeIdentity(actor.identity, candidate);
    actor.identity = merged;
    const binding = this._binding(actor.id);
    binding.identity = merged;
    if (actor.currentTurn && actor.currentTurn.status === 'running') actor.currentTurn.identity = merged;
    return merged;
  }

  /** Resolve the effective, sticky identity for an Agent (also used by the
   * explicit publish tool before it builds its event). Superseded refs may
   * read the last known identity but can never rewrite it. */
  identityFor(agent) {
    if (this._disposed) return this._identify(agent);
    const id = this._agentId(agent);
    if (!id) return { legacy: true };
    const binding = this._binding(id);
    if (this._isStaleRef(null, agent)) return binding.identity || this._identify(agent);
    const fresh = this._identify(agent);
    if (fresh.legacy || fresh.agent_id !== id) return binding.identity || fresh;
    const merged = mergeIdentity(binding.identity, fresh);
    binding.identity = merged;
    this._rememberRef(binding, agent);
    const actor = this._actors.get(id);
    if (actor) {
      actor.identity = merged;
      if (actor.currentTurn && actor.currentTurn.status === 'running') actor.currentTurn.identity = merged;
    }
    return merged;
  }

  discover(agents) {
    if (this._disposed || !agents) return;
    for (const agent of agents) {
      if (!agent) continue;
      if (!this._agentId(agent)) continue;
      this.log(`discover ${describeAgent(agent)}`);
      const status = agent.status || agent.state || agent.phase;
      if (status === 'running') this._start(agent, 'discovered');
    }
  }

  onStatus(payload) {
    if (this._disposed) return undefined;
    const agent = payload && payload.agent;
    const status = payload && payload.status;
    if (!agent || !this._agentId(agent)) return undefined;
    this.log(`status ${tail(agent.id)} ${String(status)}`);
    if (status === 'running') return this._start(agent, 'event');
    if (status === 'idle') return this._end(agent, 'idle');
    return undefined;
  }

  onDisposed(payload) {
    if (this._disposed) return undefined;
    const agent = payload && payload.agent;
    if (!agent || !this._agentId(agent)) return undefined;
    return this._end(agent, 'disposed');
  }

  /** Observe real DSH round boundaries. `session.id` is the same stable
   * Agent.id used by agent/status. Only turn/start and turn/end are read;
   * no message, tool argument or result content is inspected. */
  onSessionEvent(session, event) {
    if (this._disposed) return undefined;
    const type = event && event.type;
    if (type !== 'turn/start' && type !== 'turn/end') return undefined;
    const id = this._agentId(session);
    if (!id) return undefined;
    const turnNumber = event.data && event.data.turn;
    if (!Number.isInteger(turnNumber) || turnNumber < 0) return undefined;
    if (type === 'turn/end' && !this._actors.has(id)) {
      // An orphan end (for example after the plugin started mid-turn) must
      // not allocate an empty actor with no turn and therefore no reclaim path.
      this.log(`turn_end_ignored ${tail(id)} turn=${turnNumber}`);
      return undefined;
    }
    let actor = this._actors.get(id);
    if (!actor) {
      const fresh = this._identify(session);
      if (fresh.legacy || fresh.agent_id !== id) return undefined;
      const binding = this._binding(id);
      const merged = mergeIdentity(binding.identity, fresh);
      binding.identity = merged;
      actor = this._newActor(id, merged);
    } else {
      this._mergeActorIdentity(actor, this._identify(session));
    }
    if (type === 'turn/start') return this._startEventTurn(actor, turnNumber);
    return this._endEventTurn(actor, turnNumber, event.data && event.data.reason);
  }

  /** Observe only the public tool name and error boolean, never arguments/results.
   * An explicit exec.agent binds to that exact actor. Without exec.agent the
   * observation is attributed only when exactly one turn is active; with
   * multiple active turns attribution is ambiguous and ignored. */
  onToolResult(exec, result) {
    if (this._disposed) return;
    const name = String(exec && exec.name || '');
    if (!name || name.startsWith('agent_panel_')) return;
    const agent = exec && exec.agent;
    let turn = null;
    if (agent) {
      const id = this._agentId(agent);
      if (!id) return;
      const actor = this._actors.get(id);
      if (actor && !this._isStaleRef(null, agent) && actor.currentTurn && actor.currentTurn.status === 'running') {
        turn = actor.currentTurn;
      }
      if (!turn) return;
    } else {
      const running = [...this._running.values()].filter((t) => t.status === 'running');
      if (running.length !== 1) {
        if (running.length > 1) this.log('tool_unattributed_multiple_agents');
        return;
      }
      turn = running[0];
    }
    turn.toolCalls += 1;
    turn.lastToolAt = this.now();
    if (result && result.isError) turn.toolErrors += 1;
    this.log(`tool ${tail(turn.id)} name=${name.slice(0, 48)} error=${Boolean(result && result.isError)} count=${turn.toolCalls}`);
  }

  /** Capture the exact running turn before an async explicit publish starts.
   * Passing this token back to observedExplicit prevents a late ack from the
   * previous turn from updating a newer turn of the same Agent. */
  captureTurn(agent) {
    if (this._disposed || !agent) return null;
    const id = this._agentId(agent);
    if (!id) return null;
    if (this._isStaleRef(null, agent)) return null;
    const actor = this._actors.get(id);
    const turn = actor && actor.currentTurn;
    if (!turn || turn.status !== 'running') return null;
    if (!actor.agentRef) {
      actor.agentRef = agent;
      this._rememberRef(actor.binding, agent);
    }
    // A fresh opaque view per capture carries the ordering ordinal. Multiple
    // concurrent captures of one shared Turn must not overwrite each other.
    const token = Object.create(turn);
    token.id = id;
    token.turn = turn;
    token.reportSeq = ++this._reportSeq;
    return token;
  }

  /** Called by agent_panel_publish only after the service acknowledged it.
   * info.turnToken (preferred) pins the turn captured before the network call;
   * info.agent pins the exact live Agent. Legacy calls with neither are
   * accepted only when exactly one turn is running. */
  observedExplicit(info = {}) {
    if (this._disposed) return;
    let turn = null;
    let reportSeq = null;
    const hasToken = Object.prototype.hasOwnProperty.call(info, 'turnToken');
    if (hasToken) {
      const token = info.turnToken;
      if (!token || typeof token !== 'object') { this.log('explicit_ack_without_running_tracker'); return; }
      const shared = token.turn && typeof token.turn === 'object' ? token.turn : token;
      const id = shared.id || token.id;
      const actor = this._actors.get(id);
      const valid = actor && shared.id === id
        && (shared.status === 'running' || shared.status === 'settling')
        && (shared.status === 'settling' || actor.currentTurn === shared);
      if (!valid) {
        this.log(`explicit_ack_stale ${tail(id)} status=${String(info.status || 'in_progress')}`);
        return;
      }
      turn = shared;
      // Tokens created by captureTurn carry a strictly increasing reportSeq.
      // A bare Turn object is only a legacy token: order its arrival too.
      reportSeq = Number.isInteger(token.reportSeq) && token.reportSeq >= 0 ? token.reportSeq : ++this._reportSeq;
    } else if (info.agent) {
      const agent = info.agent;
      const id = this._agentId(agent);
      const actor = id ? this._actors.get(id) : null;
      if (!actor || !actor.currentTurn || actor.currentTurn.status !== 'running' || this._isStaleRef(null, agent)) {
        this.log('explicit_ack_without_running_tracker');
        return;
      }
      turn = actor.currentTurn;
      reportSeq = ++this._reportSeq;
    } else if (info.agentId) {
      const actor = this._actors.get(info.agentId);
      if (!actor || !actor.currentTurn || actor.currentTurn.status !== 'running') {
        this.log('explicit_ack_without_running_tracker');
        return;
      }
      turn = actor.currentTurn;
      reportSeq = ++this._reportSeq;
    } else {
      const running = [...this._running.values()].filter((t) => t.status === 'running');
      if (running.length !== 1) {
        this.log(running.length > 1 ? 'explicit_ack_ambiguous_agents' : 'explicit_ack_without_running_tracker');
        return;
      }
      turn = running[0];
      reportSeq = ++this._reportSeq;
    }
    const status = String(info.status || 'in_progress');
    if (info.deduplicated) {
      // A deduplicated response points at an existing event. Only seq values
      // already accepted by this turn prove membership; wall clock (especially
      // the same millisecond as a prior turn) is never evidence.
      if (!(turn.acceptedSeqs instanceof Set) || info.seq == null || !turn.acceptedSeqs.has(info.seq)) {
        this.log(`explicit_duplicate_ignored ${tail(turn.id)} status=${status} matched_seq=${info.seq == null ? '?' : info.seq}`);
        return;
      }
      if (TERMINAL.has(status)) {
        const applied = this._applyExplicitOutcome(turn, reportSeq, status, true);
        this.log(`${applied ? 'explicit_duplicate_same_turn' : 'explicit_ack_superseded'} ${tail(turn.id)} status=${status} matched_seq=${info.seq == null ? '?' : info.seq}`);
        return;
      }
      this.log(`explicit_duplicate_same_turn ${tail(turn.id)} status=${status} matched_seq=${info.seq == null ? '?' : info.seq}`);
      return;
    }
    if (info.seq != null) turn.acceptedSeqs.add(info.seq);
    const applied = this._applyExplicitOutcome(turn, reportSeq, status, false);
    if (!applied) {
      this.log(`explicit_ack_superseded ${tail(turn.id)} status=${status} report_seq=${reportSeq}`);
      return;
    }
    if (TERMINAL.has(status)) this.log(`explicit_final ${tail(turn.id)} status=${status} seq=${info.seq == null ? '?' : info.seq}`);
    else this.log(`explicit_progress ${tail(turn.id)} status=${status} seq=${info.seq == null ? '?' : info.seq}`);
  }

  /** Latest captured report wins. A terminal stays sticky against any older
   * reportSeq ack; only a strictly later capture may reopen it. */
  _applyExplicitOutcome(turn, reportSeq, status, deduplicated) {
    if (!Number.isFinite(reportSeq) || reportSeq <= (turn.lastExplicitReportSeq || 0)) return false;
    turn.lastExplicitReportSeq = reportSeq;
    turn.explicitStarted = true;
    if (!deduplicated) turn.lastExplicitAt = this.now();
    if (TERMINAL.has(status)) {
      turn.explicitFinal = true;
      turn.finalStatus = status;
      turn.lastExplicitStatus = status;
    } else {
      turn.explicitFinal = false;
      turn.finalStatus = '';
      turn.lastExplicitStatus = status;
    }
    return true;
  }

  /** Publish one explicit report on the same per-Agent FIFO as automatic
   * pulses and unreported outcomes. The returned promise is this call's own
   * queued result (it never waits on the queue from inside its own task).
   * Different Agents have independent chains and proceed in parallel. */
  publishExplicit(agent, event, options = {}) {
    if (this._disposed) return Promise.reject(new Error('watchdog disposed'));
    const id = this._agentId(agent);
    let actor = id ? this._actors.get(id) : null;
    if (id && !actor) {
      const identity = this.identityFor(agent);
      actor = this._newActor(id, identity);
      if (!this._isStaleRef(null, agent)) actor.agentRef = agent;
    }
    const run = async () => {
      if (this._disposed) throw new Error('watchdog disposed');
      const result = await this.io.publishEvent(event);
      const expected = {
        agent_id: event && event.agent_id,
        agent_name: event && event.agent_name,
        parent_agent_id: event && event.parent_agent_id,
      };
      this._assertEventAcknowledged(result, expected, 'explicit update');
      const saved = result.event;
      const acknowledged = {
        agent,
        status: options.status || (event.data && event.data.status) || 'in_progress',
        channel: event.channel, slot: event.slot, kind: event.kind,
        seq: saved.seq, deduplicated: Boolean(result.deduplicated),
      };
      if (Object.prototype.hasOwnProperty.call(options, 'turnToken')) acknowledged.turnToken = options.turnToken;
      this.observedExplicit(acknowledged);
      return result;
    };
    return actor ? this._enqueue(actor, run) : run();
  }

  _newActor(id, identity) {
    const binding = this._binding(id);
    if (identity && !identity.legacy) binding.identity = identity;
    const actor = {
      id,
      binding,
      identity: binding.identity || identity,
      agentRef: null,
      agentStatus: null,
      currentTurn: null,
      chain: Promise.resolve(),
      pendingJobs: 0,
      heartbeat: {
        inFlight: false, pendingRunning: false, pendingIdle: false,
        errorLogged: false, idleErrorLogged: false, lastAt: 0,
        failures: 0, retryAt: 0,
      },
    };
    this._actors.set(id, actor);
    return actor;
  }

  /** A reference from a superseded live Agent instance (same Session id). */
  _isStaleRef(actor, agent) {
    try { return Boolean(agent && this._staleRefs.has(agent)); } catch { return false; }
  }

  /** Per-Agent FIFO for explicit reports, automatic pulses and unreported
   * outcomes. Different actors have independent chains and run in parallel.
   * The run promise reflects the task's own outcome; the chain itself recovers
   * from failures so one reporting error cannot poison later tasks. */
  _enqueue(actor, task) {
    actor.pendingJobs += 1;
    const run = actor.chain.then(() => task());
    actor.chain = run.then(
      () => undefined,
      (error) => { this.log(`queue_task_error ${errorText(error)}`); return undefined; },
    );
    return run.finally(() => {
      actor.pendingJobs = Math.max(0, actor.pendingJobs - 1);
      this._maybeReclaim(actor);
    });
  }

  /** Drop every strong Agent reference once no turn, queued task or heartbeat
   * state remains. Weak refs + the global stale WeakSet retain supersession
   * protection without pinning history. */
  _maybeReclaim(actor) {
    if (!actor || this._disposed || this._actors.get(actor.id) !== actor) return false;
    if (actor.currentTurn || actor.agentStatus === 'running' || actor.pendingJobs > 0) return false;
    const hb = actor.heartbeat;
    if (hb.inFlight || hb.pendingRunning || hb.pendingIdle || hb.retryAt > 0) return false;
    actor.agentRef = null;
    this._actors.delete(actor.id);
    this.log(`actor_reclaimed ${tail(actor.id)}`);
    return true;
  }

  _heartbeat(actor, state, options = {}) {
    if (this._disposed) return;
    const hb = actor.heartbeat;
    let changed = false;
    if (state === 'running') {
      if (actor.agentStatus !== 'running') return;
      changed = !hb.pendingRunning || hb.pendingIdle;
      hb.pendingRunning = true;
      hb.pendingIdle = false;
    } else {
      if (actor.agentStatus === 'running') return;
      changed = !hb.pendingIdle || hb.pendingRunning;
      hb.pendingIdle = true;
      hb.pendingRunning = false;
    }
    if (options.fresh || changed) {
      hb.failures = 0;
      hb.retryAt = 0;
    }
    if (hb.inFlight) return;
    if (this.now() < (hb.retryAt || 0)) return;
    return this._drainHeartbeat(actor);
  }

  /** Single-flight heartbeat drain driven by agent.status, not by a single
   * turn. Pending flags coalesce state changes; a failed request rearms the
   * still-current state and is retried by _tick with exponential backoff. */
  async _drainHeartbeat(actor) {
    const hb = actor.heartbeat;
    if (hb.inFlight || this._disposed) return;
    hb.inFlight = true;
    try {
      while (!this._disposed) {
        let next;
        if (actor.agentStatus === 'running') {
          if (!hb.pendingRunning) { hb.pendingIdle = false; break; }
          next = 'running';
        } else {
          if (!hb.pendingIdle) { hb.pendingRunning = false; break; }
          next = 'idle';
        }
        if (this.now() < (hb.retryAt || 0)) break;
        if (next === 'running') {
          hb.pendingRunning = false;
          if (actor.currentTurn && actor.currentTurn.status === 'running') actor.currentTurn.lastHeartbeatAt = this.now();
        } else {
          hb.pendingIdle = false;
        }
        hb.lastAt = this.now();
        const identity = identityPayload(actor.identity);
        try {
          const ack = await this.io.postHeartbeat(next, identity);
          if (this._disposed) break;
          if (!this._heartbeatAcknowledged(ack, identity)) {
            const echoError = identityEchoError(ack, identity);
            throw new Error(`panel did not acknowledge heartbeat identity${echoError ? `: ${echoError}` : ''}`);
          }
          hb.failures = 0;
          hb.retryAt = 0;
          if (next === 'running') {
            if (hb.errorLogged) { this.log(`heartbeat_recovered ${tail(actor.id)}`); hb.errorLogged = false; }
          } else {
            if (hb.idleErrorLogged) this.log(`heartbeat_idle_recovered ${tail(actor.id)}`);
            hb.idleErrorLogged = false;
          }
        } catch (error) {
          if (this._disposed) break;
          // The desired state changed while this request was in flight; let
          // the loop immediately serve the new state instead of penalizing it.
          if ((next === 'running' && actor.agentStatus !== 'running')
            || (next === 'idle' && actor.agentStatus === 'running')) continue;
          hb.failures = Math.min((hb.failures || 0) + 1, 8);
          const base = Math.max(1, Number(this.settings.heartbeatIntervalMs) || 1);
          const delay = Math.min(30000, base * (2 ** Math.min(hb.failures - 1, 5)));
          hb.retryAt = this.now() + delay;
          if (next === 'idle') {
            hb.pendingIdle = true;
            if (!hb.idleErrorLogged) { this.log(`heartbeat_idle_error ${tail(actor.id)} ${errorText(error)}`); hb.idleErrorLogged = true; }
          } else if (!hb.errorLogged) {
            hb.pendingRunning = true;
            this.log(`heartbeat_error ${tail(actor.id)} ${errorText(error)}`);
            hb.errorLogged = true;
          }
          if (next === 'running') hb.pendingRunning = true;
          break;
        }
      }
    } finally {
      hb.inFlight = false;
      if (!this._disposed) this._maybeReclaim(actor);
    }
  }

  /** A heartbeat response only counts when it echoes the full identity the
   * request declared: agent_id always, plus a supplied agent_name / non-null
   * parent_agent_id. A bare boolean is accepted only for legacy calls. */
  _heartbeatAcknowledged(ack, identity) {
    if (!ack) return false;
    if (typeof ack === 'boolean') return ack === true && !(identity && identity.agent_id);
    if (ack.ok === false) return false;
    if (identity && identity.agent_id) return !identityEchoError(ack, identity);
    return true;
  }

  _assertEventAcknowledged(eventResult, identity, what) {
    if (!eventResult || !eventResult.event) throw new Error(`panel did not acknowledge ${what}`);
    if (identity && identity.agent_id) {
      const error = identityEchoError(eventResult.event, identity);
      if (error) throw new Error(`${error} for ${what}`);
    }
  }

  _createTurn(actor, agentRef, options = {}) {
    const now = this.now();
    return {
      id: actor.id, agentRef: agentRef || null, identity: actor.identity,
      status: 'running', startedAt: options.startedAt == null ? now : options.startedAt, lastSeenAt: now,
      discoveredVia: options.via || 'event', via: options.via || 'event',
      eventBound: Boolean(options.eventBound), turnNumber: options.turnNumber == null ? null : options.turnNumber,
      toolCalls: 0, toolErrors: 0, lastToolAt: 0,
      explicitStarted: false, explicitFinal: false, lastExplicitStatus: '', finalStatus: '',
      lastExplicitReportSeq: 0, acceptedSeqs: new Set(),
      autoPublished: false, autoFinalPublished: false, lastExplicitAt: 0, lastAutoAt: 0,
      lastHeartbeatAt: now, postingAuto: false,
    };
  }

  _startEventTurn(actor, turnNumber) {
    if (this._disposed) return null;
    const now = this.now();
    const existing = actor.currentTurn;
    if (existing && existing.status === 'running') {
      if (!existing.eventBound) {
        // The first real turn/start claims the provisional status-created turn
        // rather than resetting counters/acks or emitting a duplicate turn.
        existing.eventBound = true;
        existing.turnNumber = turnNumber;
        existing.lastSeenAt = now;
        existing.identity = actor.identity;
        if (actor.agentStatus !== 'running') {
          actor.agentStatus = 'running';
          this._heartbeat(actor, 'running', { fresh: true });
        }
        this.log(`turn_start_claim ${tail(actor.id)} turn=${turnNumber}`);
        return existing;
      }
      if (existing.turnNumber === turnNumber) {
        existing.lastSeenAt = now;
        return existing;
      }
      // A prior turn never delivered its end. Settle it in the FIFO and open
      // a fresh turn; the new turn inherits none of its flags/counters.
      this.log(`turn_end_missing ${tail(actor.id)} turn=${String(existing.turnNumber)} next=${turnNumber}`);
      this._detachTurn(actor, existing, 'superseded');
    }
    const wasRunning = actor.agentStatus === 'running';
    if (!wasRunning) actor.agentStatus = 'running';
    const turn = this._createTurn(actor, actor.agentRef, {
      via: 'session/event', eventBound: true, turnNumber, startedAt: now,
    });
    actor.currentTurn = turn;
    this._running.set(actor.id, turn);
    this.log(`turn_start ${tail(actor.id)} turn=${turnNumber}`);
    if (!wasRunning) this._heartbeat(actor, 'running', { fresh: true });
    return turn;
  }

  _endEventTurn(actor, turnNumber, reason) {
    const turn = actor.currentTurn;
    if (!turn || turn.status !== 'running') {
      this.log(`turn_end_ignored ${tail(actor.id)} turn=${turnNumber}`);
      return undefined;
    }
    if (turn.eventBound && turn.turnNumber !== turnNumber) {
      this.log(`turn_end_mismatch ${tail(actor.id)} current=${String(turn.turnNumber)} matched=${turnNumber}`);
      return undefined;
    }
    if (!turn.eventBound) {
      turn.eventBound = true;
      turn.turnNumber = turnNumber;
    }
    const kind = reason && typeof reason === 'object' ? reason.kind : reason;
    return this._detachTurn(actor, turn, kind ? `turn_end:${kind}` : 'turn_end');
  }

  _detachTurn(actor, turn, reason) {
    if (actor.currentTurn === turn) actor.currentTurn = null;
    if (this._running.get(actor.id) === turn) this._running.delete(actor.id);
    turn.status = 'settling';
    turn.endedAt = this.now();
    turn.endReason = reason;
    return this._enqueue(actor, () => this._finalizeTurn(actor, turn, reason));
  }

  _start(agent, via, knownIdentity) {
    if (this._disposed) return null;
    const id = this._agentId(agent);
    if (!id) return null;
    let actor = this._actors.get(id);
    // Stale check comes first: a late running event from an old shape must
    // not rewrite identity, refs, timestamps, or the active turn.
    if (this._isStaleRef(actor, agent)) {
      this.log(`stale_running ${tail(id)} ignored`);
      const existing = actor && actor.currentTurn;
      return existing && existing.status === 'running' ? existing : null;
    }
    const fresh = knownIdentity || this._identify(agent);
    if (!fresh || fresh.legacy || fresh.agent_id !== id) return null;
    const binding = this._binding(id);
    const identity = mergeIdentity(binding.identity, fresh);
    binding.identity = identity;
    this._rememberRef(binding, agent);
    if (!actor) actor = this._newActor(id, identity);
    else actor.identity = identity;
    const now = this.now();
    if (actor.agentStatus === 'running') {
      // Duplicate running for the same running phase (including between real
      // turns) is idempotent: no reset, no extra heartbeat, no new turn.
      actor.agentRef = agent;
      const existing = actor.currentTurn;
      if (existing && existing.status === 'running') {
        existing.lastSeenAt = now;
        existing.identity = identity;
        return existing;
      }
      return null;
    }
    // A new running phase/turn: every other live shape seen for this id is
    // superseded. Only weak refs survive, so history is not pinned.
    this._markOtherRefsStale(binding, agent);
    this._rememberRef(binding, agent);
    actor.agentRef = agent;
    actor.agentStatus = 'running';
    const turn = this._createTurn(actor, agent, { via, eventBound: false, turnNumber: null, startedAt: now });
    actor.currentTurn = turn;
    this._running.set(id, turn);
    this.log(`start ${tail(id)} via=${via}${identity.parent_agent_id ? ` parent=${tail(identity.parent_agent_id)}` : ''}`);
    this._heartbeat(actor, 'running', { fresh: true });
    return turn;
  }

  _end(agent, reason) {
    if (this._disposed) return;
    const id = this._agentId(agent);
    if (!id) return;
    const actor = this._actors.get(id);
    if (!actor) return;
    if (this._isStaleRef(actor, agent)) {
      // Late idle/disposed from an older Agent instance for the same id.
      this.log(`stale_${reason} ${tail(id)} ignored`);
      return;
    }
    const fresh = this._identify(agent);
    if (!fresh.legacy && fresh.agent_id === id) {
      this._mergeActorIdentity(actor, fresh);
      this._rememberRef(actor.binding, agent);
    }
    if (reason === 'disposed') this._staleRefs.add(agent);
    const turn = actor.currentTurn;
    const wasRunning = actor.agentStatus === 'running' || actor.heartbeat.pendingRunning || Boolean(turn);
    actor.agentStatus = 'idle';
    const job = turn && turn.status === 'running' ? this._detachTurn(actor, turn, reason) : null;
    if (wasRunning) this._heartbeat(actor, 'idle', { fresh: true });
    this._maybeReclaim(actor);
    return job || Promise.resolve();
  }

  async _finalizeTurn(actor, turn, reason) {
    if (this._disposed) {
      if (turn.status === 'settling') turn.status = 'ended';
      return;
    }
    try {
      const now = this.now();
      const elapsed = now - turn.startedAt;
      const substantive = turn.explicitStarted || turn.toolCalls > 0 || elapsed >= this.settings.substantiveMs;
      this.log(`end ${tail(turn.id)} reason=${reason} elapsed_ms=${elapsed} explicitFinal=${turn.explicitFinal} tools=${turn.toolCalls}`);
      if (!turn.explicitFinal && substantive && !this._disposed) {
        const identity = identityPayload(actor.identity);
        const event = {
          protocol: 'agent_panel.v1', source: 'dsh.agent', channel: 'agent.result', kind: 'state', slot: 'result',
          title: '', text: '本轮已结束，但没有提交公开结果。',
          data: { adapter: 'dsh-agent-panel-bundle', status: 'unreported', origin: 'runtime_watchdog', phase: 'ended_without_report' },
          visibility: 'public', priority: 'normal', ttl_ms: null,
          ...identity,
        };
        try {
          const eventResult = await this.io.publishEvent(event);
          this._assertEventAcknowledged(eventResult, identity, 'unreported outcome');
          if (!eventResult.deduplicated && turn.acceptedSeqs) turn.acceptedSeqs.add(eventResult.event.seq);
          turn.autoFinalPublished = true;
          this.log(`${eventResult.deduplicated ? 'auto_unreported_duplicate' : 'auto_unreported'} ${tail(turn.id)} seq=${eventResult.event.seq}`);
        } catch (error) {
          this.log(`auto_unreported_error ${tail(turn.id)} ${errorText(error)}`);
        }
      }
    } finally {
      if (turn.status === 'settling') turn.status = 'ended';
    }
  }

  async _tick() {
    if (this._disposed) return;
    const now = this.now();
    for (const actor of [...this._actors.values()]) {
      if (this._disposed) break;
      const hb = actor.heartbeat;
      if (actor.agentStatus === 'running') {
        // Heartbeat follows the running Agent phase, including gaps between
        // real turns while the same DSH driver is still running.
        if (now >= (hb.retryAt || 0) && now - hb.lastAt >= this.settings.heartbeatIntervalMs) {
          this._heartbeat(actor, 'running');
        }
      } else if (hb.pendingIdle && !hb.inFlight && now >= (hb.retryAt || 0)) {
        // Recover a failed idle heartbeat until acknowledged or superseded by
        // a fresh running phase.
        this._heartbeat(actor, 'idle');
      }
    }
    const jobs = [];
    for (const turn of [...this._running.values()]) {
      if (this._disposed) break;
      const actor = this._actors.get(turn.id);
      if (!actor || actor.currentTurn !== turn || turn.status !== 'running') continue;
      if (turn.explicitFinal || turn.postingAuto) continue;
      const elapsed = now - turn.startedAt;
      // Do not race an explicit start that is likely arriving in the grace window.
      if (!turn.explicitStarted && elapsed < this.settings.startGraceMs) continue;
      const sinceExplicit = turn.lastExplicitAt ? now - turn.lastExplicitAt : Number.POSITIVE_INFINITY;
      const sinceAuto = turn.lastAutoAt ? now - turn.lastAutoAt : Number.POSITIVE_INFINITY;
      if (sinceExplicit < this.settings.autoIntervalMs || sinceAuto < this.settings.autoIntervalMs) continue;
      turn.postingAuto = true;
      turn.lastAutoAt = now;
      jobs.push(this._enqueue(actor, async () => {
        try {
          // The queue may have waited behind an older turn's unreported fallback.
          if (this._disposed || turn.status !== 'running' || actor.currentTurn !== turn) return;
          const freshNow = this.now();
          if (turn.explicitFinal) return;
          if (turn.lastExplicitAt && freshNow - turn.lastExplicitAt < this.settings.autoIntervalMs) return;
          const text = pulseText();
          const identity = identityPayload(turn.identity);
          const event = {
            protocol: 'agent_panel.v1', source: 'dsh.agent', channel: 'agent.activity', kind: 'state', slot: 'runtime',
            title: '', text, data: { adapter: 'dsh-agent-panel-bundle', status: 'in_progress', origin: 'runtime_watchdog', phase: 'processing' },
            visibility: 'public', priority: 'normal', ttl_ms: this.settings.autoStateTtlMs,
            ...identity,
          };
          try {
            const eventResult = await this.io.publishEvent(event);
            this._assertEventAcknowledged(eventResult, identity, 'runtime progress');
            if (!eventResult.deduplicated && turn.acceptedSeqs) turn.acceptedSeqs.add(eventResult.event.seq);
            turn.autoPublished = true;
            turn.lastAutoAt = this.now();
            if (eventResult.deduplicated) {
              this.log(`auto_progress_duplicate ${tail(turn.id)} seq=${eventResult.event.seq} chars=${Array.from(text).length}`);
            } else {
              this.log(`auto_progress ${tail(turn.id)} seq=${eventResult.event.seq} chars=${Array.from(text).length}`);
            }
          } catch (error) {
            // lastAutoAt remains set: retry on the normal cadence instead of hammering.
            this.log(`auto_progress_error ${tail(turn.id)} ${errorText(error)}`);
          }
        } finally {
          turn.postingAuto = false;
        }
      }));
    }
    if (jobs.length) await Promise.all(jobs);
  }
}

export { TERMINAL, PUBLIC_CHANNEL };
