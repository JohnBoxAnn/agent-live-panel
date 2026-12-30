// Pure runtime-progress watchdog + explicit publish identity tests.
// Run with the DSH Electron runtime in Node mode; no live panel service is used.
import assert from 'node:assert/strict';
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import {
  AgentProgressWatchdog, AGENT_ID_RE, AGENT_NAME_LIMIT, DEFAULTS, LEGACY_AGENT_ID, SUMMARY_LIMIT,
  compactSummary, describeAgent, fallbackAgentName, identify, identityPayload, isPrimaryAgent,
  identityEchoError, isValidAgentId, normalizeAgentName, pulseText,
} from '../plugins/dsh-agent-panel-bundle/watchdog.js';
import { apply, availableModes, inject as pluginInject } from '../plugins/dsh-agent-panel-bundle/index.js';

const settle = async () => { await Promise.resolve(); await new Promise((r) => setTimeout(r, 0)); };
const flush = async () => { for (let i = 0; i < 5; i++) await new Promise((r) => setTimeout(r, 0)); };
let passed = 0;
async function test(name, fn) { await fn(); passed += 1; console.log('ok', name); }

function harness(options = {}) {
  const { subagents, heartbeatHandler, publishHandler, dropIdentity = false, ...wdOptions } = options;
  let clock = 1000;
  const events = [];
  const attempts = [];
  const heartbeats = [];
  const logs = [];
  let seq = 40;
  const watchdog = new AgentProgressWatchdog({
    publishEvent: async (event) => {
      attempts.push({ ...event });
      if (publishHandler) {
        const override = await publishHandler(event);
        if (override !== undefined) return override;
      }
      const key = JSON.stringify([event.agent_id || '@legacy', event.source, event.channel, event.kind,
        event.slot, event.title, event.text, event.data]);
      const existing = events.find((e) => e.contentKey === key);
      if (existing) {
        existing.last_seen_wall_ms = clock;
        existing.duplicate_count += 1;
        return { event: { ...existing }, deduplicated: true };
      }
      const saved = { ...event, seq: ++seq, received_wall_ms: clock, last_seen_wall_ms: clock, duplicate_count: 0, contentKey: key };
      if (dropIdentity) delete saved.agent_id;
      events.push(saved);
      return { event: { ...saved }, deduplicated: false };
    },
    postHeartbeat: async (state, identity) => {
      const payload = { state, ...(identity || {}) };
      heartbeats.push(payload);
      if (heartbeatHandler) return await heartbeatHandler(payload);
      return { ok: true, source: 'dsh.agent', state, ...(identity || {}) };
    },
  }, { now: () => clock, logger: (line) => logs.push(line), subagents, ...wdOptions });
  return { watchdog, events, attempts, heartbeats, logs, get now() { return clock; }, set now(v) { clock = v; } };
}

const primary = { id: 'main-session-123', session: { header: { id: 'main-session-123' } } };
const rootAgent = { id: 'session-root', status: 'running', session: { header: { id: 'session-root' } } };
const childAgent = {
  id: 'session-child', status: 'running',
  session: { header: { id: 'session-child', origin: 'subagent', parentSession: 'session-root', delegationDepth: 1 } },
};
const grandchildAgent = {
  id: 'session-grand', status: 'running',
  session: { header: { id: 'session-grand', origin: 'subagent', parentSession: 'session-child', delegationDepth: 2 } },
};
const familyNames = {
  namesOf(agent) {
    return { self: ({ 'session-root': 'lead', 'session-child': 'lead/researcher', 'session-grand': 'lead/researcher/worker' })[agent.id] || 'unknown' };
  },
};

await test('summary condenses at natural boundary and stays under hard limit', () => {
  const clean = compactSummary('已完成：\n  第一句总结。   第二句补充。');
  assert.equal(clean.text, '第一句总结。 第二句补充。');
  assert.equal(clean.truncated, false);
  const input = '第一段先说明发现和进展，再补充关键细节并保持语义完整。'.repeat(8);
  const cut = compactSummary(input);
  assert.ok(Array.from(cut.text).length <= SUMMARY_LIMIT);
  assert.ok(cut.text.endsWith('。') || cut.text.endsWith('…'));
  assert.equal(cut.truncated, true);
  assert.ok(cut.originalChars > SUMMARY_LIMIT);
  assert.equal(pulseText(900, 0), '正在处理当前任务。');
  assert.equal(pulseText(11000, 2), '正在处理当前任务。');
  assert.equal(pulseText(3600000, 99), '正在处理当前任务。');
  assert.ok(!/已持续|秒|分钟|00:/.test(pulseText(11000, 2)));
  assert.equal(DEFAULTS.heartbeatIntervalMs, 1500);
  assert.equal(DEFAULTS.autoIntervalMs, 8000);
  assert.equal(DEFAULTS.startGraceMs, 900);
});

await test('identity derives from Agent.id, namesOf(self), and real subagent header only', () => {
  assert.equal(LEGACY_AGENT_ID, '@legacy');
  assert.ok(AGENT_ID_RE instanceof RegExp);
  for (const bad of ['', '   ', '@legacy', 'bad id', '-leading', 'a'.repeat(129), null, undefined, 42, 'bad#id']) {
    assert.equal(isValidAgentId(bad), false, `invalid id ${String(bad)}`);
    assert.equal(identify(bad && typeof bad === 'object' ? bad : { id: bad }).legacy, true);
  }
  for (const good of ['a', 'agent-A', 'lead:1/2+3=4@x.y_z', 'a'.repeat(128)]) {
    assert.equal(isValidAgentId(good), true, `valid id ${good.slice(0, 20)}`);
  }
  assert.equal(isValidAgentId('@legacyx'), false);
  const lead = identify({ id: 'agent-A', session: { header: {} } }, { namesOf: () => ({ self: '  lead   Alpha  ' }) });
  assert.deepEqual(lead, { legacy: false, agent_id: 'agent-A', agent_name: 'lead Alpha' });

  const throwing = { namesOf() { throw new Error('subagents unavailable'); } };
  assert.equal(identify({ id: 'agent-A', session: { header: {} } }, throwing).agent_name, 'Agent agent-A');
  assert.equal(identify({ id: 'agent-A' }, { namesOf: () => ({ self: '   ' }) }).agent_name, 'Agent agent-A');
  assert.equal(identify({ id: 'agent-A' }, { namesOf: () => ({ self: 'x'.repeat(300) }) }).agent_name.length, AGENT_NAME_LIMIT);
  assert.equal(fallbackAgentName('main-session-123'), 'Agent sion-123');
  assert.equal(normalizeAgentName(' a\n\t b  '), 'a b');

  // Only origin==='subagent' establishes parentage.
  const sub = identify({ id: 'child', session: { header: { origin: 'subagent', parentSession: 'parent' } } });
  assert.equal(sub.parent_agent_id, 'parent');
  const bareParent = identify({ id: 'fork', session: { header: { parentSession: 'parent' } } });
  assert.equal(bareParent.parent_agent_id, undefined);
  assert.ok(!('parent_agent_id' in bareParent));
  for (const origin of ['side', 'rewind', 'other']) {
    assert.ok(!('parent_agent_id' in identify({ id: 'x', session: { header: { origin, parentSession: 'parent' } } })));
  }
  assert.ok(!('parent_agent_id' in identify({ id: 'self', session: { header: { origin: 'subagent', parentSession: 'self' } } })));
  assert.ok(!('parent_agent_id' in identify({ id: 'child', session: { header: { origin: 'subagent', parentSession: 'bad parent' } } })));
  assert.ok(!('parent_agent_id' in identify({ id: 'child', session: { header: { origin: 'subagent', parentSession: '@legacy' } } })));
  assert.equal(identify({ id: 'child', session: { header: { origin: 'subagent', parentSession: 'parent' } } }).parent_agent_id, 'parent');
  assert.equal(identify({ id: 'legacyish' }).legacy, false);

  // Only namesOf(agent).self is read; titles and user text are never touched.
  const guarded = {
    id: 'guarded',
    get title() { throw new Error('title must not be read'); },
    get text() { throw new Error('text must not be read'); },
    session: { get header() { return { origin: 'subagent', parentSession: 'guarded-parent' }; } },
  };
  const guardedIdentity = identify(guarded, { namesOf: (a) => { assert.equal(a, guarded); return { self: 'lead/guarded', parent: 'not-used' }; } });
  assert.deepEqual(guardedIdentity, { legacy: false, agent_id: 'guarded', agent_name: 'lead/guarded', parent_agent_id: 'guarded-parent' });
  assert.deepEqual(identityPayload({ legacy: true }), {});
  assert.deepEqual(identityPayload(guardedIdentity), { agent_id: 'guarded', agent_name: 'lead/guarded', parent_agent_id: 'guarded-parent' });

  assert.equal(isPrimaryAgent(childAgent), false);
  assert.equal(isPrimaryAgent({ id: 'fork', session: { header: { parentSession: 'root' } } }), true);
  assert.equal(isPrimaryAgent(primary), true);
  assert.ok(!describeAgent(primary).includes('prompt'));
});

await test('running Agent emits identified heartbeat and generic progress on cadence', async () => {
  const h = harness();
  h.watchdog.onStatus({ agent: primary, status: 'running' });
  await settle();
  assert.deepEqual(h.heartbeats.map((x) => x.state), ['running']);
  assert.equal(h.heartbeats[0].agent_id, primary.id);
  assert.equal(h.heartbeats[0].agent_name, 'Agent sion-123');
  assert.ok(!('parent_agent_id' in h.heartbeats[0]));
  assert.equal(h.events.length, 0);
  h.now = 1900;
  await h.watchdog._tick();
  assert.equal(h.events.length, 1);
  const e = h.events[0];
  assert.equal(e.source, 'dsh.agent'); assert.equal(e.channel, 'agent.activity'); assert.equal(e.kind, 'state');
  assert.equal(e.slot, 'runtime'); assert.equal(e.ttl_ms, DEFAULTS.autoStateTtlMs); assert.equal(e.text, '正在处理当前任务。');
  assert.equal(e.data.status, 'in_progress'); assert.equal(e.data.origin, 'runtime_watchdog');
  assert.equal(e.agent_id, primary.id); assert.equal(e.agent_name, 'Agent sion-123');
  assert.ok(!('parent_agent_id' in e));
  assert.equal(e.received_wall_ms, 1900);
  h.now = 3400;
  await h.watchdog._tick();
  assert.equal(h.events.length, 1, 'must not flood faster than cadence');
  assert.deepEqual(h.heartbeats.map((x) => x.state), ['running', 'running']);
  assert.ok(h.heartbeats.every((x) => x.agent_id === primary.id));
  h.now = 10001;
  await h.watchdog._tick();
  assert.equal(h.attempts.length, 2, 'watchdog keeps refreshing liveness');
  assert.equal(h.events.length, 1, 'identical fallback content must not create or re-animate a new event');
  assert.equal(h.events[0].seq, e.seq);
  assert.equal(h.events[0].received_wall_ms, 1900, 'original arrival time is never rewritten');
  assert.equal(h.events[0].last_seen_wall_ms, 10001);
  assert.equal(h.events[0].duplicate_count, 1);
  assert.match(h.logs.join('\n'), /auto_progress_duplicate/);
  h.now = 18002; await h.watchdog._tick();
  assert.equal(h.events.length, 1);
  assert.equal(h.events[0].seq, e.seq);
  assert.equal(h.events[0].duplicate_count, 2);
  h.watchdog.dispose();
});

await test('explicit progress defers automatic pulses and final result suppresses fallback', async () => {
  const h = harness();
  h.watchdog.onStatus({ agent: primary, status: 'running' });
  await settle();
  h.now = 1900; await h.watchdog._tick();
  assert.equal(h.events.length, 1);
  h.now = 4000;
  h.watchdog.onToolResult({ name: 'pwsh', agent: primary }, { isError: false });
  h.watchdog.observedExplicit({ agent: primary, status: 'in_progress', seq: 55 });
  h.now = 10001; await h.watchdog._tick();
  assert.equal(h.events.length, 1, 'recent explicit update keeps the stronger manual message visible');
  h.now = 12001; await h.watchdog._tick();
  assert.equal(h.events.length, 1, 'the fallback repeats the same active content and is deduplicated');
  assert.equal(h.events[0].text, '正在处理当前任务。');
  assert.match(h.logs.join('\n'), /auto_progress_duplicate/);
  h.now = 12500;
  h.watchdog.observedExplicit({ agent: primary, status: 'completed', seq: 56 });
  await h.watchdog.onStatus({ agent: primary, status: 'idle' });
  assert.equal(h.events.length, 1, 'completed turn must not emit unreported fallback');
  assert.equal(h.heartbeats.at(-1).state, 'idle');
  assert.equal(h.heartbeats.at(-1).agent_id, primary.id);
  assert.equal(h.watchdog._running.size, 0);
});

