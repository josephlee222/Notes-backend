// The card's side of MCP Apps (io.modelcontextprotocol/ui, spec 2026-01-26): JSON-RPC 2.0 over postMessage with
// the host. Hand-written instead of the ext-apps SDK, which pulls in zod and the MCP client (over 500 KB).
const PROTOCOL = '2026-01-26';
const host = window.parent;
const pending = new Map();
const listeners = new Map();
let nextId = 1;
let caps = {};

const post = (msg) => host.postMessage({ jsonrpc: '2.0', ...msg }, '*');

export function request(method, params = {}, timeout = 60_000) {
  const id = nextId++;
  return new Promise((resolve, reject) => {
    const timer = setTimeout(() => { pending.delete(id); reject(new Error('The app did not answer in time.')); }, timeout);
    pending.set(id, { resolve, reject, timer });
    post({ id, method, params });
  });
}

export const notify = (method, params = {}) => post({ method, params });

/** Listen for a host notification; returns an unsubscribe function. */
export function on(method, fn) {
  if (!listeners.has(method)) listeners.set(method, new Set());
  listeners.get(method).add(fn);
  return () => listeners.get(method).delete(fn);
}

window.addEventListener('message', (e) => {
  if (e.source !== host) return; // only the host frame may talk to the card
  const m = e.data;
  if (!m || m.jsonrpc !== '2.0') return;
  if (m.id != null && !m.method) {
    const p = pending.get(m.id);
    if (!p) return;
    pending.delete(m.id);
    clearTimeout(p.timer);
    if (m.error) p.reject(Object.assign(new Error(m.error.message || 'Request failed'), { code: m.error.code }));
    else p.resolve(m.result);
    return;
  }
  if (typeof m.method !== 'string') return;
  if (m.id != null) {
    // Host requests: answer the ones a card understands.
    if (m.method === 'ui/resource-teardown' || m.method === 'ping') post({ id: m.id, result: {} });
    else post({ id: m.id, error: { code: -32601, message: 'Method not found' } });
    listeners.get(m.method)?.forEach((fn) => fn(m.params || {}));
    return;
  }
  listeners.get(m.method)?.forEach((fn) => fn(m.params || {}));
});

/** Handshake. Resolves with { hostContext, hostCapabilities, hostInfo }. */
export async function connect() {
  const result = await request('ui/initialize', {
    appInfo: { name: 'Notes cards', version: '1.0.0' },
    appCapabilities: { availableDisplayModes: ['inline', 'fullscreen'] },
    protocolVersion: PROTOCOL,
  }, 15_000);
  caps = result?.hostCapabilities || {};
  notify('ui/notifications/initialized');
  return result || {};
}

export const can = (what) => Boolean(caps[what]);

/** Call one of the server's tools through the host. Throws with the tool's own message when it fails. */
export async function callTool(name, args) {
  const res = await request('tools/call', { name, arguments: args });
  if (res?.isError) throw new Error(res.content?.find((c) => c.type === 'text')?.text || 'Something went wrong.');
  return res;
}

export async function openLink(url) {
  try {
    await request('ui/open-link', { url });
  } catch {
    window.open(url, '_blank', 'noopener,noreferrer');
  }
}

/** Tell the model what the user did in the card (shown to it with the user's next message). */
export function tellModel(text) {
  if (!can('updateModelContext')) return Promise.resolve();
  return request('ui/update-model-context', { content: [{ type: 'text', text }] }).catch(() => {});
}

export function sendMessage(text) {
  return request('ui/message', { role: 'user', content: [{ type: 'text', text }] });
}

export const requestDisplayMode = (mode) => request('ui/request-display-mode', { mode }).then((r) => r?.mode || mode);

// Height only: the host owns the width. Measured once a frame, sent only when it changes.
let lastHeight = -1;
let queued = false;
export function watchSize(el) {
  const send = () => {
    queued = false;
    const h = Math.ceil(el.getBoundingClientRect().height);
    if (h !== lastHeight) {
      lastHeight = h;
      notify('ui/notifications/size-changed', { height: h });
    }
  };
  const ro = new ResizeObserver(() => { if (!queued) { queued = true; requestAnimationFrame(send); } });
  ro.observe(el);
  send();
  return () => ro.disconnect();
}
