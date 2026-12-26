// Note Markdown to safe HTML for a card. GitHub-flavoured like the web app (line breaks kept, raw HTML shown as
// text), cleaned with DOMPurify, then touched up: checklist ticks, due-date chips, [[wiki links]], attachments,
// images only from Notes' own uploads, and each top-level block tagged with the note lines it came from so a card
// can point at what changed.
import DOMPurify from 'dompurify';
import { Marked } from 'marked';
import { dueLabel } from './format';

// Same rules as the server (mcp_server/views.py) and the web app's Tasks page (src/tasks.js).
const TASK = /^(\s*(?:>\s*)*)([-*+]|\d+[.)])\s+\[( |x|X)\](\s+|$)(.*)$/;
const FENCE = /^\s*(?:>\s*)*(```|~~~)/;
const DUE = /(📅\s*|\bdue:\s*)(\d{4}-\d{2}-\d{2})\b/g;
const WIKI = /\[\[([^\]\n]{1,200})\]\]/g;

const escape = (s) => s.replace(/[&<>"']/g, (c) => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' })[c]);

const md = new Marked({ gfm: true, breaks: true });
// A <br> is how a table cell holds several lines (as the web app writes them); any other tag shows as typed.
md.use({ renderer: { html: ({ text }) => (/^<br\s*\/?>$/i.test(text.trim()) ? '<br>' : escape(text)) } });

/** Line numbers (from 0) of checklist items outside code blocks, in reading order. */
export function taskLines(content) {
  const out = [];
  let fence = false;
  content.split('\n').forEach((raw, i) => {
    if (FENCE.test(raw)) { fence = !fence; return; }
    if (!fence && TASK.test(raw)) out.push(i);
  });
  return out;
}

const TICK_SVG = '<svg viewBox="0 0 18 18" aria-hidden="true"><rect class="box" x="1.5" y="1.5" width="15" height="15" rx="3.5"/><path class="mark" d="M4.6 9.3l2.9 2.9 5.9-6.1"/></svg>';

function decorateText(root, doc) {
  const walker = doc.createTreeWalker(root, NodeFilter.SHOW_TEXT, {
    acceptNode: (n) => (n.parentElement?.closest('code, pre, a') ? NodeFilter.FILTER_REJECT : NodeFilter.FILTER_ACCEPT),
  });
  const nodes = [];
  while (walker.nextNode()) if (/📅|due:|\[\[/.test(walker.currentNode.nodeValue)) nodes.push(walker.currentNode);
  const today = new Date();
  const todayKey = `${today.getFullYear()}-${String(today.getMonth() + 1).padStart(2, '0')}-${String(today.getDate()).padStart(2, '0')}`;
  for (const node of nodes) {
    const text = node.nodeValue;
    const frag = doc.createDocumentFragment();
    let last = 0;
    const hits = [];
    for (const m of text.matchAll(DUE)) hits.push({ i: m.index, len: m[0].length, due: m[2] });
    for (const m of text.matchAll(WIKI)) hits.push({ i: m.index, len: m[0].length, wiki: m[1] });
    hits.sort((a, b) => a.i - b.i);
    for (const h of hits) {
      if (h.i < last) continue;
      frag.append(text.slice(last, h.i));
      const span = doc.createElement('span');
      if (h.due) {
        const done = node.parentElement?.closest('li.task')?.classList.contains('done');
        span.className = `due${!done && h.due < todayKey ? ' late' : ''}${!done && h.due === todayKey ? ' today' : ''}`;
        span.textContent = dueLabel(h.due);
        span.title = h.due;
      } else {
        span.className = 'wiki';
        span.textContent = h.wiki;
      }
      frag.append(span);
      last = h.i + h.len;
    }
    frag.append(text.slice(last));
    node.replaceWith(frag);
  }
}

/**
 * { html, ticks } for a note. ticks: line numbers of the rendered checklist items in order, or null when the
 * rendered items can't be matched to note lines (then they stay read-only).
 */
export function renderNote(content, { imageOrigin = '' } = {}) {
  const tokens = md.lexer(content || '');
  let line = 0;
  let html = '';
  for (const t of tokens) {
    const raw = t.raw || '';
    const from = line;
    line += (raw.match(/\n/g) || []).length;
    if (t.type === 'space') continue;
    const to = from + (raw.replace(/\n+$/, '').match(/\n/g) || []).length;
    const list = Object.assign([t], { links: tokens.links });
    html += `<section data-from="${from}" data-to="${to}">${md.parser(list)}</section>`;
  }

  const frag = DOMPurify.sanitize(html, {
    RETURN_DOM_FRAGMENT: true,
    FORBID_TAGS: ['style', 'form', 'button', 'iframe', 'video', 'audio', 'source', 'svg', 'math'],
    FORBID_ATTR: ['style', 'class', 'id'],
  });
  const doc = frag.ownerDocument;

  // Checklist items: the native boxes become our own animated ones, numbered in reading order.
  const lines = taskLines(content || '');
  const boxes = [...frag.querySelectorAll('input[type="checkbox"]')];
  const ticks = boxes.length === lines.length ? lines : null;
  boxes.forEach((box, i) => {
    const b = doc.createElement('span');
    b.className = 'tick';
    b.setAttribute('role', 'checkbox');
    b.setAttribute('aria-checked', box.hasAttribute('checked') ? 'true' : 'false');
    b.setAttribute('data-i', String(i));
    b.innerHTML = TICK_SVG;
    const li = box.closest('li');
    li?.classList.add('task');
    if (box.hasAttribute('checked')) li?.classList.add('done');
    box.replaceWith(b);
  });

  for (const a of frag.querySelectorAll('a[href]')) {
    const href = a.getAttribute('href');
    if (!/^https?:\/\//i.test(href)) { a.replaceWith(...a.childNodes); continue; }
    a.setAttribute('rel', 'noopener noreferrer');
    a.setAttribute('target', '_blank');
    if (/^attachment\b/i.test(a.getAttribute('title') || '')) {
      a.classList.add('attach');
      a.textContent = a.textContent.replace(/^📎\s*/, '');
    }
  }

  // Images load only from Notes' uploads (the card's CSP allows nothing else); others become a placeholder.
  for (const img of frag.querySelectorAll('img')) {
    const src = img.getAttribute('src') || '';
    if (imageOrigin && src.startsWith(`${imageOrigin}/uploads/`)) {
      if (!src.includes('?')) img.setAttribute('src', `${src}?w=960`);
      img.setAttribute('loading', 'lazy');
      img.setAttribute('decoding', 'async');
    } else {
      const ph = doc.createElement('span');
      ph.className = 'img-out';
      ph.textContent = img.getAttribute('alt') || 'Image';
      img.replaceWith(ph);
    }
  }

  for (const table of frag.querySelectorAll('table')) {
    const wrap = doc.createElement('div');
    wrap.className = 'table-wrap';
    table.replaceWith(wrap);
    wrap.append(table);
  }

  decorateText(frag, doc);
  const box = doc.createElement('div');
  box.append(frag);
  return { html: box.innerHTML, ticks };
}
