/**
 * Load-time only auto-start for the independent Agent Live Panel.
 *
 * DSH loads this Host plugin once when its profile starts (or when the plugin
 * is recomposed). At that moment we invoke the packaged EXE's idempotent
 * `start` command once and wait for /health. Publish calls, heartbeats and the
 * watchdog never call this module again while DSH stays open.
 */
import fs from 'node:fs';
import path from 'node:path';
import { spawn as nodeSpawn } from 'node:child_process';
import { fileURLToPath } from 'node:url';

export const AUTOSTART_WAIT_MS = 30_000;
export const AUTOSTART_POLL_MS = 250;
const BUNDLE_DIR = path.dirname(fileURLToPath(import.meta.url));

/** The service is loopback-only; do not launch a local process for a remote URL. */
export function isLoopbackPanelUrl(value) {
  try {
    const url = new URL(String(value || ''));
    return url.protocol === 'http:'
      && (url.hostname === '127.0.0.1' || url.hostname === 'localhost')
      && !url.username && !url.password
      && (url.pathname === '/' || url.pathname === '')
      && !url.search && !url.hash;
  } catch {
    return false;
  }
}

/**
 * Find the packaged executable without depending on the caller's cwd.
 * AGENT_PANEL_EXE overrides the default repository-relative location.
 */
export function resolvePanelExecutable({ env = process.env, bundleDir = BUNDLE_DIR, exists = fs.existsSync } = {}) {
  const checked = [];
  const add = (value) => {
    if (!value) return;
    const full = path.resolve(value);
    if (!checked.some((item) => item.toLowerCase() === full.toLowerCase())) checked.push(full);
  };
  const override = typeof env.AGENT_PANEL_EXE === 'string' ? env.AGENT_PANEL_EXE.trim() : '';
  if (override) add(override);
  add(path.join(bundleDir, 'agent-live-panel.exe'));
  // Only a source/link checkout may fall back to the repository build output.
  // An npm install must never prefer a sibling node_modules/dist executable.
  const inNodeModules = path.resolve(bundleDir).split(path.sep)
    .some((part) => part.toLowerCase() === 'node_modules');
  if (!inNodeModules) add(path.join(bundleDir, '..', '..', 'dist', 'agent-live-panel.exe'));
  for (const candidate of checked) {
    try {
      if (exists(candidate)) return { exe: candidate, checked };
    } catch { /* keep looking */ }
  }
  return { exe: null, checked };
}

export async function panelHealthy(url, fetchImpl = globalThis.fetch) {
  try {
    const response = await fetchImpl(String(url).replace(/\/+$/, '') + '/health', {
      method: 'GET',
      signal: AbortSignal.timeout(1000),
    });
    if (!response || !response.ok) return null;
    const body = await response.json();
    return body && body.status === 'ok' && body.service === 'agent-live-panel' ? body : null;
  } catch {
    return null;
  }
}

/**
 * Invoke the idempotent packaged EXE once and asynchronously wait for health.
 * The launcher exits on its own; the service and renderer it starts are
 * detached and outlive DSH. No spawn is retried here or from any later event.
 */
export async function autoStartPanel({
  url,
  env = process.env,
  bundleDir = BUNDLE_DIR,
  spawnImpl = nodeSpawn,
  fetchImpl = globalThis.fetch,
  log = () => {},
  waitMs = AUTOSTART_WAIT_MS,
  pollMs = AUTOSTART_POLL_MS,
} = {}) {
  const note = (line) => { try { log(line); } catch { /* diagnostics must not break the plugin */ } };
  const target = String(url || '').replace(/\/+$/, '');
  if (!isLoopbackPanelUrl(target)) {
    note(`[autostart] skipped non_loopback url=${target || '(empty)'}`);
    return { started: false, ready: false, skipped: 'non_loopback' };
  }
  const { exe, checked } = resolvePanelExecutable({ env, bundleDir });
  if (!exe) {
    note(`[autostart] missing_exe checked=${checked.join('|')}`);
    return { started: false, ready: false, error: 'missing_exe', checked };
  }
  let child;
  let spawnFailure = null;
  try {
    child = spawnImpl(exe, ['--url', target, 'start'], {
      cwd: path.dirname(exe),
      env,
      detached: true,
      stdio: 'ignore',
      windowsHide: true,
    });
  } catch (error) {
    note(`[autostart] spawn_failed exe=${exe} error=${String(error && error.message || error)}`);
    return { started: false, ready: false, error: 'spawn_failed', exe };
  }
  if (child && typeof child.on === 'function') {
    child.on('error', (error) => {
      spawnFailure = error;
      note(`[autostart] child_error error=${String(error && error.message || error)}`);
    });
    child.on('exit', (code, signal) => note(`[autostart] launcher_exit code=${code} signal=${signal || ''}`));
  }
  if (child && typeof child.unref === 'function') child.unref();
  note(`[autostart] requested exe=${exe} url=${target} pid=${child && child.pid || 0}`);

  const deadline = Date.now() + Math.max(0, Number(waitMs) || 0);
  for (;;) {
    if (spawnFailure) break;
    const healthy = await panelHealthy(target, fetchImpl);
    if (spawnFailure) break;
    if (healthy) {
      note(`[autostart] ready url=${target}`);
      return { started: true, ready: true, exe };
    }
    if (Date.now() >= deadline) break;
    await new Promise((resolve) => setTimeout(resolve, Math.max(1, Number(pollMs) || AUTOSTART_POLL_MS)));
  }
  if (spawnFailure) return { started: false, ready: false, error: 'spawn_failed', exe };
  note(`[autostart] health_timeout url=${target} wait_ms=${waitMs} exe=${exe}`);
  return { started: true, ready: false, error: 'health_timeout', exe };
}
