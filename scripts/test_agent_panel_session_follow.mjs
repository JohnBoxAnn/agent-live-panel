// Host/Client bridge tests for following DSH's main-view Session and titles.
// No live DSH page or panel service is touched.
import assert from 'node:assert/strict';
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import vm from 'node:vm';
import { Readable } from 'node:stream';
import { fileURLToPath } from 'node:url';
import {
  SESSION_CONTEXT_PATH, installSessionContextRoute, normalizeSessionContextPayload,
} from '../plugins/dsh-agent-panel-bundle/index.js';

const ROOT = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '..');
const PACKAGE_DIR = path.join(ROOT, 'plugins/dsh-agent-panel-bundle');
const CLIENT_SOURCE = fs.readFileSync(path.join(PACKAGE_DIR, 'client.js'), 'utf8');
const PACKAGE_NAME = JSON.parse(fs.readFileSync(path.join(PACKAGE_DIR, 'package.json'), 'utf8')).name;
const PACKAGE_MANIFEST = JSON.parse(fs.readFileSync(path.join(PACKAGE_DIR, 'package.json'), 'utf8'));
const PATCH_SOURCE = fs.readFileSync(path.join(PACKAGE_DIR, 'cordis.patch.yml'), 'utf8');
assert.equal(PATCH_SOURCE.includes(`name: '${PACKAGE_NAME}'`), true, 'bundle patch must reference the package by its npm name');
assert.equal(PACKAGE_MANIFEST.files.includes('agent-live-panel.exe'), true, 'the packaged EXE must be published');
assert.equal(PACKAGE_MANIFEST.files.includes('agent-live-panel.exe.sha256'), true, 'the EXE checksum must be published');
assert.equal(PACKAGE_MANIFEST.files.includes('README.en.md'), true, 'the English README must be published');
assert.equal(PACKAGE_MANIFEST.files.includes('THIRD_PARTY_NOTICES.md'), true, 'third-party notices must be published');
assert.equal(PACKAGE_MANIFEST.files.includes('licenses'), true, 'third-party license texts must be published');
assert.equal(PACKAGE_MANIFEST.engines?.dsh, '>=0.3.0-rc.5',
  'the DSH requirement must keep only a lower bound so future DSH releases are not blocked by metadata');
assert.equal(PACKAGE_MANIFEST.peerDependencies, undefined,
  'no DSH peer requirement may reintroduce a gate once engines.dsh is intentionally open-ended');
let passed = 0;
async function test(name, fn) { await fn(); passed += 1; console.log('ok', name); }
const flush = async () => { for (let i = 0; i < 5; i++) await new Promise((r) => setTimeout(r, 0)); };

function loadClient(fetchImpl) {
  const intervals = new Map();
  let nextTimer = 1;
  let registered;
  const sandbox = {
    fetch: (...args) => fetchImpl(...args),
    window: {
      __ModuleLoader__: { load(spec) { registered = spec; } },
      setInterval(fn, ms) { const id = nextTimer++; intervals.set(id, fn); return id; },
      clearInterval(id) { intervals.delete(id); },
    },
  };
  vm.runInNewContext(CLIENT_SOURCE, sandbox, { filename: 'dsh-agent-panel/client.js' });
  assert.equal(registered.id, PACKAGE_NAME);
  const plugin = registered.factory();
  assert.equal(Array.from(plugin.inject).join(','), 'sessions');
  return { plugin, intervals };
}

function clientContext(initial) {
  let state = initial;
  const listeners = new Set();
  const cleanups = [];
  return {
    ctx: {
      sessions: {
        list: {
          getSnapshot: () => state,
          subscribe(listener) { listeners.add(listener); return () => listeners.delete(listener); },
        },
      },
      effect(fn) { const cleanup = fn(); if (typeof cleanup === 'function') cleanups.push(cleanup); },
    },
    setState(next) { state = next; for (const listener of [...listeners]) listener(); },
    listeners, cleanups,
  };
}

function clientState(currentId) {
  return {
    ids: ['root-A', 'root-B', 'child-C'],
    phase: 'ready',
    byId: {
      'root-A': {
        id: 'root-A', title: '修复登录重试', displayTitle: '修复登录重试', blank: false,
        origin: undefined, parentId: undefined, updatedAt: 300, retainedBy: { mainView: currentId === 'root-A' ? 1 : 0 },
      },
      'root-B': {
        id: 'root-B', title: undefined, displayTitle: 'AgentPanel', blank: false,
        origin: undefined, parentId: undefined, updatedAt: 200, retainedBy: { mainView: currentId === 'root-B' ? 1 : 0 },
      },
      'child-C': {
        id: 'child-C', title: null, displayTitle: 'child-C', blank: false,
        origin: 'subagent', parentId: 'root-A', updatedAt: 100, retainedBy: { mainView: 0 },
      },
      'blank-D': {
        id: 'blank-D', title: null, displayTitle: 'blank-D', blank: true,
        origin: undefined, parentId: undefined, updatedAt: 50, retainedBy: { mainView: 0 },
      },
    },
  };
}

