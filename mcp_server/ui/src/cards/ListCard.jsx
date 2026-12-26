// A list of notes (search_notes, list_notes, find_note, get_notes): tap a note to read it in place, tick its
// checklists, open it in Notes or hand it to the chat; more pages load in the card.
import { useEffect, useState } from 'preact/hooks';
import { callTool, can, openLink, sendMessage, tellModel } from '../bridge';
import { ago, editedAt, plural } from '../format';
import { Button, Icon, LabelChip, Lines, Reveal, useSnackbar } from '../kit';
import { NoteBody, newer } from './NoteBody';

const FIRST = 6;
const PAGE = 10;

function Progress({ tasks }) {
  if (!tasks) return null;
  const pct = tasks.total ? tasks.done / tasks.total : 0;
  const c = 2 * Math.PI * 7;
  return (
    <span class={`progress${tasks.done === tasks.total ? ' all' : ''}`} title={`${tasks.done} of ${tasks.total} done`}>
      <svg viewBox="0 0 18 18" width="16" height="16" aria-hidden="true">
        <circle cx="9" cy="9" r="7" class="track" />
        <circle cx="9" cy="9" r="7" class="fill" stroke-dasharray={`${c * pct} ${c}`} transform="rotate(-90 9 9)" />
      </svg>
      {tasks.done}/{tasks.total}
    </span>
  );
}

function Item({ item, index, labelColors, open, onToggle, showSnack }) {
  const [full, setFull] = useState(null); // the note card payload, loaded on first open
  const [error, setError] = useState(null);

  useEffect(() => {
    if (!open || full || item.locked) return;
    setError(null);
    callTool('ui_open_note', { note_id: item.id })
      .then((r) => setFull(r.structuredContent))
      .catch((e) => setError(e.message));
  }, [open]); // eslint-disable-line react-hooks/exhaustive-deps

  const use = async () => {
    const title = item.title || 'Untitled';
    await tellModel(`In the Notes card the user picked the note "${title}" (id ${item.id}).`);
    try {
      await sendMessage(`Let's use my note "${title}".`);
    } catch {
      showSnack('Couldn’t send that to the chat');
    }
  };

  const shown = item.labels.slice(0, 2);
  return (
    <li class={`item${open ? ' open' : ''}${item.color ? ` tint-${item.color}` : ''}`} style={`--i:${Math.min(index, 8)}`}>
      <button type="button" class="row" aria-expanded={open} onClick={item.locked ? () => openLink(item.link) : onToggle}>
        <span class="row-main">
          <span class="row-title">
            {item.locked && <Icon name="lock" size={16} />}
            {item.locked ? 'Locked note' : item.title || 'Untitled'}
          </span>
          {!item.locked && item.snippet && <span class="snippet">{item.snippet}</span>}
          <span class="row-meta">
            {item.pinned && <Icon name="pin" size={15} />}
            {item.shared && <Icon name="people" size={15} />}
            {item.reminder_at && <Icon name="reminder" size={15} />}
            <Progress tasks={item.tasks} />
            {shown.map((l) => <LabelChip key={l} name={l} color={labelColors?.[l]} />)}
            {item.labels.length > shown.length && <span class="more-labels">+{item.labels.length - shown.length}</span>}
          </span>
        </span>
        <span class="row-side">
          <span class="time">{ago(editedAt(item))}</span>
          {!item.locked && <Icon name="expand" size={20} className={`chev${open ? ' flip' : ''}`} />}
          {item.locked && <Icon name="openInNew" size={18} className="chev" />}
        </span>
      </button>
      {!item.locked && (
        <Reveal open={open}>
          <div class="preview">
            {!full && !error && <Lines widths={['94%', '81%', '88%', '60%']} />}
            {error && <p class="err-line"><Icon name="error" size={18} />{error}</p>}
            {full && (
              <>
                <div class="preview-body">
                  <NoteBody note={full.note} canEdit={full.can_edit} imageOrigin={full.image_origin}
                    onSaved={(n) => setFull((f) => ({ ...f, note: newer(f.note, n) }))} onError={(m) => showSnack(m)} />
                </div>
                {full.note.truncated && <p class="truncated">Open the note to read the rest.</p>}
              </>
            )}
            <div class="actions">
              {can('message') && <Button icon="chat" onClick={use}>Use this note</Button>}
              <Button variant="tonal" icon="openInNew" onClick={() => openLink(item.link)}>Open in Notes</Button>
            </div>
          </div>
        </Reveal>
      )}
    </li>
  );
}

export function ListCard({ data }) {
  const [items, setItems] = useState(data.items);
  const [more, setMore] = useState(data.more);
  const [total, setTotal] = useState(data.total);
  const [colors, setColors] = useState(data.label_colors || {});
  const [openId, setOpenId] = useState(data.items.length === 1 ? data.items[0].id : null);
  const [loading, setLoading] = useState(false);
  const [shown, setShown] = useState(FIRST); // a short list in the chat; the rest one tap away
  const [snack, showSnack] = useSnackbar();

  useEffect(() => {
    setItems(data.items); setMore(data.more); setTotal(data.total); setColors(data.label_colors || {});
  }, [data]);

  const hidden = items.length - shown;
  const loadMore = async () => {
    if (hidden > 0) { setShown((n) => n + PAGE); return; }
    setLoading(true);
    try {
      const r = await callTool('ui_list_notes', more);
      const page = r.structuredContent;
      setItems((cur) => [...cur, ...page.items.filter((n) => !cur.some((c) => c.id === n.id))]);
      setShown((n) => n + PAGE);
      setMore(page.more);
      setTotal(page.total);
      setColors((c) => ({ ...c, ...page.label_colors }));
    } catch (e) {
      showSnack(e.message);
    } finally {
      setLoading(false);
    }
  };

  return (
    <section class="card list-card">
      <header class="list-head">
        <h1 class="title">{data.heading || 'Notes'}</h1>
        <span class="count">{plural(total, 'note')}</span>
      </header>
      {items.length ? (
        <ul class="items">
          {items.slice(0, shown).map((it, i) => (
            <Item key={it.id} item={it} labelColors={colors} open={openId === it.id} showSnack={showSnack}
              index={Math.max(0, i - (shown > FIRST ? shown - PAGE : 0))} onToggle={() => setOpenId((cur) => (cur === it.id ? null : it.id))} />
          ))}
        </ul>
      ) : (
        <div class="empty">
          <Icon name="searchOff" size={36} />
          <p>No notes found</p>
        </div>
      )}
      {(hidden > 0 || more) && (
        <div class="list-foot">
          <Button variant="outlined" busy={loading} disabled={loading} onClick={loadMore}>
            {loading ? 'Loading…' : `Show ${Math.min(PAGE, total - shown)} more`}
          </Button>
        </div>
      )}
      {snack}
    </section>
  );
}