await test('substantive turn ending silently produces honest unreported outcome with identity', async () => {
  const h = harness();
  h.watchdog.onStatus({ agent: primary, status: 'running' });
  await settle();
  h.now = 2000;
  h.watchdog.onToolResult({ name: 'read', agent: primary }, { isError: false });
  await h.watchdog.onStatus({ agent: primary, status: 'idle' });
  const last = h.events.at(-1);
  assert.equal(last.channel, 'agent.result'); assert.equal(last.kind, 'state'); assert.equal(last.ttl_ms, null);
  assert.equal(last.data.status, 'unreported'); assert.equal(last.data.origin, 'runtime_watchdog');
  assert.match(last.text, /没有提交公开结果/);
  assert.equal(last.agent_id, primary.id);
  assert.ok(!h.events.some((e) => e.data.status === 'completed'));
  assert.equal(h.heartbeats.at(-1).state, 'idle');
});

await test('quick tool-free answer gets no false unreported verdict', async () => {
  const h = harness();
  h.watchdog.onStatus({ agent: primary, status: 'running' });
  await settle();
  h.now = 1900; await h.watchdog._tick();
  h.now = 2500;
  await h.watchdog.onStatus({ agent: primary, status: 'idle' });
  assert.ok(!h.events.some((e) => e.channel === 'agent.result'));
  assert.equal(h.heartbeats.at(-1).state, 'idle');
});

await test('explicit start without final still surfaces missing terminal report', async () => {
  const h = harness();
  h.watchdog.onStatus({ agent: primary, status: 'running' }); await settle();
  h.watchdog.observedExplicit({ agent: primary, status: 'in_progress', seq: 1 });
  await h.watchdog.onStatus({ agent: primary, status: 'idle' });
  assert.equal(h.events.at(-1).data.status, 'unreported');
});

await test('deduplicated explicit report membership uses accepted seqs, never wall clock', async () => {
  const h = harness();
  h.watchdog.onStatus({ agent: primary, status: 'running' }); await settle();
  const tracker = h.watchdog._running.get(primary.id);
  const oldProgress = { agent: primary, status: 'in_progress', seq: 12, deduplicated: true, eventWallMs: 900 };
  h.watchdog.observedExplicit(oldProgress);
  assert.equal(tracker.explicitStarted, false);
  assert.equal(tracker.lastExplicitAt, 0);
  assert.match(h.logs.join('\n'), /explicit_duplicate_ignored/);
  const oldFinal = { agent: primary, status: 'completed', seq: 13, deduplicated: true, eventWallMs: 950 };
  h.watchdog.observedExplicit(oldFinal);
  assert.equal(tracker.explicitFinal, false, 'old completed content is not proof this turn completed');
  // Even a timestamp in this turn (including the exact same millisecond) is
  // not membership evidence: only a seq accepted for this turn can match.
  h.watchdog.observedExplicit({ agent: primary, status: 'completed', seq: 14, deduplicated: true, eventWallMs: 1000 });
  assert.equal(tracker.explicitFinal, false);
  h.now = 1500;
  h.watchdog.observedExplicit({ agent: primary, status: 'completed', seq: 15 });
  assert.equal(tracker.explicitFinal, true);
  assert.equal(tracker.acceptedSeqs.has(15), true);
  assert.equal(tracker.lastExplicitAt, 1500);
  // A same-turn duplicate is recognized by seq membership alone (no
  // eventWallMs is required) and does not move the cadence timestamp.
  h.now = 3000;
  h.watchdog.observedExplicit({ agent: primary, status: 'completed', seq: 15, deduplicated: true });
  assert.equal(tracker.explicitFinal, true);
  assert.equal(tracker.lastExplicitAt, 1500, 'duplicate did not reset meaningful-report cadence timestamp');
  await h.watchdog.onStatus({ agent: primary, status: 'idle' });
  assert.equal(h.events.length, 0);
});

await test('tool observations ignore panel tools, count errors, and never inspect payloads', async () => {
  const h = harness();
  h.watchdog.onStatus({ agent: primary, status: 'running' }); await settle();
  await h.watchdog._tick().catch(() => {});
  h.watchdog.onToolResult({ name: 'agent_panel_publish', agent: primary, arguments: { secret: 'not logged' } }, { isError: true });
  assert.equal(h.watchdog._running.get(primary.id).toolCalls, 0);
  h.watchdog.onToolResult({ name: 'pwsh', agent: primary, arguments: { command: 'private command' } }, { isError: true, value: 'private output' });
  const t = h.watchdog._running.get(primary.id);
  assert.equal(t.toolCalls, 1); assert.equal(t.toolErrors, 1);
  assert.ok(!h.logs.join('\n').includes('private command'));
  assert.ok(!h.logs.join('\n').includes('private output'));
  assert.ok(!h.logs.join('\n').includes('not logged'));
  h.watchdog.dispose();
});

await test('subagents are first-class actors: real parent-child, three-level paths, independent counts and outcomes', async () => {
  const h = harness({ subagents: familyNames });
  for (const agent of [grandchildAgent, childAgent, rootAgent]) h.watchdog.onStatus({ agent, status: 'running' });
  await settle();
  assert.equal(h.watchdog._running.size, 3);
  const byAgent = new Map(h.heartbeats.map((x) => [x.agent_id, x]));
  assert.equal(byAgent.get('session-root').agent_name, 'lead');
  assert.ok(!('parent_agent_id' in byAgent.get('session-root')));
  assert.equal(byAgent.get('session-child').agent_name, 'lead/researcher');
  assert.equal(byAgent.get('session-child').parent_agent_id, 'session-root');
  assert.equal(byAgent.get('session-grand').agent_name, 'lead/researcher/worker');
  assert.equal(byAgent.get('session-grand').parent_agent_id, 'session-child');

  h.now = 1900; await h.watchdog._tick();
  const activity = h.events.filter((e) => e.channel === 'agent.activity');
  assert.equal(activity.length, 3, 'same fixed text for three Agents produces three distinct events');
  assert.equal(new Set(activity.map((e) => e.seq)).size, 3);
  assert.deepEqual(new Set(activity.map((e) => e.agent_id)), new Set(['session-root', 'session-child', 'session-grand']));
  assert.ok(activity.every((e) => e.text === '正在处理当前任务。'));
  const grandActivity = activity.find((e) => e.agent_id === 'session-grand');
  assert.equal(grandActivity.agent_name, 'lead/researcher/worker');
  assert.equal(grandActivity.parent_agent_id, 'session-child');

  h.watchdog.onToolResult({ name: 'read', agent: childAgent }, { isError: false });
  assert.equal(h.watchdog._running.get('session-child').toolCalls, 1);
  assert.equal(h.watchdog._running.get('session-root').toolCalls, 0);
  assert.equal(h.watchdog._running.get('session-grand').toolCalls, 0);

  h.now = 2000;
  h.watchdog.observedExplicit({ agent: childAgent, turnToken: h.watchdog.captureTurn(childAgent), status: 'completed', seq: 88 });
  await h.watchdog.onStatus({ agent: childAgent, status: 'idle' });
  assert.equal(h.watchdog._running.has('session-child'), false);
  assert.equal(h.watchdog._running.has('session-root'), true);
  assert.equal(h.watchdog._running.has('session-grand'), true);
  assert.ok(!h.events.some((e) => e.channel === 'agent.result' && e.agent_id === 'session-child'));
  const idleHb = h.heartbeats.filter((x) => x.state === 'idle');
  assert.equal(idleHb.length, 1);
  assert.equal(idleHb[0].agent_id, 'session-child');
  assert.equal(idleHb[0].parent_agent_id, 'session-root');

  h.now = 20000;
  await h.watchdog.onStatus({ agent: grandchildAgent, status: 'idle' });
  const unreported = h.events.filter((e) => e.channel === 'agent.result');
  assert.equal(unreported.length, 1);
  assert.equal(unreported[0].agent_id, 'session-grand');
  assert.equal(unreported[0].agent_name, 'lead/researcher/worker');
  assert.equal(unreported[0].parent_agent_id, 'session-child');
  assert.equal(h.watchdog._running.has('session-root'), true);
  assert.ok(!h.heartbeats.some((x) => x.state === 'idle' && x.agent_id === 'session-root'));
  h.watchdog.dispose();
});

await test('ordinary fork/side lineage is a root, not a child, in watchdog payloads', async () => {
  const fork = { id: 'session-fork', session: { header: { origin: 'side', parentSession: 'session-root' } } };
  const h = harness({ subagents: familyNames });
  h.watchdog.onStatus({ agent: fork, status: 'running' });
  await settle();
  assert.equal(h.heartbeats[0].agent_id, 'session-fork');
  assert.ok(!('parent_agent_id' in h.heartbeats[0]));
  h.now = 1900; await h.watchdog._tick();
  assert.equal(h.events.length, 1);
  assert.ok(!('parent_agent_id' in h.events[0]));
  h.watchdog.dispose();
});

await test('A/B heartbeat is single-flight per Agent, parallel across Agents and idle isolated', async () => {
  const pending = [];
  let active = 0, maxActive = 0;
  const h = harness({
    heartbeatHandler: (payload) => {
      active += 1; maxActive = Math.max(maxActive, active);
      return new Promise((resolve) => {
        pending.push({ payload, resolve: () => { active -= 1; resolve({ ok: true, source: 'dsh.agent', ...payload }); } });
      });
    },
  });
  const A = { id: 'agent-A' };
  const B = { id: 'agent-B' };
  h.watchdog.onStatus({ agent: A, status: 'running' });
  h.watchdog.onStatus({ agent: B, status: 'running' });
  await flush();
  assert.equal(h.heartbeats.length, 2);
  assert.deepEqual(h.heartbeats.map((x) => x.agent_id), ['agent-A', 'agent-B']);
  assert.equal(maxActive, 2, 'different Agents heartbeat independently');
  assert.equal(h.watchdog._running.get('agent-A').startedAt, 1000);

  // Ticks while both heartbeats are in flight must not start parallel requests.
  h.now = 5000; await h.watchdog._tick();
  h.now = 9000; await h.watchdog._tick();
  assert.equal(h.heartbeats.length, 2);

  // Duplicate running for the same live Agent is idempotent.
  h.watchdog.onStatus({ agent: A, status: 'running' });
  assert.equal(h.watchdog._running.get('agent-A').startedAt, 1000);
  assert.equal(h.watchdog._running.size, 2);

  pending[0].resolve(); await flush();          // A's first resolves -> one coalesced A follow-up
  assert.equal(h.heartbeats.length, 3);
  assert.equal(h.heartbeats[2].agent_id, 'agent-A');
  assert.equal(h.heartbeats[2].state, 'running');
  pending[1].resolve(); await flush();          // B's first resolves -> one coalesced B follow-up
  assert.equal(h.heartbeats.length, 4);
  assert.equal(h.heartbeats[3].agent_id, 'agent-B');
  assert.equal(h.heartbeats[3].state, 'running');
  pending[2].resolve(); await flush();          // A follow-up finishes
  pending[3].resolve(); await flush();          // B follow-up finishes

  h.now = 10000;
  const idleA = h.watchdog.onStatus({ agent: A, status: 'idle' });
  await flush();
  assert.equal(h.heartbeats.at(-1).state, 'idle');
  assert.equal(h.heartbeats.at(-1).agent_id, 'agent-A');
  assert.equal(h.watchdog._running.has('agent-A'), false);
  assert.equal(h.watchdog._running.has('agent-B'), true);
  assert.ok(!h.heartbeats.some((x) => x.state === 'idle' && x.agent_id === 'agent-B'));
  await idleA;
  assert.equal(pending.length, 5);              // pending[4] is A's idle heartbeat
  pending[4].resolve(); await flush();

  h.now = 12000; await h.watchdog._tick();     // B keeps its independent running heartbeat
  assert.equal(h.heartbeats.length, 6);
  assert.equal(h.heartbeats[5].state, 'running');
  assert.equal(h.heartbeats[5].agent_id, 'agent-B');
  pending[5].resolve(); await flush();

  const idleB = h.watchdog.onStatus({ agent: B, status: 'idle' });
  await flush();
  assert.equal(h.heartbeats.length, 7);
  assert.equal(h.heartbeats[6].state, 'idle');
  assert.equal(h.heartbeats[6].agent_id, 'agent-B');
  await idleB;
  pending[6].resolve(); await flush();
  assert.equal(h.watchdog._running.size, 0);
  h.watchdog.dispose();
});

