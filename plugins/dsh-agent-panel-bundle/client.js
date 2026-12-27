/** Browser bridge: report DSH's main-view Session and durable titles to the Host bridge. */
window.__ModuleLoader__.load({
  id: '@dealcard/dsh-agent-panel',
  factory() {
    const AGENT_ID_RE = /^[A-Za-z0-9][A-Za-z0-9_.:@+/=-]{0,127}$/;
    const ENDPOINT = '/agent-panel/session-context';
    const MAX_ROWS = 200;
    const MAX_CONTEXT_BYTES = 118_000;
    const POLL_MS = 700;

    function validId(value) {
      return typeof value === 'string' && value !== '@legacy' && AGENT_ID_RE.test(value);
    }

    function cleanLabel(value) {
      if (typeof value !== 'string') return null;
      const cleaned = value.replace(/\s+/g, ' ').trim();
      return cleaned ? Array.from(cleaned).slice(0, 120).join('') : null;
    }

    function fallbackLabel(row) {
      if (row.blank === true) return '新会话';
      const display = cleanLabel(row.displayTitle);
      if (display && display !== row.id) return display;
      // A subagent without a DSH title keeps its meaningful runtime name
      // (namesOf) instead of being replaced by a generic label.
      return row.origin === 'subagent' ? null : '未命名会话';
    }

    function utf8ByteLength(value) {
      let bytes = 0;
      for (let i = 0; i < value.length; i += 1) {
        const code = value.charCodeAt(i);
        const next = value.charCodeAt(i + 1);
        if (code < 0x80) bytes += 1;
        else if (code < 0x800) bytes += 2;
        else if (code >= 0xd800 && code <= 0xdbff) {
          if (next >= 0xdc00 && next <= 0xdfff) { bytes += 4; i += 1; }
          else bytes += 6;
        } else if (code >= 0xdc00 && code <= 0xdfff) bytes += 6;
        else bytes += 3;
      }
      return bytes;
    }

    function rowPayload(row) {
      if (!row || !validId(row.id)) return null;
      const entry = {
        agent_id: row.id,
        title: cleanLabel(row.title),
        fallback_title: fallbackLabel(row),
      };
      // DSH's durable `origin === 'subagent'` and direct parent are the same
      // classification the watchdog uses; ordinary forks/side views are not
      // promoted to children merely because they carry a parent id.
      if (row.origin === 'subagent' && validId(row.parentId) && row.parentId !== row.id) {
        entry.parent_agent_id = row.parentId;
      }
      return entry;
    }

    function buildPayload(ctx) {
      let state;
      try { state = ctx.sessions.list.getSnapshot(); } catch { return null; }
      const rows = state && state.byId ? Object.values(state.byId) : [];
      const ready = Boolean(state && state.phase === 'ready');
      // An empty pending list is initialization, not a real "no Session"
      // state. Once DSH reports ready with no mainView selection, send the
      // explicit view_ready marker so the service can clear a stale current.
      if (!rows.length && !ready) return null;
      const currentRow = rows.find((row) => Number(row && row.retainedBy && row.retainedBy.mainView) > 0);
      const current = currentRow && validId(currentRow.id) ? rowPayload(currentRow) : null;
      const ordered = rows
        .filter((row) => row && row !== currentRow)
        .slice()
        .sort((a, b) => Number(b.updatedAt || 0) - Number(a.updatedAt || 0));
      const payload = {
        current_agent_id: current ? current.agent_id : null,
        sessions: [],
        view_ready: ready,
      };
      // Keep the serialized UTF-8 body under the Host's 120 KB request limit.
      // The current Session is first and always gets priority; later rows are
      // included in recency order only while they fit.
      let usedBytes = utf8ByteLength(JSON.stringify(payload));
      const seen = new Set();
      for (const row of [currentRow, ...ordered]) {
        // Without a main-view selection currentRow is undefined, while
        // `ordered` still contains every Session. Skip that placeholder
        // instead of abandoning title sync for the entire list.
        if (!row) continue;
        if (payload.sessions.length >= MAX_ROWS) break;
        const entry = rowPayload(row);
        if (!entry || seen.has(entry.agent_id)) continue;
        const entryBytes = utf8ByteLength(JSON.stringify(entry))
          + (payload.sessions.length ? 1 : 0);
        if (usedBytes + entryBytes > MAX_CONTEXT_BYTES) break;
        seen.add(entry.agent_id);
        payload.sessions.push(entry);
        usedBytes += entryBytes;
      }
      return payload;
    }

    return {
      inject: ['sessions'],
      apply(ctx) {
        let disposed = false;
        let inFlight = false;
        let sentSignature = null;
        let timer = null;
        let unsubscribe = () => {};

        const send = async () => {
          if (disposed || inFlight) return;
          const payload = buildPayload(ctx);
          if (!payload) return;
          const signature = JSON.stringify(payload);
          if (signature === sentSignature) return;
          inFlight = true;
          try {
            const response = await fetch(ENDPOINT, {
              method: 'POST',
              credentials: 'same-origin',
              cache: 'no-store',
              headers: { 'content-type': 'application/json' },
              body: signature,
            });
            // Keep an unsuccessful payload pending: the next tick retries after
            // a panel restart, page reconnect, or a transient Host error.
            if (response.ok) sentSignature = signature;
          } catch {
            // DSH remains fully usable while the optional panel is unavailable.
          } finally {
            inFlight = false;
          }
        };

        try { unsubscribe = ctx.sessions.list.subscribe(() => { void send(); }) || unsubscribe; } catch {}
        timer = window.setInterval(() => { void send(); }, POLL_MS);
        ctx.effect(() => () => {
          disposed = true;
          if (timer !== null) window.clearInterval(timer);
          try { unsubscribe(); } catch {}
        });
        void send();
      },
    };
  },
});
