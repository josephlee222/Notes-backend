// A note's rendered Markdown, with checklist items the user can tick (saved through ui_toggle_task) and links
// that open through the host. Shared by the note card and the previews inside a list card.
import { useLayoutEffect, useMemo, useReducer, useRef } from 'preact/hooks';
import { callTool, openLink, tellModel } from '../bridge';
import { isEnter } from '../keys';
import { isTicked, markLine, renderNote, taskLines } from '../markdown';

/** The newer of two answers with the same note: with several ticks under way they can come in any order. */
export const newer = (a, b) => (b.updated_at < a.updated_at ? a : b);

/**
 * The note as the person sees it: its text as the server last gave it, with the ticks that are still on their way
 * put on top. saving: [{ line, raw, checked }]. When the note changed meanwhile an item is found again like the
 * server does: the same line, else the nearest one that reads the same. Returns { lines, on: line -> its tick }.
 */
function withTicks(content, saving) {
  const lines = content.split('\n');
  const on = new Map();
  for (const s of saving) {
    let line = -1;
    for (const i of taskLines(content)) {
      if (markLine(lines[i], true) !== markLine(s.raw, true) || on.has(i)) continue;
      if (line < 0 || Math.abs(i - s.line) < Math.abs(line - s.line)) line = i;
    }
    if (line < 0) continue;
    lines[line] = markLine(lines[line], s.checked);
    on.set(line, s);
  }
  return { lines, on };
}

/** onNote(id, link): a [[link]] to another note was tapped (without it the note opens in Notes). */
export function NoteBody({ note, canEdit, imageOrigin, onSaved, onError, onNote, change, bodyRef }) {
  const saving = useRef([]);
  const [, redraw] = useReducer((n) => n + 1, 0);
  const own = useRef();
  const el = bodyRef || own;
  const { html, ticks } = useMemo(() => renderNote(note.content, {
    imageOrigin, links: note.links, link: (id) => note.link.replace(note.id, id),
  }), [note, imageOrigin]);
  const { lines, on } = withTicks(note.content, saving.current);
  const changed = change?.lines;
  const editable = canEdit && ticks && note.offset === 0;

  // Mark the blocks this call changed. Ticks leave the page as it is, so the marks stay.
  useLayoutEffect(() => {
    changedSections(el.current, changed).forEach((s) => s.classList.add('changed'));
  }, [html]); // eslint-disable-line react-hooks/exhaustive-deps

  // Which items are ticked is set on the page, not in the HTML: drawing the note again would cut off the animation
  // of a tick and take the keyboard focus away.
  useLayoutEffect(() => {
    if (!ticks) return;
    el.current.querySelectorAll('.tick').forEach((tick, i) => {
      const done = isTicked(lines[ticks[i]]);
      tick.setAttribute('aria-checked', String(done));
      tick.classList.toggle('pending', on.has(ticks[i]));
      tick.closest('li')?.classList.toggle('done', done);
    });
  });

  // Shown at once and saved on the side. A tap on an item that is still being saved counts too: it is saved next.
  const toggle = async (line) => {
    const busy = on.get(line);
    if (busy) {
      busy.checked = !busy.checked;
      redraw();
      return;
    }
    const s = { line, raw: lines[line], checked: !isTicked(lines[line]) };
    saving.current.push(s);
    redraw();
    try {
      let saved;
      do {
        saved = s.checked;
        const res = await callTool('ui_toggle_task', { note_id: note.id, line, text: s.raw, checked: saved });
        s.raw = markLine(s.raw, saved);
        if (res.structuredContent?.note) onSaved?.(res.structuredContent.note);
      } while (s.checked !== saved);
      const item = s.raw.replace(/^[^[]*\[.\]\s*/, '').trim();
      tellModel(`In the Notes card the user ${saved ? 'ticked' : 'unticked'} "${item}" in the note "${note.title || 'Untitled'}" (id ${note.id}). It is saved.`);
    } catch (err) {
      onError?.(err.message);
      // Most often the item was changed somewhere else: show the note as it is now.
      callTool('ui_open_note', { note_id: note.id }).then((r) => onSaved?.(r.structuredContent.note), () => {});
    } finally {
      saving.current = saving.current.filter((x) => x !== s);
      redraw();
    }
  };

  const onClick = (e) => {
    const a = e.target.closest('a[href]');
    if (a) {
      e.preventDefault();
      if (a.dataset.note && onNote) onNote(a.dataset.note, a);
      else openLink(a.href);
      return;
    }
    const tick = e.target.closest('.tick');
    if (tick && editable) toggle(ticks[tick.dataset.i]);
  };

  const onKey = (e) => {
    if ((e.key === ' ' || isEnter(e)) && e.target.classList?.contains('tick')) {
      e.preventDefault();
      onClick(e);
    }
  };

  return (
    <div
      ref={el}
      class={`md${editable ? ' can-tick' : ''}`}
      onClick={onClick}
      onKeyDown={onKey}
      dangerouslySetInnerHTML={{ __html: editable ? html.replaceAll('class="tick"', 'class="tick" tabindex="0"') : html }}
    />
  );
}

/** Sections of a rendered note that overlap the changed lines. */
export function changedSections(el, lines) {
  if (!el || !lines) return [];
  return [...el.querySelectorAll('section[data-from]')].filter((s) => Number(s.dataset.from) <= lines[1] && Number(s.dataset.to) >= lines[0]);
}