await test('A/B automatic pulses and terminal outcomes never cross Agent boundaries', async () => {
  const A = { id: 'agent-A' };
  const B = { id: 'agent-B' };
  const names = { namesOf: (a) => ({ self: a.id === 'agent-A' ? 'lead-A' : 'worker-B' }) };
  const h = harness({ subagents: names });
  h.watchdog.onStatus({ agent: A, status: 'running' });
  h.watchdog.onStatus({ agent: B, status: 'running' });
  await settle();
  h.now = 1900; await h.watchdog._tick();
  const activity = h.events.filter((e) => e.channel === 'agent.activity');
  assert.equal(activity.length, 2);
  assert.deepEqual(new Set(activity.map((e) => e.agent_id)), new Set(['agent-A', 'agent-B']));
  assert.equal(new Set(activity.map((e) => e.seq)).size, 2);
  assert.deepEqual(new Set(activity.map((e) => e.agent_name)), new Set(['lead-A', 'worker-B']));
  assert.ok(activity.every((e) => e.text === pulseText()));

  h.now = 2000;
  h.watchdog.observedExplicit({ agent: A, turnToken: h.watchdog.captureTurn(A), status: 'completed', seq: 77 });
  assert.equal(h.watchdog._running.get('agent-A').explicitFinal, true);
  assert.equal(h.watchdog._running.get('agent-B').explicitFinal, false);
  h.watchdog.onToolResult({ name: 'read', agent: B }, { isError: false });
  await h.watchdog.onStatus({ agent: A, status: 'idle' });
  assert.ok(!h.events.some((e) => e.channel === 'agent.result' && e.agent_id === 'agent-A'));
  assert.equal(h.watchdog._running.has('agent-B'), true);
  assert.equal(h.watchdog._running.get('agent-B').toolCalls, 1);

  h.now = 2200;
  await h.watchdog.onStatus({ agent: B, status: 'idle' });
  const results = h.events.filter((e) => e.channel === 'agent.result');
  assert.equal(results.length, 1);
  assert.equal(results[0].agent_id, 'agent-B');
  assert.equal(results[0].agent_name, 'worker-B');
  assert.equal(results[0].data.status, 'unreported');
  assert.ok(h.heartbeats.some((x) => x.state === 'idle' && x.agent_id === 'agent-A'));
  assert.ok(h.heartbeats.some((x) => x.state === 'idle' && x.agent_id === 'agent-B'));
  assert.equal(h.watchdog._running.size, 0);
  h.watchdog.dispose();
});

await test('duplicate running/idle are idempotent and do not reset or double-publish a turn', async () => {
  const h = harness();
  const A = primary;
  h.watchdog.onStatus({ agent: A, status: 'running' });
  await settle();
  const turn = h.watchdog._running.get(A.id);
  h.now = 1500;
  h.watchdog.onStatus({ agent: A, status: 'running' });
  h.watchdog.onStatus({ agent: A, status: 'running' });
  assert.equal(h.watchdog._running.get(A.id), turn);
  assert.equal(turn.startedAt, 1000);
  assert.equal(h.watchdog._running.size, 1);
  h.watchdog.onToolResult({ name: 'read', agent: A }, { isError: false });
  assert.equal(turn.toolCalls, 1);
  h.now = 1600;
  h.watchdog.onStatus({ agent: A, status: 'running' });
  assert.equal(turn.toolCalls, 1);
  assert.equal(turn.startedAt, 1000);
  h.now = 1900; await h.watchdog._tick();
  assert.equal(h.events.filter((e) => e.channel === 'agent.activity').length, 1);
  assert.equal(h.heartbeats.filter((x) => x.state === 'running').length, 1, 'duplicate running must not trigger extra heartbeats');
  h.now = 2500; await h.watchdog._tick();
  assert.equal(h.heartbeats.filter((x) => x.state === 'running').length, 2, 'initial + tick cadence only');

  await h.watchdog.onStatus({ agent: A, status: 'idle' });
  const countAfterIdle = h.events.length;
  const heartbeatCount = h.heartbeats.length;
  await h.watchdog.onStatus({ agent: A, status: 'idle' });
  assert.equal(h.events.length, countAfterIdle);
  assert.equal(h.heartbeats.length, heartbeatCount);
  assert.equal(h.events.filter((e) => e.data.status === 'unreported').length, 1);

  const h2 = harness();
  await h2.watchdog.onStatus({ agent: A, status: 'idle' });
  assert.equal(h2.events.length, 0);
  assert.equal(h2.heartbeats.length, 0);
  assert.equal(h2.watchdog._running.size, 0);
  h.watchdog.dispose(); h2.watchdog.dispose();
});

await test('same-id object shapes stay bound to the live turn, while refs superseded by a new turn become stale', async () => {
  const h = harness();
  const ref1 = { id: 'agent-clone' };
  const ref2 = { id: 'agent-clone' };
  const ref3 = { id: 'agent-clone' };
  h.watchdog.onStatus({ agent: ref1, status: 'running' });
  await settle();
  const turn = h.watchdog._running.get('agent-clone');
  h.now = 1200;
  h.watchdog.onStatus({ agent: ref2, status: 'running' });
  assert.equal(h.watchdog._running.get('agent-clone'), turn);
  assert.equal(turn.startedAt, 1000, 'duplicate running with another object for the same id stays idempotent');
  h.watchdog.onToolResult({ name: 'read', agent: ref3 }, { isError: false });
  assert.equal(turn.toolCalls, 1);
  h.watchdog.observedExplicit({ agent: ref3, turnToken: h.watchdog.captureTurn(ref3), status: 'in_progress', seq: 1 });
  assert.equal(turn.explicitStarted, true);
  h.now = 1300;
  await h.watchdog.onStatus({ agent: ref3, status: 'idle' });
  assert.equal(h.watchdog._running.has('agent-clone'), false);

  h.now = 2000;
  h.watchdog.onStatus({ agent: ref1, status: 'running' });
  const turn2 = h.watchdog._running.get('agent-clone');
  assert.ok(turn2);
  assert.notEqual(turn2, turn);
  h.watchdog.onDisposed({ agent: ref2 });
  assert.equal(h.watchdog._running.get('agent-clone'), turn2, 'late disposed from a superseded ref is ignored');
  h.watchdog.onToolResult({ name: 'read', agent: ref2 }, { isError: false });
  assert.equal(turn2.toolCalls, 0);
  h.watchdog.observedExplicit({ agent: ref2, status: 'completed', seq: 2 });
  assert.equal(turn2.explicitFinal, false);
  assert.match(h.logs.join('\n'), /stale_disposed/);
  h.now = 2100;
  await h.watchdog.onStatus({ agent: ref1, status: 'idle' });
  assert.equal(h.watchdog._running.has('agent-clone'), false);
  h.watchdog.dispose();
});

await test('late ack from an old turn token cannot update the new turn', async () => {
  const A = { id: 'agent-late' };
  const h = harness();
  h.watchdog.onStatus({ agent: A, status: 'running' });
  await settle();
  const token1 = h.watchdog.captureTurn(A);
  assert.ok(token1);
  assert.equal(h.watchdog.captureTurn(primary), null);
  h.now = 1100;
  await h.watchdog.onStatus({ agent: A, status: 'idle' });
  h.now = 2000;
  h.watchdog.onStatus({ agent: A, status: 'running' });
  const turn2 = h.watchdog._running.get(A.id);
  assert.notEqual(turn2, token1.turn);
  assert.equal(turn2.startedAt, 2000);

  h.watchdog.observedExplicit({ agent: A, turnToken: token1, status: 'completed', seq: 9 });
  assert.equal(turn2.explicitFinal, false);
  assert.equal(turn2.explicitStarted, false);
  assert.equal(token1.explicitFinal, false);
  assert.match(h.logs.join('\n'), /explicit_ack_stale/);

  h.watchdog.observedExplicit({ agent: A, turnToken: token1, status: 'completed', deduplicated: true, eventWallMs: 2500, seq: 10 });
  assert.equal(turn2.explicitFinal, false);

  // Explicitly captured null (no running turn at publish start) must not fall back to the current turn.
  h.watchdog.observedExplicit({ agent: A, turnToken: null, status: 'completed', seq: 11 });
  assert.equal(turn2.explicitFinal, false);

  const token2 = h.watchdog.captureTurn(A);
  assert.equal(token2.turn, turn2);
  assert.ok(token2.reportSeq > token1.reportSeq);
  h.watchdog.observedExplicit({ agent: A, turnToken: token2, status: 'in_progress', seq: 12 });
  assert.equal(turn2.explicitStarted, true);

  h.now = 2100;
  await h.watchdog.onStatus({ agent: A, status: 'idle' });
  h.now = 2200;
  h.watchdog.onStatus({ agent: A, status: 'running' });
  const turn3 = h.watchdog._running.get(A.id);
  assert.notEqual(turn3, turn2);
  h.watchdog.observedExplicit({ agent: A, turnToken: token2, status: 'completed', seq: 13 });
  assert.equal(turn3.explicitFinal, false);
  assert.equal(turn3.explicitStarted, false);
  h.watchdog.dispose();
});

await test('legacy observedExplicit without agent is ignored when multiple Agents are active', async () => {
  const A = { id: 'agent-A' };
  const B = { id: 'agent-B' };
  const h = harness();
  h.watchdog.onStatus({ agent: A, status: 'running' });
  h.watchdog.onStatus({ agent: B, status: 'running' });
  await settle();
  h.now = 1500;
  h.watchdog.observedExplicit({ status: 'completed', seq: 1 });
  assert.equal(h.watchdog._running.get(A.id).explicitFinal, false);
  assert.equal(h.watchdog._running.get(B.id).explicitFinal, false);
  assert.match(h.logs.join('\n'), /explicit_ack_ambiguous_agents/);
  h.watchdog.dispose();
});

await test('old settling turn cannot delete a new turn; late idle/disposed from old Agent ref is ignored', async () => {
  let releaseUnreported;
  const gate = new Promise((resolve) => { releaseUnreported = resolve; });
  const publishCalls = [];
  const h = harness({
    publishHandler: async (event) => {
      publishCalls.push(event);
      if (event.data && event.data.status === 'unreported' && event.agent_id === 'agent-slow') await gate;
      return undefined;
    },
  });
  const A1 = { id: 'agent-slow' };
  h.watchdog.onStatus({ agent: A1, status: 'running' });
  await settle();
  h.now = 2000;
  h.watchdog.onToolResult({ name: 'read', agent: A1 }, { isError: false });
  h.now = 2100;
  const idlePromise = h.watchdog.onStatus({ agent: A1, status: 'idle' });
  await flush();
  assert.equal(publishCalls.length, 1);
  assert.equal(publishCalls[0].data.status, 'unreported');
  assert.equal(h.watchdog._running.size, 0);

  const A2 = { id: 'agent-slow' };
  h.now = 2200;
  h.watchdog.onStatus({ agent: A2, status: 'running' });
  const newTurn = h.watchdog._running.get('agent-slow');
  assert.ok(newTurn);
  assert.equal(newTurn.agentRef, A2);

  releaseUnreported();
  await idlePromise;
  await flush();
  assert.equal(h.watchdog._running.get('agent-slow'), newTurn);
  assert.equal(newTurn.status, 'running');
  assert.equal(newTurn.autoFinalPublished, false);

  h.watchdog.onDisposed({ agent: A1 });
  assert.equal(h.watchdog._running.get('agent-slow'), newTurn);
  assert.match(h.logs.join('\n'), /stale_disposed/);
  h.watchdog.onStatus({ agent: A1, status: 'idle' });
  assert.equal(h.watchdog._running.get('agent-slow'), newTurn);
  assert.match(h.logs.join('\n'), /stale_idle/);

  h.now = 3100;
  await h.watchdog._tick();
  const activity = h.events.filter((e) => e.channel === 'agent.activity' && e.agent_id === 'agent-slow');
  assert.equal(activity.length, 1);
  assert.equal(activity[0].agent_id, 'agent-slow');

  h.watchdog.onToolResult({ name: 'read', agent: A2 }, { isError: false });
  h.now = 3200;
  await h.watchdog.onStatus({ agent: A2, status: 'idle' });
  const unreportedAttempts = publishCalls.filter((e) => e.data && e.data.status === 'unreported');
  assert.equal(unreportedAttempts.length, 2, 'old and new substantive turns each attempt their own honest unreported outcome');
  const unreported = h.events.filter((e) => e.channel === 'agent.result' && e.agent_id === 'agent-slow');
  assert.equal(unreported.length, 1, 'same-Agent identical unreported state remains deduplicated by the service');
  assert.match(h.logs.join('\n'), /auto_unreported_duplicate/);
  h.watchdog.dispose();
});