await test('host normalization keeps real Session ids/titles and strips unrelated payload', () => {
  const payload = normalizeSessionContextPayload({
    current_agent_id: 'root-A', view_ready: true, injected: 'ignored',
    sessions: [
      { agent_id: 'root-A', title: '  修复\n登录重试  ', fallback_title: 'AgentPanel', evil: true },
      { agent_id: 'child-A', title: '子代理任务', parent_agent_id: 'root-A' },
      { agent_id: 'bad id', title: 'drop' },
      { agent_id: 'root-A', title: 'duplicate is dropped' },
      { agent_id: 'self-parent', parent_agent_id: 'self-parent' },
    ],
  });
  assert.equal(payload.current_agent_id, 'root-A');
  assert.equal(payload.view_ready, true);
  assert.equal(payload.sessions.length, 3);
  assert.deepEqual(payload.sessions[0], { agent_id: 'root-A', title: '修复 登录重试', fallback_title: 'AgentPanel' });
  assert.equal(payload.sessions[1].parent_agent_id, 'root-A');
  assert.equal(Object.hasOwn(payload.sessions[2], 'parent_agent_id'), false, 'invalid/self parent is omitted');
  assert.equal(payload.sessions[0].evil, undefined);
  assert.throws(() => normalizeSessionContextPayload('not-object'), /session context must be/);
  const many = Array.from({ length: 260 }, (_, i) => ({ agent_id: `row-${i}`, title: `T${i}` }));
  const capped = normalizeSessionContextPayload({ current_agent_id: 'row-259', sessions: many });
  assert.equal(capped.sessions.length, 200);
  assert.equal(capped.sessions[0].agent_id, 'row-259', 'current Session is retained even when outside the first rows');
});

await test('client posts the main-view Session, real titles, human fallbacks and subagent parent', async () => {
  const calls = [];
  const { plugin, intervals } = loadClient(async (url, init) => {
    calls.push({ url, body: JSON.parse(init.body), init });
    return { ok: true };
  });
  const { ctx } = clientContext(clientState('root-A'));
  plugin.apply(ctx);
  await flush();
  assert.equal(calls.length, 1);
  assert.equal(calls[0].url, '/agent-panel/session-context');
  assert.equal(calls[0].init.method, 'POST');
  assert.equal(calls[0].init.credentials, 'same-origin');
  const first = calls[0].body;
  assert.equal(first.current_agent_id, 'root-A');
  const byId = Object.fromEntries(first.sessions.map((row) => [row.agent_id, row]));
  assert.equal(byId['root-A'].title, '修复登录重试');
  assert.equal(byId['root-B'].title, null);
  assert.equal(byId['root-B'].fallback_title, 'AgentPanel');
  assert.equal(byId['blank-D'].fallback_title, '新会话');
  assert.equal(byId['child-C'].parent_agent_id, 'root-A');
  assert.equal(byId['child-C'].fallback_title, null);
  assert.equal(first.sessions[0].agent_id, 'root-A', 'current row is ordered first');
  assert.equal(intervals.size, 1);
});

await test('client keeps syncing other Sessions when no main view is selected', async () => {
  const calls = [];
  const { plugin, intervals } = loadClient(async (_url, init) => {
    calls.push(JSON.parse(init.body));
    return { ok: true };
  });
  const { ctx, setState } = clientContext(clientState(null));
  plugin.apply(ctx);
  await flush();
  assert.equal(calls.length, 1);
  assert.equal(calls[0].current_agent_id, null);
  assert.equal(calls[0].view_ready, true);
  assert.deepEqual(calls[0].sessions.map((row) => row.agent_id),
    ['root-A', 'root-B', 'child-C', 'blank-D'],
    'all Sessions stay present when there is no main-view selection');
  const renamed = clientState(null);
  renamed.byId['root-B'].title = '重命名后的会话';
  setState(renamed);
  await flush();
  assert.equal(calls.length, 2, 'a title change still triggers a sync without a selected Session');
  assert.equal(calls[1].sessions.find((row) => row.agent_id === 'root-B').title, '重命名后的会话');
  assert.equal(intervals.size, 1);
});

