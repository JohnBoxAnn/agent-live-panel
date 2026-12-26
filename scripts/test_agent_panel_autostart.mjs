// Load-time-only autostart tests for the DSH Agent Live Panel bridge.
// No real Panel process is started here; the final test injects a harmless
// failing launcher and checks that apply() still returns with tools working.
import assert from 'node:assert/strict';
import fs from 'node:fs';
import net from 'node:net';
import os from 'node:os';
import path from 'node:path';
import {
  autoStartPanel, isLoopbackPanelUrl, panelHealthy, resolvePanelExecutable,
} from '../plugins/dsh-agent-panel-bundle/autostart.js';
import { apply } from '../plugins/dsh-agent-panel-bundle/index.js';

let passed = 0;
async function test(name, fn) {
  await fn();
  passed += 1;
  console.log('ok', name);
}

const temp = fs.mkdtempSync(path.join(os.tmpdir(), 'agent-panel-autostart-test-'));
const fakeExe = path.join(temp, 'fake-panel.exe');
fs.writeFileSync(fakeExe, 'stub');
const fakeEnv = { AGENT_PANEL_EXE: fakeExe };

function fakeChild(options = {}) {
  const listeners = new Map();
  return {
    pid: 4321,
    unrefed: false,
    on(event, listener) {
      const list = listeners.get(event) || [];
      list.push(listener);
      listeners.set(event, list);
      return this;
    },
    unref() { this.unrefed = true; },
    emit(event, ...args) {
      for (const listener of [...(listeners.get(event) || [])]) listener(...args);
    },
    options,
  };
}