await test('per-Agent auto/unreported queue is serial while different Agents publish in parallel', async () => {
  let releaseA;
  const gate = new Promise((resolve) => { releaseA = resolve; });
  const order = [];
  const h = harness({
    publishHandler: async (event) => {
      order.push(`${event.agent_id}:${event.channel}:${event.data && event.data.status}`);
      if (event.agent_id === 'agent-A' && event.channel === 'agent.result') await gate;
      return undefined;
    },
  });
  const A1 = { id: 'agent-A' };
  const A2 = { id: 'agent-A' };
  const B = { id: 'agent-B' };
  h.watchdog.onStatus({ agent: A1, status: 'running' });
  h.watchdog.onStatus({ agent: B, status: 'running' });
  await settle();
  h.now = 1100;
  h.watchdog.onToolResult({ name: 'read', agent: A1 }, { isError: false });
  h.now = 1200;
  const idleA = h.watchdog.onStatus({ agent: A1, status: 'idle' });
  await flush();
  assert.deepEqual(order, ['agent-A:agent.result:unreported']);

  h.now = 1300;
  h.watchdog.onStatus({ agent: A2, status: 'running' });
  const newTurn = h.watchdog._running.get('agent-A');
  assert.ok(newTurn);
  assert.equal(newTurn.agentRef, A2);

  h.now = 2200;
  const tickPending = h.watchdog._tick(); // A2 grace elapsed; B grace elapsed too
  await flush();
  assert.ok(order.includes('agent-B:agent.activity:in_progress'), 'B must publish even while A is blocked');
  assert.ok(!order.includes('agent-A:agent.activity:in_progress'), 'A2 auto pulse waits behind A1 unreported in the same Agent queue');

  releaseA();
  await tickPending;
  await idleA;
  await flush();
  assert.deepEqual(order, [
    'agent-A:agent.result:unreported',
    'agent-B:agent.activity:in_progress',
    'agent-A:agent.activity:in_progress',
  ]);
  const aEvents = h.events.filter((e) => e.agent_id === 'agent-A');
  assert.deepEqual(aEvents.map((e) => e.data.status), ['unreported', 'in_progress'],
    'A1 unreported is accepted before A2 automatic progress even though B was saved first');
  const bEvent = h.events.find((e) => e.agent_id === 'agent-B');
  assert.equal(bEvent.data.status, 'in_progress');
  assert.equal(h.events.length, 3);
  assert.equal(h.watchdog._running.get('agent-A'), newTurn);
  assert.equal(newTurn.autoPublished, true);
  h.watchdog.dispose();
});

await test('tool without exec.agent attributes only when a single turn is active; stale refs are ignored', async () => {
  const A = { id: 'agent-A' };
  const B = { id: 'agent-B' };
  const h = harness();
  h.watchdog.onStatus({ agent: A, status: 'running' });
  h.watchdog.onStatus({ agent: B, status: 'running' });
  await settle();
  h.watchdog.onToolResult({ name: 'read' }, { isError: false });
  assert.equal(h.watchdog._running.get(A.id).toolCalls, 0);
  assert.equal(h.watchdog._running.get(B.id).toolCalls, 0);
  assert.match(h.logs.join('\n'), /tool_unattributed_multiple_agents/);

  h.watchdog.onToolResult({ name: 'read', agent: A }, { isError: false });
  assert.equal(h.watchdog._running.get(A.id).toolCalls, 1);
  assert.equal(h.watchdog._running.get(B.id).toolCalls, 0);

  await h.watchdog.onStatus({ agent: A, status: 'idle' });
  assert.equal(h.watchdog._running.size, 1);
  h.watchdog.onToolResult({ name: 'read' }, { isError: false });
  assert.equal(h.watchdog._running.get(B.id).toolCalls, 1);
  h.watchdog.onToolResult({ name: 'read', agent: A }, { isError: false });
  assert.equal(h.watchdog._running.get(B.id).toolCalls, 1);
  h.watchdog.dispose();
});

await test('an orphan turn/end does not allocate an unreclaimable actor', async () => {
  const h = harness();
  h.watchdog.onSessionEvent({ id: 'orphan-agent-tail' }, { type: 'turn/end', data: { turn: 0, reason: { kind: 'completed' } } });
  assert.equal(h.watchdog._actors.size, 0);
  assert.match(h.logs.join('\n'), /turn_end_ignored/);
  h.watchdog.dispose();
});

await test('old service echo omissions never count as acknowledged progress, unreported or heartbeat', async () => {
  // Heartbeat echo mismatch then recovery.
  let hbCalls = 0;
  const hh = harness({
    heartbeatHandler: async (payload) => {
      hbCalls += 1;
      return hbCalls === 1
        ? { ok: true, source: 'dsh.agent', state: payload.state }
        : { ok: true, source: 'dsh.agent', ...payload };
    },
  });
  hh.watchdog.onStatus({ agent: primary, status: 'running' });
  await settle();
  assert.match(hh.logs.join('\n'), /heartbeat_error .*identity/);
  hh.now = 3000;
  await hh.watchdog._tick();
  await flush();
  assert.equal(hbCalls, 2);
  assert.match(hh.logs.join('\n'), /heartbeat_recovered/);
  hh.watchdog.dispose();

  // Publish echo omission: auto pulse and unreported must be logged as errors and not marked published.
  const hp = harness({ dropIdentity: true });
  hp.watchdog.onStatus({ agent: primary, status: 'running' });
  await settle();
  hp.now = 1900;
  await hp.watchdog._tick();
  const turn = hp.watchdog._running.get(primary.id);
  assert.equal(hp.attempts.length, 1);
  assert.equal(turn.autoPublished, false);
  assert.match(hp.logs.join('\n'), /auto_progress_error .*agent_id/);
  hp.watchdog.onToolResult({ name: 'read', agent: primary }, { isError: false });
  hp.now = 2000;
  await hp.watchdog.onStatus({ agent: primary, status: 'idle' });
  assert.equal(hp.attempts.length, 2);
  assert.equal(hp.attempts[1].data.status, 'unreported');
  assert.equal(turn.autoFinalPublished, false);
  assert.match(hp.logs.join('\n'), /auto_unreported_error .*agent_id/);
  hp.watchdog.dispose();
});

await test('discovery recognizes every running live Agent, including subagents', async () => {
  const h = harness({ subagents: familyNames });
  h.watchdog.discover([
    { id: 'idle-main', status: 'idle' },
    { ...rootAgent, status: 'running' },
    { ...childAgent, status: 'running' },
  ]);
  assert.deepEqual([...h.watchdog._running.keys()], ['session-root', 'session-child']);
  assert.equal(h.heartbeats.length, 2);
  assert.equal(h.heartbeats.find((x) => x.agent_id === 'session-child').parent_agent_id, 'session-root');
  h.watchdog.dispose();
});

await test('failed publication is logged as reporting failure and never throws into the task', async () => {
  const logs = [];
  let clock = 1000;
  const wd = new AgentProgressWatchdog({
    publishEvent: async () => { throw new Error('service offline'); },
    postHeartbeat: async () => { throw new Error('heartbeat offline'); },
  }, { now: () => clock, logger: (line) => logs.push(line) });
  wd.onStatus({ agent: primary, status: 'running' }); await settle();
  clock = 1900; await wd._tick();
  wd.onToolResult({ name: 'read', agent: primary }, { isError: false });
  await wd.onStatus({ agent: primary, status: 'idle' });
  const joined = logs.join('\n');
  assert.match(joined, /auto_progress_error/); assert.match(joined, /auto_unreported_error/); assert.match(joined, /heartbeat_error/);
  wd.dispose();
});

await test('disposed watchdog is completely quiet, clears state and unrefs its timer', async () => {
  const h = harness();
  h.watchdog.start();
  assert.ok(h.watchdog._timer);
  if (typeof h.watchdog._timer.hasRef === 'function') assert.equal(h.watchdog._timer.hasRef(), false);
  h.watchdog.onStatus({ agent: primary, status: 'running' }); await settle();
  const heartbeatsBefore = h.heartbeats.length;
  h.watchdog.dispose();
  assert.equal(h.watchdog._timer, null);
  assert.equal(h.watchdog._actors.size, 0);
  h.now = 50000;
  await h.watchdog._tick();
  h.watchdog.onToolResult({ name: 'read', agent: primary }, { isError: true });
  h.watchdog.observedExplicit({ agent: primary, status: 'completed', seq: 1 });
  assert.equal(h.events.length, 0);
  assert.equal(h.heartbeats.length, heartbeatsBefore);
  assert.equal(h.watchdog.onStatus({ agent: primary, status: 'running' }), undefined);
});

await test('A: out-of-order explicit acks keep a newer terminal sticky; only a strictly later progress reopens', async () => {
  const A = { id: 'agent-ack-order' };
  const h = harness();
  h.watchdog.onStatus({ agent: A, status: 'running' });
  await settle();
  const progress = h.watchdog.captureTurn(A);
  const olderTerminal = h.watchdog.captureTurn(A);
  const completed = h.watchdog.captureTurn(A);
  assert.ok(progress.reportSeq < olderTerminal.reportSeq && olderTerminal.reportSeq < completed.reportSeq,
    'every capture of the same shared turn gets its own increasing ordinal');
  assert.notEqual(progress, olderTerminal);
  assert.equal(progress.turn, completed.turn);

  // The later captured terminal is acknowledged first. Older progress and an
  // older terminal arriving afterwards must not rewrite its status.
  h.watchdog.observedExplicit({ turnToken: completed, status: 'completed', seq: 61 });
  h.watchdog.observedExplicit({ turnToken: olderTerminal, status: 'blocked', seq: 60 });
  h.watchdog.observedExplicit({ turnToken: progress, status: 'in_progress', seq: 59 });
  const shared = h.watchdog._running.get(A.id);
  assert.equal(shared.explicitFinal, true);
  assert.equal(shared.finalStatus, 'completed');
  assert.equal(shared.lastExplicitStatus, 'completed');
  assert.equal(shared.acceptedSeqs.has(60), true, 'accepted server events are still tracked for dedup membership');
  assert.match(h.logs.join('\n'), /explicit_ack_superseded/);
  await h.watchdog.onStatus({ agent: A, status: 'idle' });
  assert.ok(!h.events.some((e) => e.channel === 'agent.result' && e.data.status === 'unreported'),
    'an older nonterminal ack must not reopen the turn and cause a false unreported result');
  h.watchdog.dispose();

  const h2 = harness();
  h2.watchdog.onStatus({ agent: A, status: 'running' });
  await settle();
  const terminal = h2.watchdog.captureTurn(A);
  const laterProgress = h2.watchdog.captureTurn(A);
  h2.watchdog.observedExplicit({ turnToken: terminal, status: 'completed', seq: 70 });
  h2.watchdog.observedExplicit({ turnToken: laterProgress, status: 'in_progress', seq: 71 });
  let turn = h2.watchdog._running.get(A.id);
  assert.equal(turn.explicitFinal, false, 'a strictly later nonterminal explicitly reopens');
  assert.equal(turn.explicitStarted, true);
  assert.equal(turn.lastExplicitStatus, 'in_progress');
  const blocked = h2.watchdog.captureTurn(A);
  h2.watchdog.observedExplicit({ turnToken: blocked, status: 'blocked', seq: 72 });
  assert.equal(turn.explicitFinal, true);
  assert.equal(turn.finalStatus, 'blocked');
  // Replaying the older progress token (even with a later arrival) is not a
  // newer capture and cannot reopen a terminal again.
  h2.watchdog.observedExplicit({ turnToken: laterProgress, status: 'in_progress', seq: 73 });
  turn = h2.watchdog._running.get(A.id);
  assert.equal(turn.explicitFinal, true);
  assert.equal(turn.finalStatus, 'blocked');
  await h2.watchdog.onStatus({ agent: A, status: 'idle' });
  assert.ok(!h2.events.some((e) => e.data.status === 'unreported'));
  h2.watchdog.dispose();
});

