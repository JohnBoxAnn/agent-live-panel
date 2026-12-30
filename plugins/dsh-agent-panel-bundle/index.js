/** Host bridge: concise public Agent updates + runtime progress watchdog. */
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import {
  AgentProgressWatchdog, SUMMARY_LIMIT, cleanPublicText, compactSummary, identityPayload, isValidAgentId,
} from './watchdog.js';
import { autoStartPanel, isLoopbackPanelUrl } from './autostart.js';

export const name = 'dsh-agent-panel';
export const inject = ['tools'];

const SKILL_TEXT = fs.readFileSync(new URL('./skills/agent-live-panel/SKILL.md', import.meta.url), 'utf8');
const PUBLIC_MODES = Object.freeze(['debug', 'agent', 'concise']);
const ALL_MODES = Object.freeze(['debug', 'reasoning', 'agent', 'game', 'concise']);

/** Extra viewing modes are opt-in for local builds; the public profile has three. */
export function availableModes(env = process.env) {
  const enabled = /^(?:1|true|yes|on)$/i.test(String((env || {}).AGENT_PANEL_ENABLE_EXTRA_MODES || '').trim());
  return enabled ? [...ALL_MODES] : [...PUBLIC_MODES];
}

function homeDir() {
  return process.env.AGENT_PANEL_HOME || path.join(process.env.LOCALAPPDATA || os.homedir(), 'AgentPanel');
}
function panelBaseUrl() {
  if (process.env.AGENT_PANEL_URL) return process.env.AGENT_PANEL_URL.replace(/\/$/, '');
  const home = homeDir();
  let port = 32178;
  try { port = JSON.parse(fs.readFileSync(path.join(home, 'service.json'), 'utf8')).port || port; } catch {}
  return `http://127.0.0.1:${port}`;
}
function endpoint() {
  const url = panelBaseUrl();
  if (!isLoopbackPanelUrl(url)) {
    const error = new Error('AGENT_PANEL_URL must be an http://127.0.0.1 or http://localhost panel address');
    error.code = 'non_loopback_panel_url';
    throw error;
  }
  return { url, home: homeDir() };
}
function token(home) {
  return fs.readFileSync(path.join(home, 'write_token.txt'), 'utf8').trim();
}

/** Local diagnostics deliberately contain no prompt/assistant/tool payloads. */
function logWatchdog(line) {
  try {
    const home = homeDir();
    fs.mkdirSync(home, { recursive: true });
    const file = path.join(home, 'plugin_watchdog.log');
    try { if (fs.statSync(file).size > 262144) fs.truncateSync(file, 0); } catch {}
    fs.appendFileSync(file, String(line) + '\n', 'utf8');
  } catch {}
}

/**
 * Treat an optional DSH service as best-effort. A missing service may appear
 * later (waited through Cordis injection); a changed method is logged without
 * preventing the tools, watchdog, route, or panel autostart from loading.
 */
function withOptionalService(ctx, name, register) {
  const resolve = (owner) => {
    try {
      if (owner && typeof owner.get === 'function') {
        const service = owner.get(name);
        if (service) return service;
      }
    } catch { /* optional service */ }
    try { return owner ? owner[name] : undefined; } catch { return undefined; }
  };
  const safelyRegister = (service, owner) => {
    try {
      register(service, owner);
    } catch (error) {
      logWatchdog(`[compat] optional_service_setup_error ${name} ${String(error && error.message || error)}`);
    }
  };
  const service = resolve(ctx);
  if (service) {
    safelyRegister(service, ctx);
    return;
  }
  if (typeof ctx.inject === 'function') {
    try {
      ctx.inject([name], (serviceCtx) => {
        const late = resolve(serviceCtx);
        if (!late) {
          logWatchdog(`[compat] optional_service_unavailable ${name}`);
          return;
        }
        safelyRegister(late, serviceCtx);
      });
      return;
    } catch (error) {
      logWatchdog(`[compat] optional_service_wait_error ${name} ${String(error && error.message || error)}`);
      return;
    }
  }
  logWatchdog(`[compat] optional_service_unavailable ${name}`);
}

async function postJson(pathname, payload, timeoutMs = 2500) {
  const { url, home } = endpoint();
  const response = await fetch(url + pathname, {
    method: 'POST',
    headers: { 'content-type': 'application/json', authorization: 'Bearer ' + token(home) },
    body: JSON.stringify(payload), signal: AbortSignal.timeout(timeoutMs),
  });
  let body = {};
  try { body = await response.json(); } catch {}
  if (!response.ok) throw new Error(body.error || ('HTTP ' + response.status));
  return body;
}

