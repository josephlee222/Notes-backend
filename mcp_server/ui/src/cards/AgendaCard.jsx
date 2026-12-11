// Agenda (agenda, list_reminders, set_reminder): a week strip with what's on each day, then the chosen day's
// reminders, tasks due and notes created or edited. Move a reminder or clear it, tick a task, step through weeks.
import { useEffect, useMemo, useState } from 'preact/hooks';
import { callTool, openLink, tellModel } from '../bridge';
import { addDays, dayLabel, dayName, dayOf, parseYmd, plainText, rangeLabel, timeOf, today, ymd } from '../format';
import { Button, Icon, IconButton, Reveal, Tick, useSnackbar } from '../kit';
import { itemLink, taskKey, tickTask } from './TasksCard';

const WEEK = 7;
const EDITS = 5;
// A reminder isn't note text, so a locked note's own reminder can still move.
const canRemind = (note) => !!note && (note.can_edit || (note.locked && !note.shared));
const title = (note) => (note?.locked ? 'Locked note' : note?.title || 'Untitled');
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

function ReminderRow({ r, note, focus, canEdit, onMove }) {
  const [editing, setEditing] = useState(false);
  const [value, setValue] = useState(() => localInput(r.at));
  const late = new Date(r.at) < new Date();
  return (
    <li class={`ag-row${focus ? ' flash' : ''}`}>
      <div class="ag-line">
        <span class={`ag-time${late ? ' late' : ''}`}>{timeOf(r.at)}</span>
        <button type="button" class="ag-title" onClick={() => openLink(note?.link)}>
          <Icon name="reminder" size={16} />
          <span>{title(note)}</span>
        </button>
        {canEdit && <IconButton icon="edit" label="Change reminder" aria-expanded={editing} onClick={() => setEditing(!editing)} />}
      </div>
      {canEdit && (
        <Reveal open={editing}>
          {editing && (
            <form class="due-picker" onSubmit={(e) => { e.preventDefault(); setEditing(false); onMove(r, new Date(value).toISOString()); }}>
              <label class="pick date wide">
                <Icon name="event" size={16} />
                <input type="datetime-local" value={value} required aria-label="New reminder time" onInput={(e) => setValue(e.currentTarget.value)} />
              </label>
              <button type="button" class="pick" onClick={() => { setEditing(false); onMove(r, null); }}>Clear</button>
              <span class="grow" />
              <button type="button" class="pick ghost" onClick={() => setEditing(false)}>Cancel</button>
              <Button variant="filled" type="submit">Save</Button>
            </form>
          )}
        </Reveal>
      )}
    </li>
  );
}

export function AgendaCard({ data: first }) {
  const [data, setData] = useState(first);
  const [notes, setNotes] = useState(first.notes);
  const [loading, setLoading] = useState(false);
  const [allEdits, setAllEdits] = useState(false);
  const [snack, showSnack] = useSnackbar();
  useEffect(() => { setData(first); setNotes(first.notes); }, [first]);

  // The days this payload covers, in the person's own time.
  const from = dayOf(data.start);
  const to = addDays(dayOf(data.end), data.end.endsWith('T00:00:00Z') ? -1 : 0);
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

  const go = async (start) => {
    const end = addDays(start, WEEK - 1);
    setWeekStart(start);
    setDay((d) => (d >= start && d <= end ? d : today() >= start && today() <= end ? today() : start));
    if (start >= from && end <= to) return; // already here
    setLoading(true);
    try {
      const r = await callTool('ui_agenda', { start: parseYmd(start).toISOString(), end: parseYmd(addDays(start, WEEK)).toISOString() });
      setData(r.structuredContent);
      setNotes((n) => ({ ...n, ...r.structuredContent.notes }));
    } catch (e) {
      showSnack(e.message);
    } finally {
      setLoading(false);
    }
  };

  const moveReminder = async (r, at) => {
    const was = r.at;
    try {
      await callTool('ui_set_reminder', { note_id: r.note_id, reminder_at: at });
      setData((d) => ({ ...d, reminders: [...d.reminders.filter((x) => x.note_id !== r.note_id), ...(at ? [{ note_id: r.note_id, at }] : [])] }));
      const name = title(notes[r.note_id]);
      tellModel(`In the Notes agenda card the user ${at ? `moved the reminder on "${name}" to ${at}` : `cleared the reminder on "${name}"`}. It is saved.`);
      showSnack(at ? `Reminder moved to ${dayLabel(dayOf(at))}, ${timeOf(at)}` : 'Reminder cleared',
        { label: 'Undo', run: () => moveReminder({ note_id: r.note_id, at: at || was }, was) });
      if (at) setDay(dayOf(at));
    } catch (e) {
      showSnack(e.message);
    }
  };

  const tick = async (t) => {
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
              onClick={() => { setDay(d); setAllEdits(false); }} aria-label={dayLabel(d)}>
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
        <h2 class="group-head">{dayLabel(day)}</h2>
        {empty && <p class="ag-empty">Nothing on this day.</p>}
        {here.reminders.length > 0 && (
          <ul class="ag-list" aria-label="Reminders">
            {here.reminders.sort((a, b) => a.at.localeCompare(b.at)).map((r) => (
              <ReminderRow key={r.note_id} r={r} note={notes[r.note_id]} focus={r.note_id === data.focus}
                canEdit={data.can_write && canRemind(notes[r.note_id])} onMove={moveReminder} />
            ))}
          </ul>
        )}
        {here.tasks.length > 0 && (
          <ul class="ag-list" aria-label="Tasks due">
            <li class="ag-sub" aria-hidden="true">Due</li>
            {here.tasks.map((x) => (
              <li key={taskKey(x)} class={`ag-row task-row${x.done ? ' done' : ''}`}>
                <div class="ag-line">
                  <Tick checked={x.done} pending={x.pending} disabled={!notes[x.note_id]?.can_edit} label={plainText(x.text)} onToggle={() => tick(x)} />
                  <span class="task-main">
                    <span class="task-text">{plainText(x.text)}</span>
                    <button type="button" class="note-link" onClick={() => openLink(itemLink(notes[x.note_id], x))}>
                      <Icon name="note" size={14} />{title(notes[x.note_id])}
                    </button>
                  </span>
                </div>
              </li>
            ))}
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
