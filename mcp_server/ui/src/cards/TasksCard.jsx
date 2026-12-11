// Tasks (list_tasks): checklist items across notes, grouped like the web app's Tasks page in the person's own
// day. Tick with undo, change a due date in place, quick add to the "Tasks" note, open an item's note.
import { useEffect, useMemo, useRef, useState } from 'preact/hooks';
import { callTool, openLink, tellModel } from '../bridge';
import { addDays, dayLabel, plainText, plural, taskGroup, today } from '../format';
import { Button, Icon, Reveal, Tick, useSnackbar } from '../kit';

const GROUPS = [
  ['overdue', 'Overdue'], ['today', 'Today'], ['tomorrow', 'Tomorrow'], ['week', 'Next 7 days'],
  ['later', 'Later'], ['none', 'No date'], ['done', 'Done'],
];
const FIRST = 8;
const PAGE = 20;

export const taskKey = (t) => `${t.note_id}:${t.line}`;
const markLine = (raw, done) => raw.replace(/\[( |x|X)\]/, done ? '[x]' : '[ ]');
const noteTitle = (note) => (note?.locked ? 'Locked note' : note?.title || 'Untitled');
export const itemLink = (note, t) => (note?.locked ? note.link : `${note.link}&line=${t.line}`);

/** Tick one item through the server, keeping its line in step so Undo can find it again. */
export async function tickTask(t, done) {
  await callTool('ui_toggle_task', { note_id: t.note_id, line: t.line, text: t.raw, checked: done });
  return { ...t, done, raw: markLine(t.raw, done) };
}

/** Quick picks plus a plain date field (pickers can't be opened from code inside a card's frame). */
export function DuePicker({ value, onPick, onClose }) {
  const t = today();
  const picks = [['Today', t], ['Tomorrow', addDays(t, 1)], ['Next week', addDays(t, 7)]];
  return (
    <div class="due-picker">
      {picks.map(([label, day]) => (
        <button key={label} type="button" class={`pick${value === day ? ' on' : ''}`} onClick={() => onPick(day)}>{label}</button>
      ))}
      <label class="pick date">
        <Icon name="event" size={16} />
        <input type="date" value={value || ''} aria-label="Pick a date" onChange={(e) => e.currentTarget.value && onPick(e.currentTarget.value)} />
      </label>
      {value && <button type="button" class="pick" onClick={() => onPick(null)}>No date</button>}
      <span class="grow" />
      <button type="button" class="pick ghost" onClick={onClose}>Cancel</button>
    </div>
  );
}

function TaskRow({ t, note, index, flash, editing, onTick, onEdit, onDue }) {
  const canEdit = !!note?.can_edit;
  const late = !t.done && t.due && t.due < today();
  return (
    <li class={`task-row${t.done ? ' done' : ''}${flash ? ' flash' : ''}`} style={`--i:${Math.min(index, 8)}`}>
      <div class="task-line">
        <Tick checked={t.done} pending={t.pending} disabled={!canEdit} label={plainText(t.text)} onToggle={() => onTick(t)} />
        <div class="task-main">
          <span class="task-text">{plainText(t.text)}</span>
          <span class="task-meta">
            {t.parent && <span class="under">{plainText(t.parent)} ›</span>}
            <button type="button" class="note-link" onClick={() => openLink(itemLink(note, t))} title="Open in Notes">
              <Icon name="note" size={14} />{noteTitle(note)}
            </button>
          </span>
        </div>
        {(t.due || canEdit) && (
          <button type="button" class={`due-btn${late ? ' late' : t.due === today() ? ' now' : ''}${t.due ? '' : ' empty'}`}
            disabled={!canEdit || t.done} aria-expanded={editing} onClick={onEdit}
            aria-label={t.due ? `Due ${dayLabel(t.due)}${canEdit ? ', change' : ''}` : 'Add a due date'}>
            <Icon name="event" size={15} />
            {t.due && <span>{dayLabel(t.due)}</span>}
          </button>
        )}
      </div>
      {canEdit && (
        <Reveal open={editing}>
          {editing && <DuePicker value={t.due} onPick={onDue} onClose={onEdit} />}
        </Reveal>
      )}
    </li>
  );
}

function QuickAdd({ onAdd }) {
  const [open, setOpen] = useState(false);
  const [text, setText] = useState('');
  const [due, setDue] = useState(null);
  const [picking, setPicking] = useState(false);
  const [busy, setBusy] = useState(false);
  const input = useRef();
  useEffect(() => { if (open) input.current?.focus(); }, [open]);
  const submit = async (e) => {
    e.preventDefault();
    if (!text.trim() || busy) return;
    setBusy(true);
    if (await onAdd(text.trim(), due)) { setText(''); setDue(null); setPicking(false); }
    setBusy(false);
    input.current?.focus();
  };
  if (!open) {
    return <button type="button" class="add-row" onClick={() => setOpen(true)}><Icon name="add" />Add a task</button>;
  }
  return (
    <form class="add-form" onSubmit={submit}>
      <div class="add-line">
        <input ref={input} class="add-input" value={text} maxLength={500} placeholder="New task" aria-label="New task"
          onInput={(e) => setText(e.currentTarget.value)} onKeyDown={(e) => e.key === 'Escape' && setOpen(false)} />
        <button type="button" class={`due-btn${due ? '' : ' empty'}`} aria-expanded={picking} onClick={() => setPicking(!picking)}
          aria-label={due ? `Due ${dayLabel(due)}, change` : 'Add a due date'}>
          <Icon name="event" size={15} />{due && <span>{dayLabel(due)}</span>}
        </button>
        <Button variant="filled" type="submit" busy={busy} disabled={!text.trim() || busy}>Add</Button>
      </div>
      <Reveal open={picking}>
        {picking && <DuePicker value={due} onPick={(d) => { setDue(d); setPicking(false); }} onClose={() => setPicking(false)} />}
      </Reveal>
    </form>
  );
}

