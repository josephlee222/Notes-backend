// A note's rendered Markdown, with checklist items the user can tick (saved through ui_toggle_task) and links
// that open through the host. Shared by the note card and the previews inside a list card.
import { useLayoutEffect, useMemo, useRef } from 'preact/hooks';
import { callTool, openLink, tellModel } from '../bridge';
import { renderNote } from '../markdown';

export function NoteBody({ note, canEdit, imageOrigin, onSaved, onError, change, bodyRef }) {
  const pending = useRef(new Set());
  const own = useRef();
  const el = bodyRef || own;
  const { html, ticks } = useMemo(() => renderNote(note.content, { imageOrigin }), [note.content, imageOrigin]);
  const changed = change?.lines;
  const editable = canEdit && ticks && note.offset === 0;

  // Mark the blocks this call changed (once: a later tick re-renders without the mark).
  useLayoutEffect(() => {
    changedSections(el.current, changed).forEach((s) => s.classList.add('changed'));
  }, [html]); // eslint-disable-line react-hooks/exhaustive-deps

  const onClick = async (e) => {
    const a = e.target.closest('a[href]');
    if (a) {
      e.preventDefault();
      openLink(a.href);
      return;
    }
    const tick = e.target.closest('.tick');
    if (!tick || !editable) return;
    const i = Number(tick.dataset.i);
    if (pending.current.has(i)) return;
    const checked = tick.getAttribute('aria-checked') !== 'true';
    const line = ticks[i];
    const text = note.content.split('\n')[line];
    const li = tick.closest('li');
    // Show it at once; the saved note replaces it when the server answers.
    const set = (on) => { tick.setAttribute('aria-checked', on ? 'true' : 'false'); li?.classList.toggle('done', on); };
    set(checked);
    tick.classList.add('pending');
    pending.current.add(i);
    try {
      const res = await callTool('ui_toggle_task', { note_id: note.id, line, text, checked });
      const saved = res.structuredContent?.note;
      if (saved) onSaved?.(saved);
      const item = text.replace(/^\s*(?:>\s*)*(?:[-*+]|\d+[.)])\s+\[[ xX]\]\s*/, '').trim();
      tellModel(`In the Notes card the user ${checked ? 'ticked' : 'unticked'} "${item}" in the note "${note.title || 'Untitled'}" (id ${note.id}). It is saved.`);
    } catch (err) {
      set(!checked);
      onError?.(err.message);
    } finally {
      tick.classList.remove('pending');
      pending.current.delete(i);
    }
  };

  const onKey = (e) => {
    if ((e.key === ' ' || e.key === 'Enter') && e.target.classList?.contains('tick')) {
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