export const SESSION_CONTEXT_PATH = '/agent-panel/session-context';
const MAX_SESSION_ROWS = 200;
const MAX_SESSION_BODY = 120_000;

function cleanSessionLabel(value) {
  if (typeof value !== 'string') return null;
  const cleaned = value.replace(/\s+/g, ' ').trim();
  return cleaned ? Array.from(cleaned).slice(0, 120).join('') : null;
}

/**
 * Narrow the browser's DSH Session list to display metadata the panel needs.
 * Identity stays the real SessionId; titles are used only as labels, and a
 * parent is accepted only as a valid non-self id (the DSH client sends it
 * solely for `origin === 'subagent'` rows).
 */
export function normalizeSessionContextPayload(input) {
  if (!input || typeof input !== 'object' || Array.isArray(input)) {
    const error = new Error('session context must be a JSON object');
    error.code = 'invalid';
    throw error;
  }
  const current = isValidAgentId(input.current_agent_id) ? input.current_agent_id : null;
  const rows = Array.isArray(input.sessions) ? input.sessions.slice(0, MAX_SESSION_ROWS) : [];
  const sessions = [];
  const seen = new Set();
  for (const row of rows) {
    if (!row || typeof row !== 'object' || !isValidAgentId(row.agent_id) || seen.has(row.agent_id)) continue;
    seen.add(row.agent_id);
    const entry = {
      agent_id: row.agent_id,
      title: cleanSessionLabel(row.title),
      fallback_title: cleanSessionLabel(row.fallback_title),
    };
    if (isValidAgentId(row.parent_agent_id) && row.parent_agent_id !== row.agent_id) {
      entry.parent_agent_id = row.parent_agent_id;
    }
    sessions.push(entry);
  }
  if (current && !seen.has(current)) {
    sessions.unshift({ agent_id: current, title: null, fallback_title: null });
    if (sessions.length > MAX_SESSION_ROWS) sessions.pop();
  }
  return { current_agent_id: current, sessions, view_ready: input.view_ready === true };
}

function readRequestBody(req, limit = MAX_SESSION_BODY) {
  return new Promise((resolve, reject) => {
    let done = false;
    let size = 0;
    const chunks = [];
    req.on('data', (chunk) => {
      if (done) return;
      size += chunk.length;
      if (size > limit) {
        done = true;
        const error = new Error('session context body is too large');
        error.code = 'too_large';
        reject(error);
        return;
      }
      chunks.push(chunk);
    });
    req.on('end', () => {
      if (done) return;
      done = true;
      resolve(Buffer.concat(chunks).toString('utf8'));
    });
    req.on('error', (error) => {
      if (done) return;
      done = true;
      reject(error);
    });
  });
}

export function installSessionContextRoute(ctx) {
  let web;
  try { web = typeof ctx.get === 'function' ? ctx.get('webServer') : undefined; } catch { /* optional service */ }
  if (!web || typeof web.register !== 'function') {
    // The Host web server may not exist yet during a fresh DSH boot. Wait for
    // that service instead of permanently missing route registration; in
    // tests or CLI-only compositions without injection we still degrade to
    // the diagnostic-only behavior.
    if (typeof ctx.inject === 'function') {
      try {
        ctx.inject(['webServer'], (webCtx) => installSessionContextRoute(webCtx));
        return;
      } catch (error) {
        logWatchdog(`[session-context] inject_error ${String(error && error.message || error)}`);
      }
    }
    logWatchdog('[session-context] web_route_unavailable');
    return;
  }
  const send = (res, status, body) => {
    res.statusCode = status;
    res.setHeader('content-type', 'application/json; charset=utf-8');
    res.setHeader('cache-control', 'no-store');
    res.end(JSON.stringify(body));
  };
  try {
    const dispose = web.register({
      kind: 'exact',
      path: SESSION_CONTEXT_PATH,
      auth: 'required',
      handler: async (req, res) => {
        if (req.method !== 'POST') {
          res.setHeader('allow', 'POST');
          return send(res, 405, { ok: false, error: 'method not allowed' });
        }
        let payload;
        try {
          payload = normalizeSessionContextPayload(JSON.parse(await readRequestBody(req)));
        } catch (error) {
          if (error && error.code === 'too_large') return send(res, 413, { ok: false, error: 'body too large' });
          return send(res, 400, { ok: false, error: 'invalid session context' });
        }
        try {
          const body = await postJson('/api/v1/session-context', payload, 1500);
          return send(res, 200, {
            ok: true, current_agent_id: body.current_agent_id, revision: body.revision,
          });
        } catch (error) {
          logWatchdog(`[session-context] panel_forward_error ${String(error && error.message || error)}`);
          return send(res, 502, { ok: false, error: 'independent panel service unavailable' });
        }
      },
    });
    if (typeof dispose === 'function') ctx.effect(() => () => { try { dispose(); } catch {} });
    logWatchdog(`[session-context] route_registered ${SESSION_CONTEXT_PATH}`);
  } catch (error) {
    logWatchdog(`[session-context] route_error ${String(error && error.message || error)}`);
  }
}

