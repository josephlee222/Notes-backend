// The note card (get_note, create_note, append_to_note, replace_in_note, update_note): title, labels and
// status, the note itself with tickable checklists, what the AI just changed, and a way into the Notes app. A tap on
// a [[link]] to another note opens that one in the same card, with a way back.
import { useEffect, useLayoutEffect, useRef, useState } from 'preact/hooks';
import { callTool, openLink, requestDisplayMode } from '../bridge';
import { ago, editedAt, overdue, when } from '../format';
import { applyHostContext, hostContext, onHostContext } from '../host';
import { Button, Chip, Icon, IconButton, LabelChip, useSnackbar } from '../kit';
import { bare } from '../markdown';
import { NoteBody, changedSections, newer } from './NoteBody';

const COLLAPSED = 420; // px of note shown inline before "Show more"

const CHANGE_TEXT = {
  created: (by) => `Created by ${by}`,
  appended: (by) => `${by} added to this note`,
  replaced: (by) => `${by} edited this note`,
  updated: (by) => `${by} rewrote this note`,
  conflict: () => 'Not saved: the note changed since it was read',
};

export function NoteMeta({ note, labelColors }) {
  const bits = [];
  if (note.pinned) bits.push(<Chip key="pin" icon="pin">Pinned</Chip>);
  if (note.reminder_at) {
    bits.push(<Chip key="rem" icon="reminder" tone={overdue(note.reminder_at) ? 'late' : undefined} title={note.repeats && `Repeats ${note.repeats}`}>
      {`${when(note.reminder_at)}${note.repeats ? ' · repeats' : ''}`}
    </Chip>);
  }
  if (note.shared) {
    bits.push(<Chip key="sh" icon="people" title={note.shared.can_edit ? 'You can edit' : 'View only'}>{`${note.shared.by}${note.shared.can_edit ? '' : ' · view only'}`}</Chip>);
  }
  if (note.archived) bits.push(<Chip key="arc" icon="archive">Archived</Chip>);
  if (note.template) bits.push(<Chip key="tpl" icon="note">Template</Chip>);
  for (const l of note.labels || []) bits.push(<LabelChip key={`l:${l}`} name={l} color={labelColors?.[l]} />);
  return bits.length ? <div class="meta">{bits}</div> : null;
}

// Opens the note at the first changed line, so the person lands on what the AI just did.
const openHref = (link, change) => (change?.lines && change.kind !== 'conflict' ? `${link}&line=${change.lines[0]}` : link);