await test('E: a same-millisecond duplicate from the previous turn is rejected by accepted seq membership', async () => {
  const A = { id: 'agent-same-ms' };
  const h = harness();
  h.now = 1000;
  h.watchdog.onStatus({ agent: A, status: 'running' });
  await settle();
  h.watchdog.observedExplicit({ turnToken: h.watchdog.captureTurn(A), status: 'completed', seq: 30 });
  assert.equal(h.watchdog._running.get(A.id).acceptedSeqs.has(30), true);
  await h.watchdog.onStatus({ agent: A, status: 'idle' });
  await flush();
  assert.equal(h.watchdog._actors.has(A.id), false);

  // The new turn begins at the exact same fake wall-clock millisecond. Its
  // accepted set is empty; seq 30 belonged to the previous turn.
  h.now = 1000;
  h.watchdog.onStatus({ agent: A, status: 'running' });
  await settle();
  const turn2 = h.watchdog._running.get(A.id);
  assert.equal(turn2.startedAt, 1000);
  h.watchdog.observedExplicit({
    agent: A, status: 'completed', seq: 30, deduplicated: true, eventWallMs: 1000,
  });
  assert.equal(turn2.explicitFinal, false);
  assert.equal(turn2.explicitStarted, false);
  assert.equal(turn2.acceptedSeqs.size, 0);
  assert.match(h.logs.join('\n'), /explicit_duplicate_ignored/);
  h.watchdog.onToolResult({ name: 'read', agent: A }, { isError: false });
  await h.watchdog.onStatus({ agent: A, status: 'idle' });
  assert.equal(h.events.filter((e) => e.channel === 'agent.result' && e.data.status === 'unreported').length, 1,
    'the old completed event does not suppress the new turn’s honest unreported outcome');
  h.watchdog.dispose();
});

await test('B: session/event turn/start claims the provisional turn, turn/end settles each real round, heartbeat stays running between turns', async () => {
  const A = { id: 'agent-real-turns', session: { header: { id: 'agent-real-turns' } } };
  const session = { id: A.id, header: A.session.header };
  const h = harness();
  h.now = 1000;
  h.watchdog.onStatus({ agent: A, status: 'running' });
  await settle();
  const provisional = h.watchdog._running.get(A.id);
  h.watchdog.onToolResult({ name: 'read', agent: A }, { isError: false });
  assert.equal(provisional.toolCalls, 1);

  const started1 = h.watchdog.onSessionEvent(session, { type: 'turn/start', seq: 2, time: 1000, data: { turn: 1 } });
  assert.equal(started1, provisional, 'first turn/start claims the provisional status turn without duplicating it');
  assert.equal(provisional.eventBound, true);
  assert.equal(provisional.turnNumber, 1);
  assert.equal(provisional.startedAt, 1000);
  assert.equal(provisional.toolCalls, 1);
  assert.equal(h.watchdog._running.size, 1);

  h.now = 1500;
  h.watchdog.observedExplicit({ turnToken: h.watchdog.captureTurn(A), status: 'completed', seq: 80 });
  assert.equal(provisional.explicitFinal, true);
  h.now = 1600;
  await h.watchdog.onSessionEvent(session, { type: 'turn/end', seq: 5, time: 1600, data: { turn: 1, reason: { kind: 'completed' } } });
  assert.equal(provisional.status, 'ended');
  assert.equal(h.watchdog._running.size, 0);
  assert.ok(!h.events.some((e) => e.data.status === 'unreported'), 'the acknowledged first turn is settled without a fallback');
  assert.equal(h.watchdog._actors.has(A.id), true, 'actor stays while agent.status is still running between turns');

  // Between turns there is no active Turn/token, but the running heartbeat
  // cadence is still driven by agent.status.
  h.now = 4000;
  await h.watchdog._tick();
  await flush();
  assert.equal(h.heartbeats.filter((x) => x.state === 'running' && x.agent_id === A.id).length, 2,
    'running heartbeat continues while no turn is active');
  assert.equal(h.watchdog.captureTurn(A), null);

  h.now = 4100;
  const turn2 = h.watchdog.onSessionEvent(session, { type: 'turn/start', seq: 8, time: 4100, data: { turn: 2 } });
  assert.ok(turn2 && turn2 !== provisional);
  assert.equal(h.watchdog._running.get(A.id), turn2);
  assert.equal(turn2.startedAt, 4100);
  assert.equal(turn2.explicitFinal, false, 'previous turn explicitFinal does not leak into the new turn');
  assert.equal(turn2.explicitStarted, false);
  assert.equal(turn2.toolCalls, 0, 'previous turn toolCalls do not leak into the new turn');
  assert.equal(turn2.turnNumber, 2);
  assert.equal(provisional.toolCalls, 1);
  const token2 = h.watchdog.captureTurn(A);
  assert.equal(token2.turn, turn2);
  assert.ok(token2.reportSeq > 0);

  // Late end of the previous numeric turn cannot settle the new one.
  await h.watchdog.onSessionEvent(session, { type: 'turn/end', data: { turn: 1, reason: { kind: 'completed' } } });
  assert.equal(h.watchdog._running.get(A.id), turn2);
  assert.equal(turn2.status, 'running');

  // New turn auto-progress is not suppressed by the old turn's explicitFinal.
  h.now = 5000;
  await h.watchdog._tick();
  const activity = h.events.filter((e) => e.agent_id === A.id && e.channel === 'agent.activity');
  assert.equal(activity.length, 1);
  assert.equal(activity[0].data.status, 'in_progress');

  // A quick tool-free second round stays non-substantive: the first round's
  // tool count is not shared with it.
  h.now = 5200;
  await h.watchdog.onSessionEvent(session, { type: 'turn/end', data: { turn: 2, reason: { kind: 'completed' } } });
  assert.equal(turn2.status, 'ended');
  assert.ok(!h.events.some((e) => e.data.status === 'unreported'));
  assert.equal(h.watchdog._actors.has(A.id), true);

  h.now = 5300;
  const turn3 = h.watchdog.onSessionEvent(session, { type: 'turn/start', data: { turn: 3 } });
  assert.ok(turn3 && turn3 !== turn2 && turn3 !== provisional);
  assert.equal(turn3.toolCalls, 0);
  assert.equal(turn3.explicitFinal, false);
  h.watchdog.onToolResult({ name: 'read', agent: A }, { isError: false });
  assert.equal(turn3.toolCalls, 1);
  assert.equal(turn2.toolCalls, 0);
  h.now = 5400;
  await h.watchdog.onSessionEvent(session, { type: 'turn/end', data: { turn: 3, reason: { kind: 'completed' } } });
  const unreported = h.events.filter((e) => e.channel === 'agent.result' && e.data.status === 'unreported');
  assert.equal(unreported.length, 1);
  assert.equal(unreported[0].agent_id, A.id);
  assert.equal(h.watchdog._actors.has(A.id), true, 'running phase remains for heartbeat until status idle');

  h.now = 5500;
  await h.watchdog.onStatus({ agent: A, status: 'idle' });
  await flush();
  assert.equal(h.heartbeats.at(-1).state, 'idle');
  assert.equal(h.heartbeats.at(-1).agent_id, A.id);
  assert.equal(h.events.filter((e) => e.data.status === 'unreported').length, 1,
    'status idle after a settled real turn does not emit a duplicate unreported fallback');
  assert.equal(h.watchdog._actors.has(A.id), false, 'idle heartbeat success allows actor reclamation');
  h.watchdog.dispose();
});

await test('D: missing parent/name observations are merged stickily and stale running cannot rewrite the bound identity', async () => {
  const id = 'agent-merge-id';
  const names = new WeakMap();
  const ref1 = { id, session: { header: { id, origin: 'subagent', parentSession: 'parent-original' } } };
  const ref2 = { id }; // temporary missing header + temporarily missing namesOf result
  const subagents = { namesOf: (agent) => ({ self: names.get(agent) }) };
  names.set(ref1, 'lead/worker');
  const h = harness({ subagents });
  h.now = 1000;
  h.watchdog.onStatus({ agent: ref1, status: 'running' });
  await settle();
  assert.equal(h.heartbeats.at(-1).agent_name, 'lead/worker');
  assert.equal(h.heartbeats.at(-1).parent_agent_id, 'parent-original');
  const turn1 = h.watchdog._running.get(id);
  await h.watchdog.onStatus({ agent: ref1, status: 'idle' });
  await flush();
  assert.equal(h.watchdog._actors.has(id), false, 'first turn actor is reclaimed but lightweight binding remains');

  h.now = 2000;
  h.watchdog.onStatus({ agent: ref2, status: 'running' });
  await settle();
  const actor = h.watchdog._actors.get(id);
  const turn2 = h.watchdog._running.get(id);
  const expected = { legacy: false, agent_id: id, agent_name: 'lead/worker', parent_agent_id: 'parent-original' };
  assert.notEqual(turn2, turn1);
  assert.deepEqual(actor.identity, expected, 'missing header/fallback never erases known parent or real name');
  assert.deepEqual(turn2.identity, expected);
  assert.deepEqual(h.heartbeats.at(-1).parent_agent_id, 'parent-original');
  assert.equal(h.heartbeats.at(-1).agent_name, 'lead/worker');
  assert.equal(h.watchdog._staleRefs.has(ref1), true, 'superseded ref is weakly marked stale');

  // A late running from the superseded object claims a different parent/name.
  // It must be rejected before identity or turn state is written.
  names.set(ref1, 'hijacked/name');
  ref1.session.header.parentSession = 'parent-evil';
  h.now = 2100;
  const hbBeforeStale = h.heartbeats.length;
  h.watchdog.onStatus({ agent: ref1, status: 'running' });
  await flush();
  assert.match(h.logs.join('\n'), /stale_running/);
  assert.deepEqual(actor.identity, expected);
  assert.deepEqual(turn2.identity, expected);
  assert.equal(h.watchdog._running.get(id), turn2);
  assert.equal(turn2.startedAt, 2000);
  assert.equal(h.heartbeats.length, hbBeforeStale, 'stale running does not trigger or rewrite heartbeats');

  // A fresh real rename is legitimate; after it disappears, the real name is
  // still not replaced by the fallback.
  names.set(ref2, 'lead/renamed-worker');
  h.now = 2200;
  h.watchdog.onStatus({ agent: ref2, status: 'running' });
  assert.equal(actor.identity.agent_name, 'lead/renamed-worker');
  assert.equal(actor.identity.parent_agent_id, 'parent-original');
  assert.equal(turn2.identity.agent_name, 'lead/renamed-worker');
  assert.equal(turn2.startedAt, 2000);
  names.delete(ref2);
  h.now = 2300;
  h.watchdog.onStatus({ agent: ref2, status: 'running' });
  assert.equal(actor.identity.agent_name, 'lead/renamed-worker');
  assert.equal(actor.identity.parent_agent_id, 'parent-original');

  h.now = 2900;
  await h.watchdog._tick();
  const auto = h.events.find((e) => e.agent_id === id && e.channel === 'agent.activity');
  assert.ok(auto);
  assert.equal(auto.agent_name, 'lead/renamed-worker');
  assert.equal(auto.parent_agent_id, 'parent-original');
  h.now = 3500;
  await h.watchdog._tick();
  await flush();
  assert.equal(h.heartbeats.at(-1).state, 'running');
  assert.equal(h.heartbeats.at(-1).agent_name, 'lead/renamed-worker');
  assert.equal(h.heartbeats.at(-1).parent_agent_id, 'parent-original');
  h.watchdog.onStatus({ agent: ref1, status: 'idle' });
  assert.equal(h.watchdog._running.get(id), turn2);
  assert.match(h.logs.join('\n'), /stale_idle/);
  h.watchdog.dispose();
});