await test('client de-duplicates polls, retries a failed POST, and follows a Session switch', async () => {
  let calls = 0;
  let succeed = false;
  const bodies = [];
  const { plugin, intervals } = loadClient(async (_url, init) => {
    calls += 1;
    bodies.push(JSON.parse(init.body));
    return { ok: succeed };
  });
  const { ctx, setState } = clientContext(clientState('root-A'));
  plugin.apply(ctx);
  await flush();
  assert.equal(calls, 1);
  const tick = [...intervals.values()][0];
  tick();
  await flush();
  assert.equal(calls, 2, 'non-OK response is retried, never cached as sent');
  succeed = true;
  tick();
  await flush();
  assert.equal(calls, 3);
  tick();
  await flush();
  assert.equal(calls, 3, 'successful unchanged polls are de-duplicated');
  setState(clientState('root-B'));
  await flush();
  assert.equal(calls, 4);
  assert.equal(bodies.at(-1).current_agent_id, 'root-B');
  assert.equal(bodies.at(-1).view_ready, true);
  setState({ ids: [], byId: {}, phase: 'pending' });
  await flush();
  assert.equal(calls, 4, 'an empty pending list is initialization, not a cleared selection');
  setState({ ids: [], byId: {}, phase: 'ready' });
  await flush();
  assert.equal(calls, 5);
  assert.deepEqual(bodies.at(-1), { current_agent_id: null, sessions: [], view_ready: true });
});

await test('client keeps large CJK Session lists under the Host request-byte limit', async () => {
  const rawBodies = [];
  const { plugin } = loadClient(async (_url, init) => {
    rawBodies.push(init.body);
    return { ok: true };
  });
  const byId = {};
  const ids = [];
  for (let i = 0; i < 200; i += 1) {
    const id = `bulk-${String(i).padStart(3, '0')}`;
    const title = '长标题示例'.repeat(24).slice(0, 120);
    byId[id] = {
      id, title, displayTitle: title, blank: false, origin: undefined, parentId: undefined,
      updatedAt: i, retainedBy: { mainView: i === 199 ? 1 : 0 },
    };
    ids.push(id);
  }
  const { ctx } = clientContext({ ids, byId, phase: 'ready' });
  plugin.apply(ctx);
  await flush();
  assert.equal(rawBodies.length, 1, 'the payload must fit and be sent once');
  assert.ok(Buffer.byteLength(rawBodies[0], 'utf8') <= 120_000);
  const payload = JSON.parse(rawBodies[0]);
  assert.equal(payload.current_agent_id, 'bulk-199');
  assert.equal(payload.sessions[0].agent_id, 'bulk-199', 'the current Session is retained first');
  assert.ok(payload.sessions.length > 1 && payload.sessions.length < 200);
  assert.equal(new Set(payload.sessions.map((row) => row.agent_id)).size, payload.sessions.length);
});

await test('client teardown clears its interval and subscription and stops posting', async () => {
  let calls = 0;
  const { plugin, intervals } = loadClient(async () => { calls += 1; return { ok: true }; });
  const { ctx, listeners, cleanups, setState } = clientContext(clientState('root-A'));
  plugin.apply(ctx);
  await flush();
  assert.equal(calls, 1);
  for (const cleanup of cleanups) cleanup();
  assert.equal(intervals.size, 0);
  assert.equal(listeners.size, 0);
  setState(clientState('root-B'));
  await flush();
  assert.equal(calls, 1);
});

