// Applies what the host tells the card about its surroundings: light or dark, its colour and font variables,
// its fonts, the display mode, safe areas, locale and time zone.
let ctx = {};
const subs = new Set();

export const hostContext = () => ctx;
export function onHostContext(fn) { subs.add(fn); return () => subs.delete(fn); }

const root = document.documentElement;

export function applyHostContext(patch = {}) {
  ctx = { ...ctx, ...patch, styles: patch.styles || ctx.styles };
  if (patch.theme) {
    root.dataset.theme = patch.theme;
    root.style.colorScheme = patch.theme;
  }
  const vars = patch.styles?.variables;
  if (vars) for (const [k, v] of Object.entries(vars)) if (k.startsWith('--') && v) root.style.setProperty(k, v);
  const fonts = patch.styles?.css?.fonts;
  if (fonts && !document.getElementById('host-fonts')) {
    const style = document.createElement('style');
    style.id = 'host-fonts';
    style.textContent = fonts;
    document.head.appendChild(style);
  }
  const s = patch.safeAreaInsets;
  if (s) for (const side of ['top', 'right', 'bottom', 'left']) root.style.setProperty(`--safe-${side}`, `${s[side] || 0}px`);
  if (patch.displayMode) root.dataset.mode = patch.displayMode;
  markEdgeToEdge();
  if (patch.deviceCapabilities) root.dataset.touch = patch.deviceCapabilities.touch ? '1' : '0';
  subs.forEach((fn) => fn(ctx));
}

// Phone apps (Claude on Android, for one) draw a full-screen card from edge to edge, under the status bar, and float
// their close button, title pill and composer over it. Not every host says so through safeAreaInsets, so when the
// card's frame covers (nearly) the whole screen of a touch device, app.css keeps the content clear of where that chrome sits.
function markEdgeToEdge() {
  const full = root.dataset.mode === 'fullscreen';
  const sw = screen.width || 0;
  const sh = screen.height || 0;
  const touch = matchMedia('(pointer: coarse)').matches || navigator.maxTouchPoints > 0;
  const edge = full && touch && sw > 0 && sh > 0 && innerWidth >= sw * 0.9 && innerHeight >= sh * 0.85;
  if (edge) root.dataset.edge = '1';
  else delete root.dataset.edge;
}
let resizeQueued = false;
addEventListener('resize', () => {
  if (resizeQueued) return;
  resizeQueued = true;
  requestAnimationFrame(() => { resizeQueued = false; markEdgeToEdge(); });
});

export const reducedMotion = () => matchMedia('(prefers-reduced-motion: reduce)').matches;
