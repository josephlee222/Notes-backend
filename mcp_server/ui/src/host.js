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
  if (patch.deviceCapabilities) root.dataset.touch = patch.deviceCapabilities.touch ? '1' : '0';
  subs.forEach((fn) => fn(ctx));
}

export const reducedMotion = () => matchMedia('(prefers-reduced-motion: reduce)').matches;
