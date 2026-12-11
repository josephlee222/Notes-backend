import { hostContext } from './host';

const locale = () => hostContext().locale || undefined;
const timeZone = () => hostContext().timeZone || undefined;

function fmt(opts) {
  try {
    return new Intl.DateTimeFormat(locale(), { timeZone: timeZone(), ...opts });
  } catch {
    return new Intl.DateTimeFormat(undefined, opts);
  }
}

const dayKey = (d) => fmt({ year: 'numeric', month: '2-digit', day: '2-digit' }).format(d);

/** "just now", "5 min ago", "3 h ago", "Yesterday", "12 Dec" or "12 Dec 2025". */
export function ago(iso) {
  if (!iso) return '';
  const d = new Date(iso);
  const s = (Date.now() - d.getTime()) / 1000;
  if (s < 45) return 'just now';
  if (s < 3600) return `${Math.round(s / 60)} min ago`;
  if (s < 6 * 3600) return `${Math.round(s / 3600)} h ago`;
  const today = dayKey(new Date());
  if (dayKey(d) === today) return fmt({ hour: 'numeric', minute: '2-digit' }).format(d);
  if (dayKey(new Date(Date.now() - 864e5)) === dayKey(d)) return 'Yesterday';
  const sameYear = fmt({ year: 'numeric' }).format(d) === fmt({ year: 'numeric' }).format(new Date());
  return fmt(sameYear ? { day: 'numeric', month: 'short' } : { day: 'numeric', month: 'short', year: 'numeric' }).format(d);
}

/** A reminder: "Today 09:00", "Tomorrow 18:30", "Fri 12 Dec, 09:00". */
export function when(iso) {
  if (!iso) return '';
  const d = new Date(iso);
  const time = fmt({ hour: 'numeric', minute: '2-digit' }).format(d);
  const k = dayKey(d);
  if (k === dayKey(new Date())) return `Today ${time}`;
  if (k === dayKey(new Date(Date.now() + 864e5))) return `Tomorrow ${time}`;
  return `${fmt({ weekday: 'short', day: 'numeric', month: 'short' }).format(d)}, ${time}`;
}

export const overdue = (iso) => Boolean(iso) && new Date(iso).getTime() < Date.now();

/** A due date written as YYYY-MM-DD in a checklist item. */
export function dueLabel(ymd) {
  const [y, m, d] = ymd.split('-').map(Number);
  const date = new Date(Date.UTC(y, m - 1, d, 12));
  const today = new Date();
  const t = Date.UTC(today.getFullYear(), today.getMonth(), today.getDate(), 12);
  const diff = Math.round((date - t) / 864e5);
  if (diff === 0) return 'Today';
  if (diff === 1) return 'Tomorrow';
  if (diff === -1) return 'Yesterday';
  try {
    return new Intl.DateTimeFormat(locale(), { day: 'numeric', month: 'short', timeZone: 'UTC' }).format(date);
  } catch {
    return ymd;
  }
}

export const plural = (n, one, many = `${one}s`) => `${n} ${n === 1 ? one : many}`;
