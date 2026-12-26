import { hostContext } from './host';

const locale = () => hostContext().locale || undefined;

// Everything is in the device's own time, like in the web app: which day something falls on, the times shown and what
// the date fields hold. A host may report another time zone (some always say UTC); mixing that in put the names of
// days a day off.
function fmt(opts) {
  try {
    return new Intl.DateTimeFormat(locale(), opts);
  } catch {
    return new Intl.DateTimeFormat(undefined, opts);
  }
}

const dayKey = (d) => fmt({ year: 'numeric', month: '2-digit', day: '2-digit' }).format(d);

/** When a note's text was last written in (cards from before Dec 2026 only have the version's time). */
export const editedAt = (n) => n.edited_at || n.updated_at;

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

// ---- days -----------------------------------------------------------------------------------------
// Tasks carry plain local days (YYYY-MM-DD) and the agenda groups by day.

export const ymd = (d) => `${d.getFullYear()}-${String(d.getMonth() + 1).padStart(2, '0')}-${String(d.getDate()).padStart(2, '0')}`;
export const parseYmd = (s) => {
  const [y, m, d] = s.split('-').map(Number);
  return new Date(y, m - 1, d);
};
export const addDays = (s, n) => {
  const d = parseYmd(s);
  d.setDate(d.getDate() + n);
  return ymd(d);
};
export const today = () => ymd(new Date());
export const dayOf = (time) => ymd(new Date(time));
/** The start of the week with day s, in weeks of seven days counted from a day that starts one. */
export const weekWith = (s, from) => addDays(from, Math.floor(Math.round((parseYmd(s) - parseYmd(from)) / 864e5) / 7) * 7);

/** Same groups as the web app's Tasks page. */
export function taskGroup(due, done, t = today()) {
  if (done) return 'done';
  if (!due) return 'none';
  if (due < t) return 'overdue';
  if (due === t) return 'today';
  if (due === addDays(t, 1)) return 'tomorrow';
  if (due <= addDays(t, 7)) return 'week';
  return 'later';
}

export const dayName = (s, opts = { weekday: 'short' }) => fmt(opts).format(parseYmd(s));
export const timeOf = (iso) => fmt({ hour: 'numeric', minute: '2-digit' }).format(new Date(iso));

/** "Today", "Tomorrow", "Yesterday", or "Fri 12 Dec". */
export function dayLabel(s) {
  const t = today();
  if (s === t) return 'Today';
  if (s === addDays(t, 1)) return 'Tomorrow';
  if (s === addDays(t, -1)) return 'Yesterday';
  return fmt({ weekday: 'short', day: 'numeric', month: 'short' }).format(parseYmd(s));
}

/** "8 – 14 Dec" or "29 Dec – 4 Jan". */
export function rangeLabel(from, to) {
  const a = parseYmd(from), b = parseYmd(to);
  const sameMonth = a.getMonth() === b.getMonth();
  const left = fmt(sameMonth ? { day: 'numeric' } : { day: 'numeric', month: 'short' }).format(a);
  return `${left} – ${fmt({ day: 'numeric', month: 'short' }).format(b)}`;
}

/** A checklist item's text without Markdown marks, for one-line rows. */
export const plainText = (s) =>
  (s || '')
    .replace(/!?\[([^\]]*)]\([^)]*\)/g, '$1')
    .replace(/\[\[([^\]|]+)(?:\|([^\]]+))?]]/g, (_, a, b) => b || a)
    .replace(/(\*\*|__|~~|`)(.+?)\1/g, '$2')
    .replace(/(^|\W)[*_](\S.*?)[*_](?=\W|$)/g, '$1$2');