await test('F: actors wait for jobs/heartbeats then release strong refs, retaining only weak supersession state', async () => {
  let releaseUnreported;
  const gate = new Promise((resolve) => { releaseUnreported = resolve; });
  const h = harness({
    publishHandler: async (event) => {
      if (event.agent_id === 'agent-reap-job' && event.data && event.data.status === 'unreported') await gate;
      return undefined;
    },
  });
  const A = { id: 'agent-reap-job' };
  h.watchdog.onStatus({ agent: A, status: 'running' });
  await settle();
  h.now = 1200;
  h.watchdog.onToolResult({ name: 'read', agent: A }, { isError: false });
  const idleJob = h.watchdog.onStatus({ agent: A, status: 'idle' });
  await flush();
  assert.equal(h.watchdog._actors.has(A.id), true, 'blocked unreported job keeps actor alive');
  assert.equal(h.watchdog._running.has(A.id), false);
  releaseUnreported();
  await idleJob;
  await flush();
  assert.equal(h.watchdog._actors.has(A.id), false);
  const binding = h.watchdog._bindings.get(A.id);
  assert.ok(binding && binding.refs.length >= 1);
  assert.ok(binding.refs.every((weak) => weak instanceof WeakRef), 'binding retains WeakRefs, not strong Agents');
  assert.deepEqual(binding.identity, { legacy: false, agent_id: A.id, agent_name: 'Agent reap-job' });
  h.watchdog.dispose();

  let releaseIdle;
  const h2 = harness({
    heartbeatHandler: (payload) => {
      if (payload.state !== 'idle') return Promise.resolve({ ok: true, source: 'dsh.agent', ...payload });
      return new Promise((resolve) => {
        releaseIdle = () => resolve({ ok: true, source: 'dsh.agent', ...payload });
      });
    },
  });
  const B = { id: 'agent-reap-heartbeat' };
  h2.watchdog.onStatus({ agent: B, status: 'running' });
  await settle();
  await h2.watchdog.onStatus({ agent: B, status: 'idle' });
  await flush();
  assert.equal(h2.watchdog._actors.has(B.id), true, 'in-flight idle heartbeat keeps actor alive');
  assert.equal(typeof releaseIdle, 'function');
  releaseIdle();
  await flush();
  assert.equal(h2.watchdog._actors.has(B.id), false);
  assert.equal(h2.watchdog._running.has(B.id), false);
  assert.ok(h2.watchdog._bindings.get(B.id).refs.every((weak) => weak instanceof WeakRef));
  // A new shape supersedes the reclaimed B ref; late events remain blocked.
  const B2 = { id: B.id };
  h2.now = 3000;
  h2.watchdog.onStatus({ agent: B2, status: 'running' });
  assert.equal(h2.watchdog._staleRefs.has(B), true);
  h2.watchdog.onDisposed({ agent: B });
  assert.equal(h2.watchdog._running.get(B.id).agentRef, B2);
  assert.match(h2.logs.join('\n'), /stale_disposed/);
  h2.watchdog.dispose();
});

await test('G: failed idle heartbeat re-arms with backoff retried by tick until success, or is superseded by running', async () => {
  let idleAttempts = 0;
  const h = harness({
    heartbeatHandler: async (payload) => {
      if (payload.state === 'idle') {
        idleAttempts += 1;
        if (idleAttempts <= 2) throw new Error('idle heartbeat offline');
      }
      return { ok: true, source: 'dsh.agent', ...payload };
    },
  });
  const A = { id: 'agent-idle-retry' };
  h.now = 1000;
  h.watchdog.onStatus({ agent: A, status: 'running' });
  await settle();
  await h.watchdog.onStatus({ agent: A, status: 'idle' });
  await flush();
  assert.equal(idleAttempts, 1);
  assert.match(h.logs.join('\n'), /heartbeat_idle_error/);
  assert.equal(h.watchdog._actors.has(A.id), true, 'pending idle retry retains the actor');
  assert.equal(h.watchdog._actors.get(A.id).heartbeat.pendingIdle, true);

  h.now = 2499;
  await h.watchdog._tick();
  await flush();
  assert.equal(idleAttempts, 1, 'no retry before backoff deadline');
  h.now = 2500;
  await h.watchdog._tick();
  await flush();
  assert.equal(idleAttempts, 2, 'tick retries the still-pending idle heartbeat');
  assert.equal(h.watchdog._actors.has(A.id), true);
  h.now = 4000;
  await h.watchdog._tick();
  await flush();
  assert.equal(idleAttempts, 2, 'second failure uses exponential backoff');
  h.now = 5500;
  await h.watchdog._tick();
  await flush();
  assert.equal(idleAttempts, 3);
  assert.match(h.logs.join('\n'), /heartbeat_idle_recovered/);
  assert.equal(h.watchdog._actors.has(A.id), false, 'successful retry allows reclamation');
  h.watchdog.dispose();

  let interruptedIdleCalls = 0;
  const states = [];
  const h2 = harness({
    heartbeatHandler: async (payload) => {
      states.push(payload.state);
      if (payload.state === 'idle' && interruptedIdleCalls++ === 0) throw new Error('idle offline');
      return { ok: true, source: 'dsh.agent', ...payload };
    },
  });
  const B = { id: 'agent-idle-superseded' };
  h2.now = 1000;
  h2.watchdog.onStatus({ agent: B, status: 'running' });
  await settle();
  await h2.watchdog.onStatus({ agent: B, status: 'idle' });
  await flush();
  assert.equal(interruptedIdleCalls, 1);
  assert.equal(h2.watchdog._actors.get(B.id).heartbeat.pendingIdle, true);
  h2.now = 1500;
  h2.watchdog.onStatus({ agent: B, status: 'running' });
  await flush();
  assert.equal(states.at(-1), 'running', 'new running state immediately supersedes pending idle recovery');
  const hb = h2.watchdog._actors.get(B.id).heartbeat;
  assert.equal(hb.pendingIdle, false);
  assert.equal(hb.retryAt, 0);
  h2.now = 2500;
  await h2.watchdog._tick();
  await flush();
  assert.equal(interruptedIdleCalls, 1, 'superseded idle heartbeat is not retried while running');
  h2.now = 3000;
  await h2.watchdog.onStatus({ agent: B, status: 'idle' });
  await flush();
  assert.equal(interruptedIdleCalls, 2);
  assert.equal(states.at(-1), 'idle');
  assert.equal(h2.watchdog._actors.has(B.id), false);
  h2.watchdog.dispose();
});

await test('H: identity echo validation mirrors the Python client field by field', () => {
  const childExpected = { agent_id: 'child-A', agent_name: 'Lead Child', parent_agent_id: 'parent-A' };
  assert.equal(identityEchoError({ ...childExpected }, childExpected), null);
  assert.equal(identityEchoError({ agent_id: 'other', agent_name: 'Lead Child', parent_agent_id: 'parent-A' }, childExpected)?.includes('agent_id'), true);
  assert.equal(identityEchoError({ agent_id: 'child-A', parent_agent_id: 'parent-A' }, childExpected)?.includes('agent_name'), true);
  assert.equal(identityEchoError({ agent_id: 'child-A', agent_name: 'Different', parent_agent_id: 'parent-A' }, childExpected)?.includes('agent_name'), true);
  assert.equal(identityEchoError({ agent_id: 'child-A', agent_name: 'Lead Child' }, childExpected)?.includes('parent_agent_id'), true);
  assert.equal(identityEchoError({ agent_id: 'child-A', agent_name: 'Lead Child', parent_agent_id: null }, childExpected)?.includes('parent_agent_id'), true);
  assert.equal(identityEchoError({ agent_id: 'child-A', agent_name: 'Lead Child', parent_agent_id: 'wrong' }, childExpected)?.includes('parent_agent_id'), true);
  const rootExpected = { agent_id: 'root-A', agent_name: 'Lead' };
  assert.equal(identityEchoError({ agent_id: 'root-A', agent_name: 'Lead', parent_agent_id: null }, rootExpected), null,
    'a root parent echoed as null is accepted when the request omitted parent');
  assert.equal(identityEchoError({ agent_id: 'root-A', agent_name: 'Lead' }, rootExpected), null,
    'a root parent omitted in the echo is also accepted');
  assert.equal(identityEchoError({ agent_id: 'root-A' }, rootExpected)?.includes('agent_name'), true);
  assert.equal(identityEchoError({ ...childExpected }, { agent_id: 'child-A', agent_name: '  Lead   Child  ', parent_agent_id: 'parent-A' }), null,
    'name echo is compared after whitespace normalization like the Python client');
  assert.equal(identityEchoError({}, {}), null, 'legacy requests without explicit agent_id keep working');
});

await test('H: heartbeat echo rejects missing agent_name or parent, backs off, then recovers on full echo', async () => {
  let calls = 0;
  const h = harness({
    subagents: familyNames,
    heartbeatHandler: async (payload) => {
      calls += 1;
      const body = { ok: true, source: 'dsh.agent', ...payload };
      if (calls === 1) delete body.agent_name;
      if (calls === 2) delete body.parent_agent_id;
      return body;
    },
  });
  h.now = 1000;
  h.watchdog.onStatus({ agent: childAgent, status: 'running' });
  await settle();
  assert.equal(calls, 1);
  assert.match(h.logs.join('\n'), /heartbeat_error .*agent_name/);
  assert.equal(h.heartbeats[0].agent_name, 'lead/researcher');
  assert.equal(h.heartbeats[0].parent_agent_id, 'session-root');
  h.now = 2500;
  await h.watchdog._tick();
  await flush();
  assert.equal(calls, 2);
  assert.ok(!h.logs.join('\n').includes('heartbeat_recovered'),
    'missing parent echo is still a rejected heartbeat even though the repeated-error log is suppressed');
  h.now = 4000;
  await h.watchdog._tick();
  await flush();
  assert.equal(calls, 2, 'second failure waits for the longer backoff');
  h.now = 5500;
  await h.watchdog._tick();
  await flush();
  assert.equal(calls, 3);
  assert.match(h.logs.join('\n'), /heartbeat_recovered/);
  assert.equal(h.heartbeats.at(-1).state, 'running');
  assert.equal(h.heartbeats.at(-1).agent_name, 'lead/researcher');
  assert.equal(h.heartbeats.at(-1).parent_agent_id, 'session-root');
  h.watchdog.dispose();
});

// ---------------------------------------------------------------------------
// Explicit publish tool through the real host bridge with a fake HTTP double.
// No live panel service is contacted; AGENT_PANEL_URL points to a fake fetch.
// ---------------------------------------------------------------------------
const realFetch = globalThis.fetch;
const envBackup = { url: process.env.AGENT_PANEL_URL, home: process.env.AGENT_PANEL_HOME };
const tempHome = fs.mkdtempSync(path.join(os.tmpdir(), 'agent-panel-watchdog-test-'));
fs.writeFileSync(path.join(tempHome, 'write_token.txt'), 'test-token-012345678901234567890123\n');
process.env.AGENT_PANEL_URL = 'http://127.0.0.1:32178';
process.env.AGENT_PANEL_HOME = tempHome;

const subagentsService = {
  namesOf(agent) {
    return { self: ({ 'session-root': 'lead', 'session-child': 'lead/researcher' })[agent.id] || `unknown-${agent.id}` };
  },
};

function makePanelDouble() {
  const panel = {
    calls: [], seq: 100, echoAgent: true, beforePublish: null,
    transformPublishEvent: null, transformHeartbeatBody: null,
  };
  globalThis.fetch = async (url, init = {}) => {
    const payload = JSON.parse(init.body || '{}');
    const pathname = new URL(url).pathname;
    panel.calls.push({ path: pathname, payload, auth: init.headers && init.headers.authorization });
    if (pathname === '/api/v1/publish') {
      if (panel.beforePublish) await panel.beforePublish(payload);
      let saved = { ...payload, seq: ++panel.seq, received_wall_ms: Date.now() };
      if (!panel.echoAgent) { delete saved.agent_id; delete saved.agent_name; delete saved.parent_agent_id; }
      if (panel.transformPublishEvent) saved = panel.transformPublishEvent(saved, payload);
      return { ok: true, status: 201, json: async () => ({ ok: true, deduplicated: false, event: saved }) };
    }
    if (pathname === '/api/v1/heartbeat') {
      let body = { ok: true, source: payload.source, state: payload.state, wall_ms: Date.now(), ttl_ms: 5000 };
      if (panel.echoAgent) {
        body.agent_id = payload.agent_id; body.agent_name = payload.agent_name;
        if (payload.parent_agent_id) body.parent_agent_id = payload.parent_agent_id;
      }
      if (panel.transformHeartbeatBody) body = panel.transformHeartbeatBody(body, payload);
      return { ok: true, status: 200, json: async () => body };
    }
    return { ok: false, status: 404, json: async () => ({ ok: false, error: 'not found' }) };
  };
  return panel;
}

