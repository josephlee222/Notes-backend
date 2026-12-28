// Agenda (agenda, list_reminders, set_reminder): a week strip with what's on each day, then the chosen day's
// reminders, tasks due and notes created or edited, with what is overdue above today. Move a reminder or clear it,
// tick a task, step through weeks.
import { useEffect, useMemo, useRef, useState } from 'preact/hooks';
import { callTool, openLink, tellModel } from '../bridge';
import { addDays, dayLabel, dayName, dayOf, parseYmd, plainText, rangeLabel, timeOf, today, weekWith, ymd } from '../format';
import { isEnter } from '../keys';
import { Button, Icon, IconButton, Reveal, Tick, useSnackbar } from '../kit';
import { itemLink, taskKey, tickTask } from './TasksCard';

const WEEK = 7;
const EDITS = 5;
const LATE = 5;
const title = (note) => (note?.locked ? 'Locked note' : note?.title || 'Untitled');
const shortDay = (s) => dayName(s, { day: 'numeric', month: 'short' });
const localInput = (iso) => {
  const d = new Date(iso);
  return `${ymd(d)}T${String(d.getHours()).padStart(2, '0')}:${String(d.getMinutes()).padStart(2, '0')}`;
};

/** Everything in one payload, by local day. */
function byDay(data) {
  const days = new Map();
  const at = (k) => days.get(k) || days.set(k, { reminders: [], tasks: [], edits: [] }).get(k);
  for (const r of data.reminders) at(dayOf(r.at)).reminders.push(r);
  for (const t of data.tasks) at(t.due).tasks.push(t);
  for (const e of data.edits) at(dayOf(e.at)).edits.push(e);
  return days;
}

/** The time field under a reminder. No <form>: AI apps show cards in a frame that may not allow forms. */
function ReminderEditor({ r, onMove, onClose }) {
  const [value, setValue] = useState(() => localInput(r.at));
  const at = new Date(value);
  const valid = at > 0; // an empty or impossible time is NaN
  const done = (to) => { onClose(); onMove(r, to); };
  const save = () => { if (valid) done(at.toISOString()); };
  return (
    <div class="due-picker">
      <label class="pick date wide">
        <Icon name="event" size={16} />
        <input type="datetime-local" value={value} aria-label="New reminder time" onInput={(e) => setValue(e.currentTarget.value)}
          onKeyDown={(e) => { if (isEnter(e)) { e.preventDefault(); save(); } }} />
      </label>
      <button type="button" class="pick" onClick={() => done(null)}>Clear</button>
      <button type="button" class="pick ghost" onClick={onClose}>Cancel</button>
      <Button variant="filled" disabled={!valid} onClick={save}>Save</Button>
    </div>
  );
}

/** overdue: among what is overdue, where the day says more than the time.
 *  A reminder that repeats has a row for each time (r.later: not the next one, which is the only one that can move). */
function ReminderRow({ r, note, focus, overdue, canEdit, onMove }) {
  const [editing, setEditing] = useState(false);
  const late = new Date(r.at) < new Date();
  return (
    <li class={`ag-row${focus ? ' flash' : ''}`}>
      <div class="ag-line">
        <span class={`ag-time${late ? ' late' : ''}`}>{overdue ? shortDay(dayOf(r.at)) : timeOf(r.at)}</span>
        <button type="button" class="ag-title" onClick={() => openLink(note?.link)}>
          <Icon name="reminder" size={16} />
          <span>{title(note)}{note?.repeats && <small>Repeats {note.repeats}</small>}</span>
        </button>
        {canEdit && <IconButton icon="edit" label="Change reminder" aria-expanded={editing} onClick={() => setEditing(!editing)} />}
      </div>
      {canEdit && (
        <Reveal open={editing}>
          {editing && <ReminderEditor r={r} onMove={onMove} onClose={() => setEditing(false)} />}
        </Reveal>
      )}
    </li>
  );
}

function DueRow({ x, note, overdue, onTick }) {
  return (
    <li class={`ag-row task-row${x.done ? ' done' : ''}`}>
      <div class="ag-line">
        <Tick checked={x.done} pending={x.pending} disabled={!note?.can_edit} label={plainText(x.text)} onToggle={() => onTick(x)} />
        <span class="task-main">
          <span class="task-text">{plainText(x.text)}</span>
          <span class="task-meta">
            {overdue && <span class="late">{shortDay(x.due)}</span>}
            <button type="button" class="note-link" onClick={() => openLink(itemLink(note, x))}>
              <Icon name="note" size={14} />{title(note)}
            </button>
          </span>
        </span>
      </div>
    </li>
  );
}