function normalizedTitle(value) {
  return String(value || '').replace(/\s+/g, ' ').trim().slice(0, 120);
}

export function apply(ctx, config = {}) {
  // LOAD-TIME HOOK — this is the plugin activation hook, not a tool/event
  // handler. DSH calls apply() when it loads (or recomposes) this Host plugin.
  // It invokes the packaged EXE once and starts waiting asynchronously; apply
  // never awaits it, and all failures are contained in autoStartPanel/logging.
  // Publish tools, heartbeats and the watchdog never call auto-start.
  if (config.autoStart !== false) {
    autoStartPanel({
      url: panelBaseUrl(),
      log: logWatchdog,
      waitMs: config.autoStartWaitMs,
      pollMs: config.autoStartPollMs,
    }).catch((error) => {
      logWatchdog(`[autostart] unexpected_error ${String(error && error.message || error)}`);
    });
  } else {
    logWatchdog('[autostart] skipped config_disabled');
  }
  installSessionContextRoute(ctx);
  const selectableModes = availableModes();
  // Bundle-owned runtime skill: discoverable and loadable on demand by the agent.
  withOptionalService(ctx, 'skills', (skills, owner) => {
    if (!skills || typeof skills.register !== 'function') {
      logWatchdog('[compat] skills_register_unavailable');
      return;
    }
    const removeSkill = skills.register({
      name: 'agent-live-panel',
      description: 'How to publish concise public progress to the independent Agent Live Panel, choose/release viewing modes, and respect its privacy boundaries.',
      whenToUse: 'Use for substantive multi-step work when reporting to the Agent Live Panel, choosing a display mode, or integrating public event streams.',
      content: SKILL_TEXT,
      source: 'bundled',
      invocation: { modelInvocable: true, userInvocable: true },
    });
    if (typeof removeSkill === 'function') {
      owner.effect(() => () => { try { removeSkill(); } catch {} });
    }
  });

  // The prompt asks for meaningful narrative. Runtime observation below makes
  // sure silence/forgetting is visible instead of trusting willpower alone.
  withOptionalService(ctx, 'systemPrompt', (systemPrompt, owner) => {
    if (!systemPrompt || typeof systemPrompt.section !== 'function') {
      logWatchdog('[compat] system_prompt_unavailable');
      return;
    }
    const removeReminder = systemPrompt.section({
      name: 'dsh-agent-panel-public-reporting',
      order: 800,
      text: 'PUBLIC AGENT PANEL REPORTING — the panel is a live information stream, keep it moving with genuinely new public information. The runtime watchdog provides a stable generic fallback and a heartbeat, but only you can report what is actually being learned or done. Without waiting for the user: (1) At the start of every substantive task—including a new bug-fix/verification follow-up—publish status="in_progress" BEFORE the first tool when possible. Do not reuse the previous task\'s completed state. (2) Publish another short update roughly every 2–4 meaningful tool steps or about every 15–20 seconds while work continues, and whenever there is a new finding, milestone, blocker, approach change, or you begin a long verification. Do not publish every tiny tool call or repeat yourself just to fill time: identical public content within the recent history window is hashed and deduplicated by the service, so repeating it will not create a new event. Never pad updates with timestamps, elapsed/uptime counters, “已持续 N 秒”, tick numbers or other always-changing metadata to pretend something is new. Time is the panel service\'s job; it already shows relative hints like “12 秒前”. (3) Keep every update to 1–2 short sentences, ideally ≤80 Chinese characters, hard-capped at 160 characters. State the useful result or next action in plain present-tense Chinese; omit headings, status prefixes, raw logs, channel/tool names, tool arguments, secrets and private reasoning. (4) When finished publish status="completed" with a concise outcome summary; use status="partial" with what remains or status="blocked" with the concrete blocker when appropriate. The panel shows only recent actual messages in arrival order. (5) A publish failure is only a reporting failure: continue the task and mention it if relevant. Never undo work because publishing failed.',
    });
    if (typeof removeReminder === 'function') {
      owner.effect(() => () => { try { removeReminder(); } catch {} });
    }
  });

  const getSubagents = () => {
    try {
      if (typeof ctx.get === 'function') {
        const service = ctx.get('subagents');
        if (service) return service;
      }
    } catch { /* optional service */ }
    try { return ctx.subagents; } catch { return undefined; }
  };
  const watchdog = new AgentProgressWatchdog({
    publishEvent: async (event) => {
      const body = await postJson('/api/v1/publish', event);
      return { event: body.event, deduplicated: Boolean(body.deduplicated) };
    },
    postHeartbeat: async (state, identity) => {
      const body = await postJson('/api/v1/heartbeat', { source: 'dsh.agent', state, ...(identity || {}) }, 1500);
      if (!body || body.ok !== true) throw new Error('panel did not acknowledge heartbeat');
      return body;
    },
  }, { ...config, subagents: getSubagents, logger: logWatchdog });
  watchdog.start();
  const watchDisposers = [];
  const attach = (eventName, listener) => {
    try {
      const dispose = ctx.on(eventName, (...args) => {
        try {
          const result = listener(...args);
          if (result && typeof result.then === 'function') {
            result.catch((error) => logWatchdog(`[watchdog] listener_error ${eventName} ${String(error && error.message || error)}`));
          }
        } catch (error) {
          logWatchdog(`[watchdog] listener_error ${eventName} ${String(error && error.message || error)}`);
        }
      });
      watchDisposers.push(dispose);
      logWatchdog(`[watchdog] listening ${eventName}`);
    } catch (error) {
      logWatchdog(`[watchdog] listener_error ${eventName} ${String(error && error.message || error)}`);
    }
  };
  // Event listeners are observers, not queue barriers: in particular an idle
  // status must not await a slow per-Agent publish queue or it could deadlock
  // the event emitter behind the very turn it is trying to settle.
  attach('agent/status', (payload) => { watchdog.onStatus(payload); });
  attach('agent/disposed', (payload) => { watchdog.onDisposed(payload); });
  attach('tools/result', (exec, result) => { watchdog.onToolResult(exec, result); });
  attach('session/event', (session, event) => { watchdog.onSessionEvent(session, event); });
  ctx.effect(() => () => {
    for (const dispose of watchDisposers) { try { if (typeof dispose === 'function') dispose(); } catch {} }
    watchdog.dispose();
  });
  try {
    const agents = typeof ctx.get === 'function' ? ctx.get('agents') : ctx.agents;
    if (agents && typeof agents.list === 'function') watchdog.discover(agents.list());
  } catch (error) {
    logWatchdog(`[watchdog] discover_error ${String(error && error.message || error)}`);
  }

  const registerTool = (definition) => {
    let tools;
    try { tools = typeof ctx.get === 'function' ? ctx.get('tools') : undefined; } catch {}
    if (!tools) { try { tools = ctx.tools; } catch {} }
    const toolName = String(definition && definition.name || 'unknown');
    if (!tools || typeof tools.register !== 'function') {
      logWatchdog(`[compat] tool_unavailable ${toolName}`);
      return;
    }
    try {
      const dispose = tools.register(definition);
      if (typeof dispose === 'function') {
        ctx.effect(() => () => { try { dispose(); } catch {} });
      }
    } catch (error) {
      logWatchdog(`[compat] tool_register_failed ${toolName} ${String(error && error.message || error)}`);
    }
  };

  registerTool({
    name: 'agent_panel_publish',
    description: 'Publish a concise PUBLIC update to the independent Agent Live Panel information stream. Call at task start (including follow-up fixes), about every 2–4 meaningful steps or 15–20 seconds, at findings/plan changes, and at completion, but only when there is genuinely new public content. One or two plain sentences, ideally ≤80 Chinese chars; longer text is condensed at a natural boundary. Never include elapsed/uptime/timestamps or changing counters; the service computes relative time and hash-deduplicates identical recent content (response deduplicated:true means no new event was created). Never expose private reasoning or credentials.',
    parameters: {
      type: 'object', additionalProperties: false,
      properties: {
        status: { type: 'string', enum: ['in_progress', 'blocked', 'partial', 'completed'], description: 'Use in_progress while working; completed/partial/blocked only for a terminal outcome. Terminal results stay sticky for the current turn until a strictly later report.' },
        channel: { type: 'string', enum: ['agent.activity', 'agent.plan', 'agent.result', 'agent.rationale'], description: 'Optional. Defaults to agent.activity for progress and agent.result for a terminal outcome. A newer progress message naturally covers older plans/results.' },
        title: { type: 'string', description: 'Optional tiny heading (at most 120 chars). Usually omit it: the short body already carries the message.' },
        text: { type: 'string', description: 'Short public-facing present-tense status in the user’s language. Useful change or next action only; no hidden reasoning, raw tool output, credentials or private data.' },
        kind: { type: 'string', enum: ['event', 'state', 'message'], default: 'event', description: 'Explicit progress and terminal reports default to durable rolling event messages with no short TTL, so the newest two form a history-preserving queue. Do not override to state unless you explicitly want overwrite semantics.' },
        priority: { type: 'string', enum: ['low', 'normal', 'high', 'critical'], default: 'normal' },
      },
      required: ['text'],
    },
    output: {
      schema: { type: 'object', properties: { ok: { type: 'boolean' }, seq: { type: 'integer' }, service: { type: 'string' }, error: { type: 'string' } }, additionalProperties: true },
      render: (args, value) => [{ type: 'text', text: JSON.stringify(value) }],
    },
    async execute(args, exec) {
      args = args && typeof args === 'object' ? args : {};
      // Identity comes exclusively from the live exec.agent. Model parameters
      // (including any agent_id/agent_name/parent_agent_id keys) are never read
      // as identity: subagents publish on their own bound channel and can never
      // spoof or overwrite another Agent's identity.
      // The watchdog merges this fresh observation with the sticky identity
      // already bound for this Agent (known parent / real display name).
      const identity = watchdog.identityFor(exec && exec.agent);
      const identityFields = identityPayload(identity);
      const identified = Boolean(identityFields.agent_id);
      const turnToken = watchdog.captureTurn(exec && exec.agent);
      const allowed = new Set(['agent.activity', 'agent.plan', 'agent.result', 'agent.rationale']);
      const status = args.status || (args.channel === 'agent.result' ? 'completed' : 'in_progress');
      if (!['in_progress', 'blocked', 'partial', 'completed'].includes(status)) return { ok: false, error: 'invalid status' };
      const terminal = status === 'completed' || status === 'partial' || status === 'blocked';
      let channel = args.channel || (terminal ? 'agent.result' : 'agent.activity');
      if (!allowed.has(channel)) return { ok: false, error: 'channel must be one of ' + [...allowed].join(', ') };
      if (status === 'completed') channel = 'agent.result';
      const raw = String(args.text || '').trim();
      if (!raw || raw.length > 1200) return { ok: false, error: 'text must be 1..1200 characters of public-facing status' };
      const condensed = compactSummary(cleanPublicText(raw), status === 'completed' ? SUMMARY_LIMIT - 4 : SUMMARY_LIMIT);
      if (!condensed.text) return { ok: false, error: 'text needs a public-facing summary' };
      let text = condensed.text;
      if (status === 'completed' && !/^(【已完成】|已完成[:：])/.test(text)) text = '已完成：' + text;
      if (text.length > 1200) return { ok: false, error: 'summary is too long after compaction' };
      // Explicit reports—including terminal outcomes—are durable rolling
      // events, not overwrite-in-place states. Only the runtime watchdog's
      // generic liveness/report-absence fallbacks remain short-lived states.
      const kind = String(args.kind || 'event');
      if (!['state', 'event', 'message'].includes(kind)) return { ok: false, error: 'invalid kind' };
      const slot = channel === 'agent.activity' ? 'main' : channel.replace(/^agent\./, '');
      const data = { adapter: 'dsh-agent-panel-bundle', session_public_tag: config.tag || 'dsh', status,
        state: status === 'completed' ? 'completed' : status, origin: 'explicit_report' };
      const event = {
        protocol: 'agent_panel.v1', source: 'dsh.agent', channel, kind, slot,
        title: normalizedTitle(args.title), text, data, visibility: 'public', priority: args.priority || 'normal',
        // Explicit reports are part of the rolling two-slot feed; they retire
        // by being pushed out by newer content, not by a short wall-clock TTL.
        // Automatic runtime fallback states still carry their own short TTL.
        ttl_ms: null,
        ...identityFields,
      };
      try {
        let body;
        try {
          // Explicit reports use the same per-Agent FIFO as automatic pulses
          // and unreported fallbacks. The watchdog validates the full echoed
          // identity, updates turn state, and resolves with this call's own
          // result only after its queued HTTP request completes.
          body = await watchdog.publishExplicit(exec && exec.agent, event, { turnToken, status, channel, slot, kind });
        } catch (error) {
          if (identified && /identity|agent_id|agent_name|parent_agent_id/.test(String(error && error.message || error))) {
            logWatchdog(`[watchdog] publish_identity_unsupported ${String(identityFields.agent_id).slice(-8)}`);
          }
          throw error;
        }
        const result = {
          ok: true, seq: body.event.seq, service: endpoint().url, channel, status, kind,
          explicitly_completed: status === 'completed', chars: Array.from(text).length,
          condensed: condensed.truncated, original_chars: condensed.originalChars,
          deduplicated: Boolean(body.deduplicated),
        };
        if (identified) { result.agent_id = identityFields.agent_id; result.agent_name = identityFields.agent_name; }
        if (identityFields.parent_agent_id) result.parent_agent_id = identityFields.parent_agent_id;
        if (body.deduplicated) result.matched_seq = body.event.seq;
        return result;
      } catch (error) {
        return { ok: false, error: 'independent panel service unavailable: ' + String(error && error.message || error) };
      }
    },
    isConcurrencySafe: () => true,
  });

  // Mode request/release is a separate explicit public control capability.
  registerTool({
    name: 'agent_panel_mode',
    description: selectableModes.includes('game')
      ? 'Request, release, or inspect live viewing modes of the independent Agent Live Panel. Requests are leases: latest live request wins, release falls back to earlier still-live requests or default agent. Use game mode while game control is active; reasoning shows public strategy/tactical intent and fresh voice (not private thoughts); concise is for brief updates; debug is for diagnostics only.'
      : 'Request, release, or inspect live viewing modes of the independent Agent Live Panel. Requests are leases: latest live request wins, release falls back to earlier still-live requests or default agent. Available modes are agent, concise, and debug: use agent for normal work, concise for brief updates, and debug only for diagnostics.',
    parameters: {
      type: 'object', additionalProperties: false,
      properties: {
        action: { type: 'string', enum: ['request', 'release', 'status'] },
        mode: { type: 'string', enum: selectableModes },
        requester: { type: 'string', description: 'Lease owner identifier; the DSH plugin defaults to dsh.agent.' },
        ttl_ms: { type: 'integer', description: 'Lease lifetime safety bound 1000..86400000 ms, default 120000.' },
      },
      required: ['action'],
    },
    output: {
      schema: { type: 'object', properties: { ok: { type: 'boolean' }, active_mode: { type: 'string' }, error: { type: 'string' } }, additionalProperties: true },
      render: (args, value) => [{ type: 'text', text: JSON.stringify(value) }],
    },
    async execute(args) {
      args = args && typeof args === 'object' ? args : {};
      try {
        let pathname = '/api/v1/mode', payload;
        if (args.action === 'request') {
          if (!selectableModes.includes(args.mode)) return { ok: false, error: 'request needs a valid mode' };
          pathname = '/api/v1/mode/request';
          payload = { mode: args.mode, requester: args.requester || 'dsh.agent', ttl_ms: args.ttl_ms || 120000 };
        } else if (args.action === 'release') {
          pathname = '/api/v1/mode/release'; payload = { requester: args.requester || 'dsh.agent' };
        } else if (args.action !== 'status') return { ok: false, error: 'action must be request, release or status' };
        if (payload) {
          const body = await postJson(pathname, payload);
          return { ...body, ok: body.ok !== false, service: endpoint().url };
        }
        const { url, home } = endpoint();
        const response = await fetch(url + pathname, { headers: { authorization: 'Bearer ' + token(home) }, signal: AbortSignal.timeout(2500) });
        const body = await response.json();
        return { ...body, ok: response.ok && body.ok !== false, service: url };
      } catch (error) {
        return { ok: false, error: 'independent panel service unavailable: ' + String(error && error.message || error) };
      }
    },
    isConcurrencySafe: () => true,
  });
}
