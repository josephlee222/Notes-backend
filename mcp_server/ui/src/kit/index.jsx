// The small set of Material 3 pieces the cards are built from, styled in app.css.
import { useEffect, useLayoutEffect, useRef, useState } from 'preact/hooks';
import { ICONS } from './icons';

export function Icon({ name, size = 20, className = '' }) {
  return (
    <svg class={`icon ${className}`} width={size} height={size} viewBox="0 0 24 24" aria-hidden="true">
      <path d={ICONS[name]} />
    </svg>
  );
}

export function Button({ icon, children, variant = 'text', busy, ...rest }) {
  return (
    <button type="button" class={`btn btn-${variant}${busy ? ' busy' : ''}`} {...rest}>
      {icon && <Icon name={icon} size={18} />}
      <span>{children}</span>
    </button>
  );
}

export function IconButton({ icon, label, ...rest }) {
  return (
    <button type="button" class="icon-btn" aria-label={label} title={label} {...rest}>
      <Icon name={icon} />
    </button>
  );
}

export const LABEL_COLORS = {
  red: '#e57373', orange: '#ff9f43', amber: '#f5b700', green: '#4caf50', teal: '#26a69a',
  blue: '#5c8df6', purple: '#a47de0', pink: '#f06292', grey: '#9e9e9e',
};

export function LabelChip({ name, color }) {
  const hex = LABEL_COLORS[color];
  return (
    <span class="chip label" style={hex ? `--dot:${hex}` : undefined}>
      <span class="dot" aria-hidden="true" />
      {name.split('/').pop()}
    </span>
  );
}

export function Chip({ icon, children, tone, title }) {
  return (
    <span class={`chip${tone ? ` ${tone}` : ''}`} title={title}>
      {icon && <Icon name={icon} size={16} />}
      {children}
    </span>
  );
}

/** Shimmering placeholder lines. */
export function Lines({ widths = ['92%', '78%', '85%'], className = '' }) {
  return (
    <div class={`sk-lines ${className}`} aria-hidden="true">
      {widths.map((w, i) => <span key={i} class="sk" style={`width:${w}`} />)}
    </div>
  );
}

/**
 * Height-animated reveal (the CSS grid 0fr -> 1fr trick): no measuring, works for any content, and the card's
 * size reports follow it frame by frame.
 */
export function Reveal({ open, children, className = '' }) {
  return (
    <div class={`reveal${open ? ' open' : ''} ${className}`} inert={!open}>
      <div class="reveal-inner">{children}</div>
    </div>
  );
}

/** One message at a time at the bottom of the card, with an optional action. */
export function useSnackbar() {
  const [msg, setMsg] = useState(null);
  const timer = useRef();
  const show = (text, action) => {
    clearTimeout(timer.current);
    setMsg({ text, action, key: Date.now() });
    timer.current = setTimeout(() => setMsg(null), action ? 6000 : 4000);
  };
  useEffect(() => () => clearTimeout(timer.current), []);
  const node = (
    <div class={`snackbar${msg ? ' show' : ''}`} role="status" aria-live="polite">
      {msg && (
        <>
          <span>{msg.text}</span>
          {msg.action && <button type="button" class="snack-act" onClick={() => { msg.action.run(); setMsg(null); }}>{msg.action.label}</button>}
        </>
      )}
    </div>
  );
  return [node, show];
}

/** Runs fn after the first paint, so entrance transitions start from their initial state. */
export function useEntered() {
  const [entered, setEntered] = useState(false);
  useLayoutEffect(() => {
    const id = requestAnimationFrame(() => requestAnimationFrame(() => setEntered(true)));
    return () => cancelAnimationFrame(id);
  }, []);
  return entered;
}

/** The checklist box used in notes, as a button (same drawing and motion as the rendered Markdown ticks). */
export function Tick({ checked, pending, disabled, label, onToggle }) {
  return (
    <button type="button" role="checkbox" aria-checked={checked ? 'true' : 'false'} aria-label={label}
      class={`tick${disabled ? '' : ' can'}${pending ? ' pending' : ''}`} disabled={disabled} onClick={onToggle}>
      <svg viewBox="0 0 18 18" aria-hidden="true">
        <rect class="box" x="1.5" y="1.5" width="15" height="15" rx="3.5" />
        <path class="mark" d="M4.6 9.3l2.9 2.9 5.9-6.1" />
      </svg>
    </button>
  );
}