export function TasksCard({ data }) {
  const [items, setItems] = useState(data.items);
  const [notes, setNotes] = useState(data.notes);
  const [total, setTotal] = useState(data.total);
  const [shown, setShown] = useState(FIRST);
  const [editing, setEditing] = useState(null);
  const [flash, setFlash] = useState(null);
  const [snack, showSnack] = useSnackbar();
  useEffect(() => { setItems(data.items); setNotes(data.notes); setTotal(data.total); }, [data]);

  // Grouped in the person's own day; ticked items stay where they were until the card is shown again, so a
  // tick never makes the list jump under the finger.
  const [order] = useState(() => new Map());
  const groups = useMemo(() => {
    const t = today();
    const by = new Map(GROUPS.map(([k]) => [k, []]));
    for (const it of items) {
      const k = taskKey(it);
      if (!order.has(k)) order.set(k, taskGroup(it.due, it.done, t));
      by.get(order.get(k)).push(it);
    }
    for (const list of by.values()) list.sort((a, b) => (a.due || '9999').localeCompare(b.due || '9999'));
    return GROUPS.map(([k, label]) => ({ k, label, items: by.get(k) })).filter((g) => g.items.length);
  }, [items]); // eslint-disable-line react-hooks/exhaustive-deps

  const replace = (old, next) => setItems((cur) => cur.map((x) => (taskKey(x) === taskKey(old) ? next : x)));

  const tick = async (t, done = !t.done, quiet = false) => {
    replace(t, { ...t, done, pending: true });
    try {
      const next = await tickTask(t, done);
      replace(t, next);
      const what = plainText(t.text);
      tellModel(`In the Notes tasks card the user ${done ? 'ticked' : 'unticked'} "${what}" in "${noteTitle(notes[t.note_id])}". It is saved.`);
      if (!quiet) showSnack(done ? `Done: ${what}` : `Not done: ${what}`, { label: 'Undo', run: () => tick(next, !done, true) });
    } catch (e) {
      replace(t, { ...t, pending: false });
      showSnack(e.message);
    }
  };

  const setDue = async (t, due) => {
    setEditing(null);
    if (due === t.due) return;
    const prev = t.due;
    replace(t, { ...t, due, pending: true });
    try {
      const r = await callTool('ui_set_task_due', { note_id: t.note_id, line: t.line, text: t.raw, due });
      const next = r.structuredContent.items[0];
      order.delete(taskKey(t)); // a new date is a deliberate move: let it find its group
      replace(t, next);
      setFlash(taskKey(next));
      tellModel(`In the Notes tasks card the user ${due ? `set "${plainText(t.text)}" due ${due}` : `cleared the due date of "${plainText(t.text)}"`}. It is saved.`);
      showSnack(due ? `Due ${dayLabel(due)}` : 'Due date cleared', { label: 'Undo', run: () => setDue(next, prev) });
    } catch (e) {
      replace(t, { ...t, pending: false });
      showSnack(e.message);
    }
  };

  const add = async (text, due) => {
    try {
      const r = await callTool('ui_add_task', { text, due });
      const { items: [it], notes: more } = r.structuredContent;
      setNotes((n) => ({ ...n, ...more }));
      setItems((cur) => [...cur, it]);
      setTotal((n) => n + 1);
      setShown((n) => n + 1);
      setFlash(taskKey(it));
      tellModel(`In the Notes tasks card the user added the task "${text}"${due ? ` due ${due}` : ''} to their Tasks note.`);
      return true;
    } catch (e) {
      showSnack(e.message);
      return false;
    }
  };

  const open = items.filter((t) => !t.done).length;
  let left = shown;
  let index = 0;
  return (
    <section class="card tasks-card">
      <header class="list-head">
        <h1 class="title">{data.heading || 'Tasks'}</h1>
        <span class="count">{total > items.length ? `${items.length} of ${total}` : plural(open, 'open task')}</span>
      </header>
      {groups.length ? groups.map((g) => {
        if (left <= 0) return null;
        const list = g.items.slice(0, left);
        left -= list.length;
        return (
          <section key={g.k} class={`group g-${g.k}`}>
            <h2 class="group-head">{g.label}<span class="n">{g.items.length}</span></h2>
            <ul class="tasks">
              {list.map((t) => (
                <TaskRow key={taskKey(t)} t={t} note={notes[t.note_id]} index={index++} flash={flash === taskKey(t)}
                  editing={editing === taskKey(t)} onTick={() => tick(t)} onDue={(d) => setDue(t, d)}
                  onEdit={() => setEditing((k) => (k === taskKey(t) ? null : taskKey(t)))} />
              ))}
            </ul>
          </section>
        );
      }) : (
        <div class="empty">
          <Icon name="taskAlt" size={36} />
          <p>{data.filters?.status === 'done' ? 'Nothing ticked off yet' : 'No open tasks'}</p>
        </div>
      )}
      {items.length > shown && (
        <div class="list-foot">
          <Button variant="outlined" onClick={() => setShown((n) => n + PAGE)}>Show {Math.min(PAGE, items.length - shown)} more</Button>
        </div>
      )}
      {data.can_write && <QuickAdd onAdd={add} />}
      <footer class="note-foot">
        <span class="time">{total > items.length ? 'Open Tasks to see them all' : ''}</span>
        <span class="grow" />
        <Button variant="tonal" icon="openInNew" onClick={() => openLink(data.tasks_link)}>Open Tasks</Button>
      </footer>
      {snack}
    </section>
  );
}