await test('host route is registered behind DSH auth and forwards normalized metadata', async () => {
  const tmp = fs.mkdtempSync(path.join(os.tmpdir(), 'agent-panel-bridge-'));
  const oldHome = process.env.AGENT_PANEL_HOME;
  const oldUrl = process.env.AGENT_PANEL_URL;
  const oldFetch = globalThis.fetch;
  process.env.AGENT_PANEL_HOME = tmp;
  process.env.AGENT_PANEL_URL = 'http://127.0.0.1:32178';
  fs.writeFileSync(path.join(tmp, 'write_token.txt'), 'test-token-0123456789abcdef\n');
  const forwarded = [];
  const captured = [];
  globalThis.fetch = async (url, init) => {
    forwarded.push({ url, init, body: JSON.parse(init.body) });
    return { ok: true, json: async () => ({ ok: true, current_agent_id: 'root-A', revision: 4 }) };
  };
  try {
    let route;
    const cleanups = [];
    const ctx = {
      get(name) {
        if (name !== 'webServer') return undefined;
        return { register(descriptor) { route = descriptor; return () => { captured.push('disposed'); }; } };
      },
      effect(fn) { const cleanup = fn(); if (typeof cleanup === 'function') cleanups.push(cleanup); },
    };
    installSessionContextRoute(ctx);
    assert.equal(route.path, SESSION_CONTEXT_PATH);
    assert.equal(route.kind, 'exact');
    assert.equal(route.auth, 'required');
    const req = Readable.from([Buffer.from(JSON.stringify({
      current_agent_id: 'root-A', sessions: [{ agent_id: 'root-A', title: '修复登录重试' }], extra: 1,
    }))]);
    req.method = 'POST';
    const res = { statusCode: 0, headers: {}, setHeader(name, value) { this.headers[name] = value; },
                  end(body) { this.body = body; } };
    await route.handler(req, res);
    assert.equal(res.statusCode, 200);
    assert.deepEqual(JSON.parse(res.body), { ok: true, current_agent_id: 'root-A', revision: 4 });
    assert.equal(forwarded.length, 1);
    assert.equal(forwarded[0].url, 'http://127.0.0.1:32178/api/v1/session-context');
    assert.equal(forwarded[0].init.headers.authorization, 'Bearer test-token-0123456789abcdef');
    assert.equal(forwarded[0].body.extra, undefined);
    assert.equal(forwarded[0].body.current_agent_id, 'root-A');
    assert.equal(forwarded[0].body.sessions[0].title, '修复登录重试');
    for (const cleanup of cleanups) cleanup();
    assert.deepEqual(captured, ['disposed']);
  } finally {
    globalThis.fetch = oldFetch;
    if (oldHome === undefined) delete process.env.AGENT_PANEL_HOME; else process.env.AGENT_PANEL_HOME = oldHome;
    if (oldUrl === undefined) delete process.env.AGENT_PANEL_URL; else process.env.AGENT_PANEL_URL = oldUrl;
    fs.rmSync(tmp, { recursive: true, force: true });
  }
});

await test('host route rejects non-POST and malformed session metadata before forwarding', async () => {
  const tmp = fs.mkdtempSync(path.join(os.tmpdir(), 'agent-panel-bridge-'));
  const oldHome = process.env.AGENT_PANEL_HOME;
  process.env.AGENT_PANEL_HOME = tmp;
  fs.writeFileSync(path.join(tmp, 'write_token.txt'), 'test-token-0123456789abcdef\n');
  try {
    let route;
    const ctx = {
      get(name) { return name === 'webServer' ? { register(d) { route = d; return () => {}; } } : undefined; },
      effect() {},
    };
    installSessionContextRoute(ctx);
    const getReq = Readable.from([]); getReq.method = 'GET';
    const getRes = { statusCode: 0, headers: {}, setHeader(name, value) { this.headers[name] = value; }, end() {} };
    await route.handler(getReq, getRes);
    assert.equal(getRes.statusCode, 405);
    assert.equal(getRes.headers.allow, 'POST');
    const badReq = Readable.from([Buffer.from('{bad')]); badReq.method = 'POST';
    const badRes = { statusCode: 0, setHeader() {}, end(body) { this.body = body; } };
    await route.handler(badReq, badRes);
    assert.equal(badRes.statusCode, 400);
    assert.match(badRes.body, /invalid session context/);
  } finally {
    if (oldHome === undefined) delete process.env.AGENT_PANEL_HOME; else process.env.AGENT_PANEL_HOME = oldHome;
    fs.rmSync(tmp, { recursive: true, force: true });
  }
});

await test('host waits for webServer when it is not yet available at plugin load', async () => {
  let pendingInstall;
  let route;
  let disposed = 0;
  const ctx = {
    get() { return undefined; },
    inject(names, callback) {
      assert.equal(Array.from(names).join(','), 'webServer');
      pendingInstall = callback;
    },
    effect() {},
  };
  installSessionContextRoute(ctx);
  assert.equal(route, undefined, 'nothing is registered before webServer exists');
  assert.equal(typeof pendingInstall, 'function');
  pendingInstall({
    get(name) {
      return name === 'webServer'
        ? { register(descriptor) { route = descriptor; return () => { disposed += 1; }; } }
        : undefined;
    },
    effect(fn) { const cleanup = fn(); if (typeof cleanup === 'function') cleanup(); },
  });
  assert.equal(route.path, SESSION_CONTEXT_PATH);
  assert.equal(route.auth, 'required');
  assert.equal(disposed, 1, 'the delayed route still belongs to the plugin lifecycle');
});

console.log(`\n${passed} session-follow tests passed.`);