function makeContext() {
  const tools = new Map();
  const listeners = new Map();
  const disposers = [];
  const ctx = {
    skills: { register: () => () => {} },
    systemPrompt: { section: () => () => {} },
    effect: (fn) => { const d = fn(); if (typeof d === 'function') disposers.push(d); },
    on: (event, listener) => {
      const arr = listeners.get(event) || [];
      arr.push(listener);
      listeners.set(event, arr);
      return () => { const i = arr.indexOf(listener); if (i >= 0) arr.splice(i, 1); };
    },
    tools: { register: (definition) => { tools.set(definition.name, definition); return () => tools.delete(definition.name); } },
    get: (name) => (name === 'subagents' ? subagentsService : undefined),
  };
  const emit = async (event, ...args) => {
    for (const listener of [...(listeners.get(event) || [])]) await listener(...args);
  };
  return { ctx, tools, listeners, emit, dispose: () => { for (const d of disposers) { try { d(); } catch {} } } };
}

try {
  await test('explicit publish allows a subagent, binds exec.agent identity and ignores spoofed model args', async () => {
    const panel = makePanelDouble();
    const { ctx, tools, emit, dispose } = makeContext();
    apply(ctx, { autoStart: false });
    try {
      const root = { id: 'session-root', status: 'running', session: { header: { id: 'session-root' } } };
      const child = {
        id: 'session-child', status: 'running',
        session: { header: { id: 'session-child', origin: 'subagent', parentSession: 'session-root' } },
      };
      await emit('agent/status', { agent: root, status: 'running' });
      await emit('agent/status', { agent: child, status: 'running' });
      await flush();
      const heartbeats = panel.calls.filter((c) => c.path === '/api/v1/heartbeat');
      const childHb = heartbeats.find((c) => c.payload.agent_id === 'session-child');
      assert.ok(childHb, 'child heartbeat must carry its identity');
      assert.equal(childHb.payload.agent_name, 'lead/researcher');
      assert.equal(childHb.payload.parent_agent_id, 'session-root');

      const tool = tools.get('agent_panel_publish');
      assert.ok(tool);
      const result = await tool.execute(
        { text: '子代理独立汇报。', status: 'in_progress', agent_id: 'session-root', agent_name: 'spoofed', parent_agent_id: '@legacy' },
        { agent: child },
      );
      assert.equal(result.ok, true);
      assert.equal(result.suppressed, undefined);
      assert.equal(result.agent_id, 'session-child');
      assert.equal(result.agent_name, 'lead/researcher');
      assert.equal(result.parent_agent_id, 'session-root');
      const publish = panel.calls.find((c) => c.path === '/api/v1/publish');
      assert.ok(publish);
      assert.equal(publish.payload.agent_id, 'session-child');
      assert.equal(publish.payload.agent_name, 'lead/researcher');
      assert.equal(publish.payload.parent_agent_id, 'session-root');
      assert.equal(publish.payload.text, '子代理独立汇报。');
      assert.equal(publish.payload.channel, 'agent.activity');

      const final = await tool.execute({ text: '子代理完成。', status: 'completed' }, { agent: child });
      assert.equal(final.ok, true);
      assert.equal(final.explicitly_completed, true);
      await emit('agent/status', { agent: child, status: 'idle' });
      await flush();
      const publishes = panel.calls.filter((c) => c.path === '/api/v1/publish');
      assert.ok(!publishes.some((c) => c.payload.agent_id === 'session-child' && c.payload.data && c.payload.data.status === 'unreported'),
        'acknowledged child completion must suppress its unreported fallback');
      assert.ok(!publishes.some((c) => c.payload.data && c.payload.data.status === 'unreported'),
        'child idle must not finalize or publish for the still-running root');
      const childAuth = publishes.filter((c) => c.payload.agent_id === 'session-child').every((c) => c.auth === 'Bearer test-token-012345678901234567890123');
      assert.equal(childAuth, true);
    } finally {
      dispose();
    }
  });

  await test('explicit publish rejects an old service that silently swallows identity fields', async () => {
    const panel = makePanelDouble();
    const { ctx, tools, emit, dispose } = makeContext();
    apply(ctx, { autoStart: false });
    try {
      const agent = { id: 'session-old', status: 'running', session: { header: { id: 'session-old' } } };
      await emit('agent/status', { agent, status: 'running' });
      await flush();
      panel.echoAgent = false;
      const tool = tools.get('agent_panel_publish');
      const result = await tool.execute({ text: '需要回显。', status: 'completed' }, { agent });
      assert.equal(result.ok, false);
      assert.match(result.error, /agent identity|agent_id/);
      assert.equal(result.suppressed, undefined);

      // Because the completion was not acknowledged, a substantive idle turn still produces an honest unreported fallback.
      panel.echoAgent = true;
      await emit('tools/result', { name: 'read', agent }, { isError: false });
      await emit('agent/status', { agent, status: 'idle' });
      await flush();
      const unreported = panel.calls.filter((c) => c.path === '/api/v1/publish' && c.payload.data && c.payload.data.status === 'unreported');
      assert.equal(unreported.length, 1);
      assert.equal(unreported[0].payload.agent_id, 'session-old');
    } finally {
      dispose();
    }
  });

  await test('late explicit ack from a superseded turn does not mark the new turn reported', async () => {
    const panel = makePanelDouble();
    let release;
    const gate = new Promise((resolve) => { release = resolve; });
    panel.beforePublish = async (payload) => { if (payload.text === '旧轮完成。') await gate; };
    const { ctx, tools, emit, dispose } = makeContext();
    apply(ctx, { autoStart: false });
    try {
      const agent = { id: 'session-late', status: 'running', session: { header: { id: 'session-late' } } };
      await emit('agent/status', { agent, status: 'running' });
      await flush();
      const tool = tools.get('agent_panel_publish');
      const pendingAck = tool.execute({ text: '旧轮完成。', status: 'completed' }, { agent });
      await flush();
      // Old turn ends while its completed publish is still awaiting the ack, then the same Agent starts a new turn.
      await emit('agent/status', { agent, status: 'idle' });
      await emit('agent/status', { agent, status: 'running' });
      release();
      const result = await pendingAck;
      assert.equal(result.ok, true);
      // Make the new turn substantive; its idle must still produce unreported because the late ack belonged to the old turn.
      await emit('tools/result', { name: 'read', agent }, { isError: false });
      await emit('agent/status', { agent, status: 'idle' });
      await flush();
      const unreported = panel.calls.filter((c) => c.path === '/api/v1/publish' && c.payload.data && c.payload.data.status === 'unreported');
      assert.equal(unreported.length, 1);
      assert.equal(unreported[0].payload.agent_id, 'session-late');
      assert.equal(unreported[0].payload.parent_agent_id, undefined);
    } finally {
      dispose();
    }
  });

  await test('B bridge: ctx.on(session/event) binds real turns while heartbeat cadence remains driven by agent/status between turns', async () => {
    const panel = makePanelDouble();
    const { ctx, tools, listeners, emit, dispose } = makeContext();
    apply(ctx, { autoStart: false, startGraceMs: 10, autoIntervalMs: 60000, heartbeatIntervalMs: 20, tickMs: 5 });
    try {
      assert.equal((listeners.get('session/event') || []).length, 1, 'host bridge registers the real-turn listener');
      const agent = {
        id: 'session-turn-bridge', status: 'running',
        session: { header: { id: 'session-turn-bridge' } },
      };
      const session = { id: agent.id, header: agent.session.header };
      await emit('agent/status', { agent, status: 'running' });
      await flush();
      const tool = tools.get('agent_panel_publish');
      assert.ok(tool);

      await emit('session/event', session, { type: 'turn/start', seq: 1, time: Date.now(), data: { turn: 1 } });
      const first = await tool.execute({ text: '第一轮真实回合完成。', status: 'completed' }, { agent });
      assert.equal(first.ok, true);
      await emit('session/event', session, { type: 'turn/end', seq: 2, time: Date.now(), data: { turn: 1, reason: { kind: 'completed' } } });
      await flush();
      assert.ok(!panel.calls.some((c) => c.path === '/api/v1/publish' && c.payload.agent_id === agent.id
        && c.payload.data && c.payload.data.status === 'unreported'),
      'the first real turn is settled by its acknowledged completion');

      // No turn is active between turn/end and the next turn/start, but the
      // running Agent phase must keep heartbeating on the configured cadence.
      await new Promise((resolve) => setTimeout(resolve, 75));
      await flush();
      const running = panel.calls.filter((c) => c.path === '/api/v1/heartbeat'
        && c.payload.agent_id === agent.id && c.payload.state === 'running');
      assert.ok(running.length >= 2, `expected between-turn running heartbeats, saw ${running.length}`);

      await emit('session/event', session, { type: 'turn/start', seq: 3, time: Date.now(), data: { turn: 2 } });
      await emit('tools/result', { name: 'read', agent }, { isError: false });
      await emit('session/event', session, { type: 'turn/end', seq: 4, time: Date.now(), data: { turn: 2, reason: { kind: 'completed' } } });
      await flush();
      const unreported = panel.calls.filter((c) => c.path === '/api/v1/publish' && c.payload.agent_id === agent.id
        && c.payload.data && c.payload.data.status === 'unreported');
      assert.equal(unreported.length, 1, 'turn 2 is fresh: old explicitFinal is not inherited and its own tool count makes it substantive');
      await emit('agent/status', { agent, status: 'idle' });
      await flush();
    } finally {
      dispose();
    }
  });

  await test('C bridge: explicit publish shares per-Agent FIFO with unreported/auto; another Agent proceeds; tool awaits its own result', async () => {
    const panel = makePanelDouble();
    let releaseOld;
    const oldGate = new Promise((resolve) => { releaseOld = resolve; });
    panel.beforePublish = async (payload) => {
      if (payload.agent_id === 'session-queue-A' && payload.data && payload.data.status === 'unreported') await oldGate;
    };
    const { ctx, tools, emit, dispose } = makeContext();
    apply(ctx, { autoStart: false, startGraceMs: 60000, autoIntervalMs: 60000, heartbeatIntervalMs: 60000, tickMs: 60000 });
    try {
      const A = { id: 'session-queue-A', status: 'running', session: { header: { id: 'session-queue-A' } } };
      const B = { id: 'session-queue-B', status: 'running', session: { header: { id: 'session-queue-B' } } };
      await emit('agent/status', { agent: A, status: 'running' });
      await emit('agent/status', { agent: B, status: 'running' });
      await flush();
      const tool = tools.get('agent_panel_publish');
      const attemptedA = () => panel.calls.filter((c) => c.path === '/api/v1/publish' && c.payload.agent_id === A.id);

      // A1 ends substantively without a report. Its unreported request starts
      // but is held open by the network gate.
      await emit('tools/result', { name: 'read', agent: A }, { isError: false });
      await emit('agent/status', { agent: A, status: 'idle' });
      await flush();
      assert.deepEqual(attemptedA().map((c) => c.payload.data.status), ['unreported']);

      // A2 starts before A1's unreported is acknowledged and reports completed.
      await emit('agent/status', { agent: A, status: 'running' });
      await flush();
      let aSettled = false;
      const pendingA = tool.execute({ text: '新轮已正式完成。', status: 'completed' }, { agent: A })
        .then((result) => { aSettled = true; return result; });
      await flush();
      assert.equal(aSettled, false, 'the completed tool waits for its own queued request, not a resolved ack');
      assert.deepEqual(attemptedA().map((c) => c.payload.data.status), ['unreported'],
        'A2 completed cannot overtake A1 unreported in the same Agent FIFO');

      // B has an independent FIFO and can finish while A is blocked.
      const resultB = await tool.execute({ text: '另一个 Agent 独立完成。', status: 'completed' }, { agent: B });
      assert.equal(resultB.ok, true);
      const bCompleted = panel.calls.filter((c) => c.path === '/api/v1/publish'
        && c.payload.agent_id === B.id && c.payload.data && c.payload.data.status === 'completed');
      assert.equal(bCompleted.length, 1, 'different Agents publish in parallel');
      assert.equal(aSettled, false);
      assert.deepEqual(attemptedA().map((c) => c.payload.data.status), ['unreported']);

      releaseOld();
      const resultA = await pendingA;
      assert.equal(resultA.ok, true);
      assert.equal(resultA.explicitly_completed, true);
      assert.deepEqual(attemptedA().map((c) => c.payload.data.status), ['unreported', 'completed'],
        'old unreported is accepted before the newer completed, never after it');
      assert.ok(resultA.seq > resultB.seq, 'B was accepted while A remained queued');
      await emit('agent/status', { agent: A, status: 'idle' });
      await emit('agent/status', { agent: B, status: 'idle' });
      await flush();
    } finally {
      releaseOld();
      dispose();
    }
  });

  await test('H bridge: explicit publish rejects missing or mismatched agent_name and missing parent field by field', async () => {
    const panel = makePanelDouble();
    let mode = 'drop-name';
    panel.transformPublishEvent = (event) => {
      const copy = { ...event };
      if (mode === 'drop-name') delete copy.agent_name;
      if (mode === 'wrong-name') copy.agent_name = 'forged-name';
      if (mode === 'drop-parent') delete copy.parent_agent_id;
      return copy;
    };
    const { ctx, tools, emit, dispose } = makeContext();
    apply(ctx, { autoStart: false, startGraceMs: 60000, autoIntervalMs: 60000, heartbeatIntervalMs: 60000, tickMs: 60000 });
    try {
      const agent = { id: 'session-root', status: 'running', session: { header: { id: 'session-root' } } };
      await emit('agent/status', { agent, status: 'running' });
      await flush();
      const tool = tools.get('agent_panel_publish');
      const missingName = await tool.execute({ text: '测试名字回显。', status: 'completed' }, { agent });
      assert.equal(missingName.ok, false);
      assert.match(missingName.error, /agent_name/);
      mode = 'wrong-name';
      const wrongName = await tool.execute({ text: '测试名字回显。', status: 'completed' }, { agent });
      assert.equal(wrongName.ok, false);
      assert.match(wrongName.error, /agent_name/);
      const publishAttempts = panel.calls.filter((c) => c.path === '/api/v1/publish');
      assert.equal(publishAttempts.length, 2, 'both rejected echoes really reached the old/broken service');
      assert.ok(publishAttempts.every((c) => c.payload.agent_name === 'lead'));
      assert.ok(publishAttempts.every((c) => !('parent_agent_id' in c.payload)), 'root request omits parent');

      // Because neither completion was acknowledged, the substantive turn
      // must still produce an honest unreported fallback once echo is fixed.
      mode = 'echo-ok';
      await emit('tools/result', { name: 'read', agent }, { isError: false });
      await emit('agent/status', { agent, status: 'idle' });
      await flush();
      assert.equal(panel.calls.filter((c) => c.path === '/api/v1/publish' && c.payload.data
        && c.payload.data.status === 'unreported').length, 1);
    } finally {
      dispose();
    }

    const childPanel = makePanelDouble();
    childPanel.transformPublishEvent = (event) => {
      if (event.agent_id !== 'session-child') return event;
      const copy = { ...event };
      delete copy.parent_agent_id;
      return copy;
    };
    const childCtx = makeContext();
    apply(childCtx.ctx, { autoStart: false, startGraceMs: 60000, autoIntervalMs: 60000, heartbeatIntervalMs: 60000, tickMs: 60000 });
    try {
      const child = {
        id: 'session-child', status: 'running',
        session: { header: { id: 'session-child', origin: 'subagent', parentSession: 'session-root' } },
      };
      await childCtx.emit('agent/status', { agent: child, status: 'running' });
      await flush();
      const childTool = childCtx.tools.get('agent_panel_publish');
      const missingParent = await childTool.execute({ text: '子代理回显父级。', status: 'completed' }, { agent: child });
      assert.equal(missingParent.ok, false);
      assert.match(missingParent.error, /parent_agent_id/);
      assert.ok(childPanel.calls.some((c) => c.path === '/api/v1/publish' && c.payload.parent_agent_id === 'session-root'),
        'the failing request did carry its real parent; only the echo omitted it');
    } finally {
      childCtx.dispose();
    }
  });

  await test('H bridge: root parent null or omitted in heartbeat and publish echoes remains valid', async () => {
    const panel = makePanelDouble();
    panel.transformPublishEvent = (event) => ({ ...event, parent_agent_id: null });
    panel.transformHeartbeatBody = (body) => ({ ...body, parent_agent_id: null });
    const { ctx, tools, emit, dispose } = makeContext();
    apply(ctx, { autoStart: false, startGraceMs: 60000, autoIntervalMs: 60000, heartbeatIntervalMs: 60000, tickMs: 60000 });
    try {
      const agent = { id: 'session-root', status: 'running', session: { header: { id: 'session-root' } } };
      await emit('agent/status', { agent, status: 'running' });
      await flush();
      const hb = panel.calls.find((c) => c.path === '/api/v1/heartbeat' && c.payload.agent_id === 'session-root');
      assert.ok(hb);
      assert.ok(!('parent_agent_id' in hb.payload));
      const result = await tools.get('agent_panel_publish').execute({ text: '根代理完成。', status: 'completed' }, { agent });
      assert.equal(result.ok, true);
      assert.equal(result.explicitly_completed, true);
      assert.equal(result.agent_id, 'session-root');
      assert.equal(result.parent_agent_id, undefined);
      await emit('agent/status', { agent, status: 'idle' });
      await flush();
      assert.ok(!panel.calls.some((c) => c.path === '/api/v1/publish' && c.payload.data
        && c.payload.data.status === 'unreported'), 'root completion was acknowledged despite echoed null parent');
    } finally {
      dispose();
    }
  });

  await test('public mode tool hides extra modes unless the local switch is enabled', async () => {
    const oldSwitch = process.env.AGENT_PANEL_ENABLE_EXTRA_MODES;
    try {
      delete process.env.AGENT_PANEL_ENABLE_EXTRA_MODES;
      assert.deepEqual(availableModes(), ['debug', 'agent', 'concise']);
      let h = makeContext();
      apply(h.ctx, { autoStart: false });
      try {
        const tool = h.tools.get('agent_panel_mode');
        assert.deepEqual(tool.parameters.properties.mode.enum, ['debug', 'agent', 'concise']);
        assert.equal(/reasoning|game/i.test(tool.description), false);
        const rejected = await tool.execute({ action: 'request', mode: 'game' });
        assert.equal(rejected.ok, false);
      } finally {
        h.dispose();
      }

      process.env.AGENT_PANEL_ENABLE_EXTRA_MODES = '1';
      assert.deepEqual(availableModes(), ['debug', 'reasoning', 'agent', 'game', 'concise']);
      h = makeContext();
      apply(h.ctx, { autoStart: false });
      try {
        const tool = h.tools.get('agent_panel_mode');
        assert.deepEqual(tool.parameters.properties.mode.enum,
          ['debug', 'reasoning', 'agent', 'game', 'concise']);
      } finally {
        h.dispose();
      }
    } finally {
      if (oldSwitch === undefined) delete process.env.AGENT_PANEL_ENABLE_EXTRA_MODES;
      else process.env.AGENT_PANEL_ENABLE_EXTRA_MODES = oldSwitch;
    }
  });

  await test('non-loopback AGENT_PANEL_URL rejects authenticated tool requests before fetch', async () => {
    const panel = makePanelDouble();
    const { ctx, tools, dispose } = makeContext();
    process.env.AGENT_PANEL_URL = 'http://panel.invalid';
    apply(ctx, { autoStart: false });
    try {
      const agent = { id: 'session-root', status: 'running', session: { header: { id: 'session-root' } } };
      const result = await tools.get('agent_panel_publish').execute(
        { text: '不应发出凭据。', status: 'completed' }, { agent },
      );
      assert.equal(result.ok, false);
      assert.match(result.error, /AGENT_PANEL_URL/);
      assert.equal(panel.calls.length, 0, 'a non-loopback URL must not receive an authenticated request');
    } finally {
      process.env.AGENT_PANEL_URL = 'http://127.0.0.1:32178';
      dispose();
    }
  });

  await test('plugin keeps tools and watchdog when optional DSH services are unavailable or arrive late', async () => {
    assert.deepEqual(Array.from(pluginInject), ['tools'], 'only the tools service may be a hard dependency');
    const logFile = path.join(tempHome, 'plugin_watchdog.log');
    fs.writeFileSync(logFile, '');
    const disposers = [];
    const tools = new Map();
    const listeners = new Map();
    const pendingInjections = new Map();
    const ctx = {
      tools: { register: (definition) => { tools.set(definition.name, definition); return () => tools.delete(definition.name); } },
      effect(fn) { const d = fn(); if (typeof d === 'function') disposers.push(d); },
      on(event, listener) {
        const list = listeners.get(event) || [];
        list.push(listener);
        listeners.set(event, list);
        return () => { const i = list.indexOf(listener); if (i >= 0) list.splice(i, 1); };
      },
      get() { return undefined; },
      inject(names, callback) { pendingInjections.set(Array.from(names).join(','), callback); return {}; },
    };
    apply(ctx, { autoStart: false, startGraceMs: 60000, autoIntervalMs: 60000, heartbeatIntervalMs: 60000, tickMs: 60000 });
    try {
      assert.ok(tools.has('agent_panel_publish'));
      assert.ok(tools.has('agent_panel_mode'));
      assert.equal(typeof pendingInjections.get('skills'), 'function', 'missing skills service must be awaited, not fatal');
      assert.equal(typeof pendingInjections.get('systemPrompt'), 'function', 'missing systemPrompt service must be awaited, not fatal');
      let skillDefinition;
      const childEffects = [];
      pendingInjections.get('skills')({
        get: (name) => name === 'skills' ? { register: (definition) => { skillDefinition = definition; return () => {}; } } : undefined,
        effect(fn) { const d = fn(); if (typeof d === 'function') childEffects.push(d); },
      });
      assert.equal(skillDefinition?.name, 'agent-live-panel');
      let promptDefinition;
      pendingInjections.get('systemPrompt')({
        get: (name) => name === 'systemPrompt' ? { section: (definition) => { promptDefinition = definition; return () => {}; } } : undefined,
        effect(fn) { const d = fn(); if (typeof d === 'function') childEffects.push(d); },
      });
      assert.equal(promptDefinition?.name, 'dsh-agent-panel-public-reporting');
      assert.equal(promptDefinition?.order, 800);

      const changedShape = {};
      Object.defineProperty(changedShape, 'agent', { get() { throw new Error('changed event shape'); } });
      assert.doesNotThrow(() => {
        for (const listener of listeners.get('agent/status') || []) listener(changedShape);
      }, 'an event-shape regression must not propagate into DSH dispatch');
      const log = fs.readFileSync(logFile, 'utf8');
      assert.match(log, /\[watchdog\] listener_error agent\/status changed event shape/);
      for (const cleanup of childEffects) { try { cleanup(); } catch {} }
    } finally {
      for (const cleanup of disposers) { try { cleanup(); } catch {} }
    }
  });

  await test('a failing tool registration is logged without dropping the other tool', async () => {
    const logFile = path.join(tempHome, 'plugin_watchdog.log');
    fs.writeFileSync(logFile, '');
    const disposers = [];
    const tools = new Map();
    const ctx = {
      skills: { register: () => () => {} },
      systemPrompt: { section: () => () => {} },
      effect(fn) { const d = fn(); if (typeof d === 'function') disposers.push(d); },
      on: () => () => {},
      get() { return undefined; },
      tools: {
        register(definition) {
          if (definition.name === 'agent_panel_publish') throw new Error('schema changed');
          tools.set(definition.name, definition);
          return () => tools.delete(definition.name);
        },
      },
    };
    assert.doesNotThrow(() => {
      apply(ctx, { autoStart: false, startGraceMs: 60000, autoIntervalMs: 60000, heartbeatIntervalMs: 60000, tickMs: 60000 });
    });
    try {
      assert.equal(tools.has('agent_panel_publish'), false);
      assert.ok(tools.has('agent_panel_mode'));
      const log = fs.readFileSync(logFile, 'utf8');
      assert.match(log, /\[compat\] tool_register_failed agent_panel_publish schema changed/);
    } finally {
      for (const cleanup of disposers) { try { cleanup(); } catch {} }
    }
  });
} finally {
  globalThis.fetch = realFetch;
  if (envBackup.url === undefined) delete process.env.AGENT_PANEL_URL; else process.env.AGENT_PANEL_URL = envBackup.url;
  if (envBackup.home === undefined) delete process.env.AGENT_PANEL_HOME; else process.env.AGENT_PANEL_HOME = envBackup.home;
  try { fs.rmSync(tempHome, { recursive: true, force: true }); } catch {}
}

console.log(`WATCHDOG TESTS PASS (${passed})`);