export function AgendaCard({ data: first }) {
  const [data, setData] = useState(first);
  const [notes, setNotes] = useState(first.notes);
  const [loading, setLoading] = useState(false);
  const [allEdits, setAllEdits] = useState(false);
  const [allLate, setAllLate] = useState(false);
  const [snack, showSnack] = useSnackbar();
  useEffect(() => { setData(first); setNotes(first.notes); }, [first]);

  // The days this payload covers, in the person's own time.
  const from = dayOf(data.start);
  const to = dayOf(new Date(data.end) - 1); // an end at midnight belongs to the day before
  const days = useMemo(() => byDay(data), [data]);
  const pickFirst = () => {
    const focus = first.focus && first.reminders.find((r) => r.note_id === first.focus);
    if (focus) return dayOf(focus.at);
    const t = today();
    return t >= from && t <= to ? t : from;
  };
  const [day, setDay] = useState(pickFirst);
  const [weekStart, setWeekStart] = useState(() => {
    const d = pickFirst();
    return d >= from && addDays(from, WEEK - 1) >= d ? from : d;
  });
  const week = Array.from({ length: WEEK }, (_, i) => addDays(weekStart, i));

  const covered = useRef(); // read after an answer came in, when the card may show other days than before
  covered.current = { from, to };
  const asked = useRef(0);
  // Shows the week from start on, with `pick` chosen, else the day that was, today or the first one.
  const go = async (start, pick) => {
    const end = addDays(start, WEEK - 1);
    const mine = ++asked.current;
    setWeekStart(start);
    setDay((d) => [pick, d, today()].find((x) => x >= start && x <= end) || start);
    const known = start >= covered.current.from && end <= covered.current.to;
    setLoading(!known);
    if (known) return;
    try {
      const r = await callTool('ui_agenda', { start: parseYmd(start).toISOString(), end: parseYmd(addDays(start, WEEK)).toISOString() });
      if (mine !== asked.current) return; // the person went on to another week
      setData((d) => ({ ...r.structuredContent, focus: d.focus }));
      setNotes((n) => ({ ...n, ...r.structuredContent.notes }));
    } catch (e) {
      if (mine === asked.current) showSnack(e.message);
    } finally {
      if (mine === asked.current) setLoading(false);
    }
  };

  // Asked for one day, the strip shows six more: what is on those isn't known before their week is loaded.
  const loaded = (d) => d >= from && d <= to;
  const choose = (d) => {
    if (loading || loaded(d)) setDay(d);
    else go(weekStart, d);
    setAllEdits(false);
  };

  // back: set by Undo, the week and day the person was on.
  // rule: also set by Undo, of a reminder that repeated until it was cleared. A move leaves the rule as it is.
  const moveReminder = async (r, to, back, rule) => {
    const { note_id } = r;
    const was = r.at;
    try {
      // (One that repeats goes on at once from a time that has passed, so what counts is the answer.)
      const { at, later = [] } = (await callTool('ui_set_reminder', { note_id, reminder_at: to, ...(rule && { reminder_repeat: rule }) })).structuredContent;
      const rows = at ? [{ note_id, at }, ...later.map((x) => ({ note_id, at: x, later: true }))] : [];
      setData((d) => ({ ...d, focus: note_id, reminders: [...d.reminders.filter((x) => x.note_id !== note_id), ...rows] }));
      const note = notes[note_id];
      const kind = note?.repeats ? 'repeating reminder' : 'reminder';
      tellModel(`In the Notes agenda card the user ${at ? `moved ${note?.repeats ? 'the next time of ' : ''}the ${kind} on "${title(note)}" to ${at}` : `cleared the ${kind} on "${title(note)}"`}. It is saved.`);
      showSnack(at ? `Reminder moved to ${dayLabel(dayOf(at))}, ${timeOf(at)}` : `${note?.repeats ? 'Repeating reminder' : 'Reminder'} cleared`,
        { label: 'Undo', run: () => moveReminder({ note_id, at: at || was }, was, back ? undefined : [weekStart, day], at ? undefined : note?.rule) });
      if (back) go(...back);
      else if (at) go(weekWith(dayOf(at), weekStart), dayOf(at)); // the card follows the reminder to its week
    } catch (e) {
      showSnack(e.message);
    }
  };

  const tick = async (t) => {
    if (t.pending) return; // its answer is still on the way
    const swap = (next) => setData((d) => ({ ...d, tasks: d.tasks.map((x) => (taskKey(x) === taskKey(t) ? next : x)) }));
    swap({ ...t, done: !t.done, pending: true });
    try {
      const next = await tickTask(t, !t.done);
      swap(next);
      tellModel(`In the Notes agenda card the user ${next.done ? 'ticked' : 'unticked'} "${plainText(t.text)}". It is saved.`);
      showSnack(next.done ? 'Done' : 'Not done', { label: 'Undo', run: () => tick(next) });
    } catch (e) {
      swap(t);
      showSnack(e.message);
    }
  };

  const here = days.get(day) || { reminders: [], tasks: [], edits: [] };
  const empty = !here.reminders.length && !here.tasks.length && !here.edits.length;
  const t = today();
  // A reminder is the person's own, not note text: it also moves for a locked note and one they can only view.
  const reminder = (r, overdue) => (
    <ReminderRow key={r.later ? `${r.note_id}@${r.at}` : r.note_id} r={r} note={notes[r.note_id]} focus={r.note_id === data.focus && !r.later}
      overdue={overdue} canEdit={data.can_write && !r.later} onMove={moveReminder} />
  );
  const due = (x, overdue) => <DueRow key={taskKey(x)} x={x} note={notes[x.note_id]} overdue={overdue} onTick={tick} />;
  const late = day !== t ? [] : [
    ...data.reminders.filter((r) => dayOf(r.at) < t).sort((a, b) => a.at.localeCompare(b.at)).map((r) => reminder(r, true)),
    ...data.tasks.filter((x) => x.due < t).map((x) => due(x, true)),
  ];
  return (
    <section class="card agenda-card" aria-busy={loading}>
      <header class="list-head ag-head">
        <h1 class="title">Agenda</h1>
        <span class="count">{rangeLabel(week[0], week[WEEK - 1])}</span>
        <span class="grow" />
        {(t < week[0] || t > week[WEEK - 1]) && <button type="button" class="pick" onClick={() => go(t)}>Today</button>}
        <IconButton icon="chevronLeft" label="Previous week" onClick={() => go(addDays(weekStart, -WEEK))} />
        <IconButton icon="chevronRight" label="Next week" onClick={() => go(addDays(weekStart, WEEK))} />
      </header>

      <div class={`week${loading ? ' loading' : ''}`} role="tablist" aria-label="Days">
        {week.map((d) => {
          const v = days.get(d);
          const late = v?.reminders.some((r) => new Date(r.at) < new Date()) || v?.tasks.some((x) => !x.done && d < t);
          return (
            <button key={d} type="button" role="tab" aria-selected={d === day} class={`wd${d === day ? ' on' : ''}${d === t ? ' today' : ''}`}
              onClick={() => choose(d)} aria-label={dayLabel(d)}>
              <span class="wd-name">{dayName(d, { weekday: 'narrow' })}</span>
              <span class="wd-num">{parseYmd(d).getDate()}</span>
              <span class="dots" aria-hidden="true">
                {v?.reminders.length > 0 && <i class={`dot-r${late ? ' late' : ''}`} />}
                {v?.tasks.some((x) => !x.done) && <i class="dot-t" />}
                {v?.edits.length > 0 && <i class="dot-e" />}
              </span>
            </button>
          );
        })}
      </div>

      <div class="ag-day" key={day}>
        {late.length > 0 && (
          <section class="g-overdue">
            <h2 class="group-head">Overdue<span class="n">{late.length + (data.more_late || 0)}</span></h2>
            <ul class="ag-list">
              {late.slice(0, allLate ? undefined : LATE)}
              {!allLate && late.length > LATE && (
                <li><button type="button" class="add-row ag-more" onClick={() => setAllLate(true)}>Show {late.length - LATE} more</button></li>
              )}
            </ul>
            {data.more_late > 0 && (allLate || late.length <= LATE) && <p class="ag-empty">{data.more_late} more in Notes.</p>}
          </section>
        )}
        <h2 class="group-head">{dayLabel(day)}</h2>
        {empty && (loaded(day) || loading) && <p class="ag-empty">{loading ? 'Loading…' : 'Nothing on this day.'}</p>}
        {!loaded(day) && !loading && (
          <button type="button" class="add-row ag-more" onClick={() => choose(day)}>Load this day</button>
        )}
        {here.reminders.length > 0 && (
          <ul class="ag-list" aria-label="Reminders">
            {here.reminders.sort((a, b) => a.at.localeCompare(b.at)).map((r) => reminder(r))}
          </ul>
        )}
        {here.tasks.length > 0 && (
          <ul class="ag-list" aria-label="Tasks due">
            <li class="ag-sub" aria-hidden="true">Due</li>
            {here.tasks.map((x) => due(x))}
          </ul>
        )}
        {here.edits.length > 0 && (
          <ul class="ag-list edits" aria-label="Notes created or edited">
            <li class="ag-sub" aria-hidden="true">Notes</li>
            {here.edits.slice(0, allEdits ? undefined : EDITS).map((e) => (
              <li key={e.note_id}>
                <button type="button" class="ag-edit" onClick={() => openLink(notes[e.note_id]?.link)}>
                  <span class="ag-time">{timeOf(e.at)}</span>
                  <span class="ag-edit-title">{title(notes[e.note_id])}</span>
                  <span class="ag-kind">{dayOf(e.created_at) === day ? 'Created' : 'Edited'}</span>
                </button>
              </li>
            ))}
            {!allEdits && here.edits.length > EDITS && (
              <li><button type="button" class="add-row ag-more" onClick={() => setAllEdits(true)}>Show {here.edits.length - EDITS} more</button></li>
            )}
          </ul>
        )}
      </div>

      <footer class="note-foot">
        <span class="grow" />
        <Button variant="tonal" icon="openInNew" onClick={() => openLink(`${data.calendar_link}?date=${day}`)}>Open Calendar</Button>
      </footer>
      {snack}
    </section>
  );
}