try {
  await test('loopback validation accepts only local HTTP panel endpoints', () => {
    assert.equal(isLoopbackPanelUrl('http://127.0.0.1:32178'), true);
    assert.equal(isLoopbackPanelUrl('http://localhost:32178/'), true);
    assert.equal(isLoopbackPanelUrl('http://127.0.0.1:32178/'), true);
    assert.equal(isLoopbackPanelUrl('https://127.0.0.1:32178'), false);
    assert.equal(isLoopbackPanelUrl('http://192.168.1.5:32178'), false);
    assert.equal(isLoopbackPanelUrl('http://panel.invalid'), false);
    assert.equal(isLoopbackPanelUrl('http://127.0.0.1:32178/path'), false);
    assert.equal(isLoopbackPanelUrl('http://user:pass@127.0.0.1:32178'), false);
    assert.equal(isLoopbackPanelUrl('http://127.0.0.1:32178/?x=1'), false);
    assert.equal(isLoopbackPanelUrl(''), false);
    assert.equal(isLoopbackPanelUrl('not a url'), false);
  });

  await test('executable resolution is cwd-independent and env override wins', () => {
    const root = fs.mkdtempSync(path.join(temp, 'resolve-'));
    const bundle = path.join(root, 'checkout', 'plugins', 'dsh-agent-panel-bundle');
    const dist = path.join(root, 'checkout', 'dist');
    const defaultExe = path.join(dist, 'agent-live-panel.exe');
    const override = path.join(root, 'override', 'panel.exe');
    fs.mkdirSync(bundle, { recursive: true });
    fs.mkdirSync(dist, { recursive: true });
    fs.mkdirSync(path.dirname(override), { recursive: true });
    fs.writeFileSync(defaultExe, 'stub');
    fs.writeFileSync(override, 'stub');
    const foundDefault = resolvePanelExecutable({ bundleDir: bundle, env: {} });
    assert.equal(foundDefault.exe, defaultExe);
    const foundOverride = resolvePanelExecutable({
      bundleDir: bundle, env: { AGENT_PANEL_EXE: override },
    });
    assert.equal(foundOverride.exe, override);
    assert.equal(foundOverride.checked[0], override);
    const missing = resolvePanelExecutable({
      bundleDir: path.join(root, 'missing-plugin'), env: {},
    });
    assert.equal(missing.exe, null);
    assert.ok(missing.checked.length >= 2);

    const installedRoot = fs.mkdtempSync(path.join(temp, 'installed-'));
    const installedBundle = path.join(installedRoot, 'node_modules', '@dealcard', 'dsh-agent-panel');
    fs.mkdirSync(installedBundle, { recursive: true });
    const bundledExe = path.join(installedBundle, 'agent-live-panel.exe');
    fs.writeFileSync(bundledExe, 'stub');
    const decoyDir = path.join(installedRoot, 'node_modules', 'dist');
    fs.mkdirSync(decoyDir, { recursive: true });
    fs.writeFileSync(path.join(decoyDir, 'agent-live-panel.exe'), 'decoy');
    const foundBundled = resolvePanelExecutable({ bundleDir: installedBundle, env: {} });
    assert.equal(foundBundled.exe, bundledExe);
  });

  await test('load hook spawns the packaged start command once and waits asynchronously for health', async () => {
    const calls = [];
    const logs = [];
    const child = fakeChild();
    let fetchCalls = 0;
    const url = 'http://127.0.0.1:32178';
    const result = await autoStartPanel({
      url,
      env: fakeEnv,
      spawnImpl(exe, args, options) {
        calls.push({ exe, args, options });
        return child;
      },
      fetchImpl: async (healthUrl, options) => {
        fetchCalls += 1;
        assert.equal(healthUrl, url + '/health');
        assert.equal(options.method, 'GET');
        if (fetchCalls < 3) throw new Error('service is still starting');
        return { ok: true, json: async () => ({ status: 'ok', service: 'agent-live-panel' }) };
      },
      log: (line) => logs.push(line),
      waitMs: 1000,
      pollMs: 5,
    });
    assert.equal(result.started, true);
    assert.equal(result.ready, true);
    assert.equal(result.exe, fakeExe);
    assert.equal(calls.length, 1, 'startup must invoke the launcher exactly once');
    assert.equal(calls[0].exe, fakeExe);
    assert.deepEqual(calls[0].args, ['--url', url, 'start']);
    assert.equal(calls[0].options.detached, true);
    assert.equal(calls[0].options.stdio, 'ignore');
    assert.equal(calls[0].options.windowsHide, true);
    assert.equal(calls[0].options.cwd, path.dirname(fakeExe));
    assert.equal(calls[0].options.env, fakeEnv);
    assert.equal(child.unrefed, true);
    assert.equal(fetchCalls, 3);
    assert.ok(logs.some((line) => line.includes('[autostart] requested')));
    assert.ok(logs.some((line) => line.includes('[autostart] ready')));
    assert.ok(!logs.some((line) => line.includes('spawn_failed') || line.includes('health_timeout')));
  });

  await test('non-loopback AGENT_PANEL_URL is skipped without spawn or fetch', async () => {
    let spawnCalls = 0;
    let fetchCalls = 0;
    const logs = [];
    const result = await autoStartPanel({
      url: 'http://panel.invalid',
      env: fakeEnv,
      spawnImpl: () => { spawnCalls += 1; },
      fetchImpl: async () => { fetchCalls += 1; },
      log: (line) => logs.push(line),
      waitMs: 10,
      pollMs: 1,
    });
    assert.equal(result.skipped, 'non_loopback');
    assert.equal(result.started, false);
    assert.equal(spawnCalls, 0);
    assert.equal(fetchCalls, 0);
    assert.ok(logs.some((line) => line.includes('skipped non_loopback')));
  });

  await test('missing executable is contained and logged without spawn', async () => {
    const emptyRoot = fs.mkdtempSync(path.join(temp, 'missing-'));
    const bundle = path.join(emptyRoot, 'plugins', 'dsh-agent-panel-bundle');
    fs.mkdirSync(bundle, { recursive: true });
    const logs = [];
    let spawnCalls = 0;
    const result = await autoStartPanel({
      url: 'http://127.0.0.1:32178',
      env: {},
      bundleDir: bundle,
      spawnImpl: () => { spawnCalls += 1; },
      fetchImpl: async () => { throw new Error('must not fetch'); },
      log: (line) => logs.push(line),
      waitMs: 10,
      pollMs: 1,
    });
    assert.equal(result.error, 'missing_exe');
    assert.equal(result.started, false);
    assert.equal(spawnCalls, 0);
    assert.equal(logs.some((line) => line.includes('missing_exe checked=')), true);
  });

  await test('synchronous spawn error is returned, never thrown or polled', async () => {
    const logs = [];
    let fetchCalls = 0;
    const result = await autoStartPanel({
      url: 'http://127.0.0.1:32178',
      env: fakeEnv,
      spawnImpl: () => { throw new Error('EACCES') },
      fetchImpl: async () => { fetchCalls += 1; throw new Error('must not fetch'); },
      log: (line) => logs.push(line),
      waitMs: 1000,
      pollMs: 5,
    });
    assert.equal(result.error, 'spawn_failed');
    assert.equal(result.started, false);
    assert.equal(fetchCalls, 0);
    assert.ok(logs.some((line) => line.includes('spawn_failed') && line.includes('EACCES')));
  });

  await test('asynchronous child error stops polling without an unhandled rejection', async () => {
    const child = fakeChild();
    const logs = [];
    let fetchCalls = 0;
    const result = await autoStartPanel({
      url: 'http://127.0.0.1:32178',
      env: fakeEnv,
      spawnImpl: () => {
        const handle = child;
        queueMicrotask(() => handle.emit('error', new Error('ENOENT')));
        return handle;
      },
      fetchImpl: async () => { fetchCalls += 1; throw new Error('not up'); },
      log: (line) => logs.push(line),
      waitMs: 5000,
      pollMs: 5,
    });
    assert.equal(result.error, 'spawn_failed');
    assert.equal(result.started, false);
    assert.ok(fetchCalls <= 1);
    assert.ok(logs.some((line) => line.includes('child_error') && line.includes('ENOENT')));
    assert.ok(logs.some((line) => line.includes('launcher_exit')) === false);
  });

  await test('health timeout resolves normally after one spawn and leaves no retry', async () => {
    let spawnCalls = 0;
    let fetchCalls = 0;
    const logs = [];
    const startedAt = Date.now();
    const result = await autoStartPanel({
      url: 'http://127.0.0.1:32178',
      env: fakeEnv,
      spawnImpl: () => { spawnCalls += 1; return fakeChild(); },
      fetchImpl: async () => { fetchCalls += 1; throw new Error('connection refused'); },
      log: (line) => logs.push(line),
      waitMs: 25,
      pollMs: 5,
    });
    assert.equal(result.error, 'health_timeout');
    assert.equal(result.started, true);
    assert.equal(result.ready, false);
    assert.equal(spawnCalls, 1);
    assert.ok(fetchCalls >= 1);
    assert.ok(Date.now() - startedAt < 2000, 'health wait must not block the caller');
    assert.ok(logs.some((line) => line.includes('health_timeout')));
  });

  await test('panelHealthy accepts only the real Agent Live Panel health payload', async () => {
    const good = await panelHealthy('http://127.0.0.1:32178', async () => ({
      ok: true, json: async () => ({ status: 'ok', service: 'agent-live-panel' }),
    }));
    assert.equal(good.service, 'agent-live-panel');
    assert.equal(await panelHealthy('http://127.0.0.1:32178', async () => ({
      ok: true, json: async () => ({ status: 'ok', service: 'some-other-service' }),
    })), null);
    assert.equal(await panelHealthy('http://127.0.0.1:32178', async () => ({
      ok: false, json: async () => ({ status: 'ok', service: 'agent-live-panel' }),
    })), null);
    assert.equal(await panelHealthy('http://127.0.0.1:32178', async () => {
      throw new Error('connection refused');
    }), null);
  });

  // final integration test: plugin activation must return even when no service exists
  await test('apply stays non-blocking and keeps tools available with an unavailable service', async () => {
    const old = {
      url: process.env.AGENT_PANEL_URL,
      exe: process.env.AGENT_PANEL_EXE,
      home: process.env.AGENT_PANEL_HOME,
    };
    const home = fs.mkdtempSync(path.join(temp, 'plugin-home-'));
    const port = await new Promise((resolve, reject) => {
      const server = net.createServer();
      server.once('error', reject);
      server.listen(0, '127.0.0.1', () => {
        const picked = server.address().port;
        server.close(() => resolve(picked));
      });
    });
    process.env.AGENT_PANEL_URL = `http://127.0.0.1:${port}`;
    process.env.AGENT_PANEL_HOME = home;
    // The Node binary is a harmless launcher stand-in: it exits immediately on
    // the unsupported --url option. It is not a real Panel process.
    process.env.AGENT_PANEL_EXE = process.execPath;
    const disposers = [];
    const tools = new Map();
    const ctx = {
      skills: { register: () => () => {} },
      systemPrompt: { section: () => () => {} },
      effect: (fn) => { const d = fn(); if (typeof d === 'function') disposers.push(d); },
      on: () => () => {},
      tools: { register: (definition) => { tools.set(definition.name, definition); return () => tools.delete(definition.name); } },
      get: () => undefined,
    };
    try {
      const before = Date.now();
      apply(ctx, {
        autoStartWaitMs: 40, autoStartPollMs: 5,
        startGraceMs: 60000, autoIntervalMs: 60000, heartbeatIntervalMs: 60000, tickMs: 60000,
      });
      const applyElapsed = Date.now() - before;
      assert.ok(applyElapsed < 1000, 'apply must not await the 40ms health wait');
      assert.ok(tools.has('agent_panel_publish'));
      assert.ok(tools.has('agent_panel_mode'));
      await new Promise((resolve) => setTimeout(resolve, 500));
      const log = fs.readFileSync(path.join(home, 'plugin_watchdog.log'), 'utf8');
      assert.ok(log.includes('[autostart] requested'));
      assert.ok(log.includes('launcher_exit'));
      assert.ok(log.includes('[autostart] health_timeout'));
      const result = await tools.get('agent_panel_publish').execute(
        { text: 'service down must not throw', status: 'in_progress' },
        { agent: { id: 'session-autostart-test', status: 'running', session: { header: { id: 'session-autostart-test' } } } },
      );
      assert.equal(result.ok, false);
      assert.match(result.error, /service unavailable/);
    } finally {
      for (const d of disposers) { try { d(); } catch {} }
      for (const [key, value] of Object.entries(old)) {
        if (value === undefined) delete process.env[key];
        else process.env[key] = value;
      }
    }
  });
} finally {
  fs.rmSync(temp, { recursive: true, force: true });
}

console.log(`AUTOSTART TESTS PASS (${passed})`);