export function NoteCard({ data }) {
  // The note of this call and, after it, the linked notes opened from it: each with its own payload, whether it is
  // shown in full (expanded), from which side it came in (from), and how far it was scrolled (y) when the link to
  // the next one (opened) was tapped.
  const [trail, setTrail] = useState([data]);
  const view = trail.at(-1);
  const { note, change, expanded } = view;
  const [mode, setMode] = useState(hostContext().displayMode || 'inline');
  const [frame, setFrame] = useState({ full: 0, offset: 0 });
  const [snack, showSnack] = useSnackbar();
  const body = useRef();
  const back = useRef();
  const asked = useRef(0);
  const fullscreenOk = (hostContext().availableDisplayModes || []).includes('fullscreen');

  useEffect(() => onHostContext((c) => c.displayMode && setMode(c.displayMode)), []);
  useEffect(() => setTrail([data]), [data]);
  useLayoutEffect(() => {
    if (full) scrollTo(0, view.y || 0);
    // The keyboard goes on where the person is: at the way back, or at the link they came from.
    const link = view.from === 'back' && body.current.querySelector(`a[data-note="${CSS.escape(view.opened)}"]`);
    (link || back.current)?.focus({ preventScroll: true });
  }, [trail.length]); // eslint-disable-line react-hooks/exhaustive-deps

  // A saved tick, from whichever note it was in. What the AI changed stays marked as long as the text around the
  // ticks is the same; after other changes its lines may have moved.
  const saved = (next) => setTrail((all) => all.map((v) => (v.note.id === next.id
    ? { ...v, note: newer(v.note, next), change: bare(v.note.content) === bare(next.content) ? v.change : null }
    : v)));
  const expand = () => setTrail((all) => [...all.slice(0, -1), { ...all.at(-1), expanded: !expanded }]);

  const openNote = async (id, link) => {
    const mine = ++asked.current;
    link.classList.add('pending');
    try {
      const r = await callTool('ui_open_note', { note_id: id });
      if (mine !== asked.current) return; // another link was tapped since
      setTrail((all) => [...all.slice(0, -1), { ...all.at(-1), y: scrollY, opened: id }, { ...r.structuredContent, from: 'next' }]);
    } catch (e) {
      showSnack(e.message, { label: 'Open in Notes', run: () => openLink(link.href) });
    } finally {
      link.classList.remove('pending');
    }
  };
  const goBack = () => {
    asked.current++;
    setTrail((all) => [...all.slice(0, -2), { ...all.at(-2), from: 'back' }]);
  };

  // How tall the note is, and where the collapsed window should sit: on the change when it is further down.
  useLayoutEffect(() => {
    const el = body.current;
    if (!el) return undefined;
    const measure = () => {
      const full = el.scrollHeight;
      let offset = 0;
      const first = changedSections(el, change?.lines)[0];
      if (first && full > COLLAPSED + 48 && first.offsetTop > COLLAPSED * 0.55) {
        offset = Math.min(Math.max(0, first.offsetTop - 64), full - COLLAPSED);
      }
      setFrame((f) => (f.full === full && f.offset === offset ? f : { full, offset }));
    };
    measure();
    const ro = new ResizeObserver(measure);
    ro.observe(el);
    return () => ro.disconnect();
  }, [note, change]);

  const full = mode === 'fullscreen';
  const long = frame.full > COLLAPSED + 48;
  const open = full || expanded || !long;
  const offset = open ? 0 : frame.offset;
  const viewH = open ? frame.full : COLLAPSED;
  const by = change?.by || 'The AI app';
  const swap = view.from ? ` swap-${view.from}` : '';

  const toggleFull = async () => {
    try {
      // Some hosts answer without a host-context-changed notice, so apply the new mode here too (it sets the
      // full-screen layout and safe-area spacing in app.css).
      const next = await requestDisplayMode(full ? 'inline' : 'fullscreen');
      applyHostContext({ displayMode: next });
      setMode(next);
    } catch { /* the host said no: stay as we are */ }
  };

  return (
    <article class={`card note-card${note.color ? ` tint-${note.color}` : ''}${full ? ' is-full' : ''}`}>
      {change && CHANGE_TEXT[change.kind] && (
        <div class={`banner${change.kind === 'conflict' ? ' warn' : ''}`}>
          <Icon name={change.kind === 'conflict' ? 'warning' : 'sparkle'} size={18} />
          <span>{CHANGE_TEXT[change.kind](by)}</span>
        </div>
      )}
      {trail.length > 1 && (
        <button ref={back} type="button" class="back" title="Back" onClick={goBack}>
          <Icon name="chevronLeft" />
          <span>{trail.at(-2).note.title || 'Untitled'}</span>
        </button>
      )}
      <header key={trail.length} class={`note-head${swap}`}>
        <h1 class="title">{note.title || 'Untitled'}</h1>
        <NoteMeta note={note} labelColors={view.label_colors} />
      </header>

      <div
        class={`note-window${open ? ' open' : ''}${offset ? ' fade-top' : ''}${!open && offset + COLLAPSED < frame.full ? ' fade-bottom' : ''}`}
        style={full || !frame.full ? undefined : `height:${viewH}px`}
      >
        <div key={trail.length} class={`note-scroll${swap}`} style={offset ? `transform:translateY(${-offset}px)` : undefined}>
          {note.content.trim()
            ? <NoteBody bodyRef={body} note={note} canEdit={view.can_edit} imageOrigin={view.image_origin} change={change}
                onSaved={saved} onError={(m) => showSnack(m)} onNote={openNote} />
            : <p class="empty-note" ref={body}>This note is empty.</p>}
          {note.truncated && (
            <p class="truncated">Showing {note.content.length.toLocaleString()} of {note.length.toLocaleString()} characters. Open the note to read the rest.</p>
          )}
        </div>
      </div>

      {long && !full && (
        <button type="button" class="more" aria-expanded={!!expanded} onClick={expand}>
          <span>{expanded ? 'Show less' : offset ? 'Show whole note' : 'Show more'}</span>
          <Icon name="expand" size={18} className={expanded ? 'flip' : ''} />
        </button>
      )}

      <footer class="note-foot">
        <span class="time" title={editedAt(note)}>{note.in_trash ? 'In the trash' : `Edited ${ago(editedAt(note))}`}</span>
        <span class="grow" />
        {fullscreenOk && <IconButton icon={full ? 'fullscreenExit' : 'fullscreen'} label={full ? 'Exit full screen' : 'Full screen'} onClick={toggleFull} />}
        <Button variant="tonal" icon="openInNew" onClick={() => openLink(openHref(note.link, change))}>Open in Notes</Button>
      </footer>
      {snack}
    </article>
  );
}
