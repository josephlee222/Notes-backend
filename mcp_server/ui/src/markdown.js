// Note Markdown to safe HTML for a card. GitHub-flavoured like the web app (line breaks kept, raw HTML shown as
// text), cleaned with DOMPurify, then touched up: checklist ticks, due-date chips, links to other notes, attachments,
// images only from Notes' own uploads, and each top-level block tagged with the note lines it came from so a card
// can point at what changed.
import DOMPurify from 'dompurify';
import { Marked } from 'marked';
import cjkFriendly from 'marked-cjk-friendly';
import { dueLabel, today } from './format';

// Same rules as the server (app/tasks.py) and the web app's Tasks page (src/tasks.js).
const TASK = /^(\s*(?:>\s*)*)([-*+]|\d+[.)])\s+\[( |x|X)\](\s+|$)(.*)$/;
const FENCE = /^\s*(?:>\s*)*(```|~~~)/;
const DUE = /\s*(?:📅\s*|\bdue:\s*)(\d{4}-\d{2}-\d{2})\b/g;

// Settings at the top of a note ("title: x" between two lines of dashes), as in src/markdown/frontMatter.js of the web app.
const SETTINGS = /^---[ \t]*\r?\n(?=[^\s#:-])(?:(?:[^\s#:\]}-](?:[^\r\n:]|:(?![ \t\r\n]))*:(?=[ \t\r\n])[^\r\n]*|- [^\r\n]*|[ \t]+\S[^\r\n]*|#[^\r\n]*|[\]}][^\r\n]*)\r?\n)+---[ \t]*(?=\r?\n|$)/;

const escape = (s) => s.replace(/[&<>"']/g, (c) => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' })[c]);

/** Each line outside code blocks: fn(text, number from 0). */
function eachLine(content, fn) {
  let fence = false;
  content.split('\n').forEach((raw, i) => {
    if (FENCE.test(raw)) fence = !fence;
    else if (!fence) fn(raw, i);
  });
}

/** Line numbers (from 0) of checklist items outside code blocks, in reading order. */
export function taskLines(content) {
  const out = [];
  eachLine(content, (raw, i) => { if (TASK.test(raw)) out.push(i); });
  return out;
}

export const isTicked = (raw) => /^[^[]*\[[xX]\]/.test(raw || '');
export const markLine = (raw, done) => raw.replace(/\[( |x|X)\]/, done ? '[x]' : '[ ]');

/** The note's text without its ticks: two texts with the same one differ in nothing but ticks. */
export const bare = (content) => content.replace(/\[[xX]\]/g, '[ ]');

// ---- what marked doesn't know ----------------------------------------------------------------------
// About the note being rendered: { links, link } for [[links]], and its footnotes (name -> number, 0 until first used).
let ctx;

// Where the next one starts, for the kinds that marked wouldn't stop at by itself (in a line it stops at every "[").
// A block starts after the line break that was looked for.
const startsAt = (pattern) => (s) => {
  const m = pattern.exec(s);
  return m ? m.index + (m[0][0] === '\n' ? 1 : 0) : undefined;
};

const extensions = [
  { // [[Title]] or [[Title|shown text]]: a link when the server found the note, else plain text.
    name: 'wiki', level: 'inline',
    tokenizer(s) {
      const m = /^\[\[([^\]\n|]{1,300})(?:\|([^\]\n]{1,300}))?\]\]/.exec(s);
      if (!m) return undefined;
      const target = m[1].trim();
      return { type: 'wiki', raw: m[0], id: Object.hasOwn(ctx.links, target) && ctx.links[target], text: (m[2] || target).trim() };
    },
    renderer: (t) => (t.id ? `<a href="${escape(ctx.link(t.id))}" data-note="${escape(t.id)}">${escape(t.text)}</a>` : escape(t.text)),
  },
  { // $maths$ stays as typed, in the code font. $5 and $10 are prices: the web app's rule (src/markdown/remarkMath.js).
    name: 'maths', level: 'inline', start: startsAt(/\$/),
    tokenizer(s) {
      const m = /^(\$\$?)[^\s$](?:[^$]*[^\s$])?\1(?!\d)/.exec(s);
      return m ? { type: 'maths', raw: m[0] } : undefined;
    },
    renderer: (t) => `<code>${escape(t.raw)}</code>`,
  },
  {
    name: 'mathsBlock', level: 'block', start: startsAt(/\n {0,3}\$\$[ \t]*\n/),
    tokenizer(s) {
      const m = /^ {0,3}\$\$[ \t]*\n(?:[^]*?\n)? {0,3}\$\$[ \t]*(?:\n+|$)/.exec(s);
      return m ? { type: 'mathsBlock', raw: m[0] } : undefined;
    },
    renderer: (t) => `<pre><code>${escape(t.raw.trim())}</code></pre>`,
  },
  { // Footnotes: a small number in the text, and the footnote itself small where it is written.
    name: 'footnote', level: 'inline',
    tokenizer(s) {
      const [raw, name] = /^\[\^([^\]\s]{1,100})\]/.exec(s) || [];
      if (!ctx.footnotes.has(name)) return undefined;
      if (!ctx.footnotes.get(name)) ctx.footnotes.set(name, 1 + Math.max(...ctx.footnotes.values()));
      return { type: 'footnote', raw, name };
    },
    renderer: (t) => `<sup>${ctx.footnotes.get(t.name)}</sup>`,
  },
  {
    name: 'footnoteText', level: 'block', start: startsAt(/\n {0,3}\[\^[^\]\s]{1,100}\]:/),
    tokenizer(s) {
      const m = /^ {0,3}\[\^([^\]\s]{1,100})\]:[ \t]*([^\n]*(?:\n(?: {2,}|\t)[^\n]+)*)(?:\n+|$)/.exec(s);
      if (!m) return undefined;
      const token = { type: 'footnoteText', raw: m[0], name: m[1], tokens: [] };
      this.lexer.inline(m[2], token.tokens);
      return token;
    },
    renderer(t) {
      return `<p><small><sup>${ctx.footnotes.get(t.name) || escape(t.name)}</sup> ${this.parser.parseInline(t.tokens)}</small></p>`;
    },
  },
];

const md = new Marked({ gfm: true, breaks: true });
// Bold next to Japanese, Chinese or Korean punctuation (**重要：**必ず読む), as the web app reads and writes it.
md.use(cjkFriendly());
md.use({
  extensions,
  renderer: {
    // A <br> is how a table cell holds several lines (as the web app writes them); any other tag shows as typed.
    html: ({ text }) => (/^<br\s*\/?>$/i.test(text.trim()) ? '<br>' : escape(text)),
    // Without marked's space after the box: the line through a finished item starts at its text.
    checkbox: ({ checked }) => `<input type="checkbox"${checked ? ' checked' : ''}>`,
  },
});

const TICK_SVG = '<svg viewBox="0 0 18 18" aria-hidden="true"><rect class="box" x="1.5" y="1.5" width="15" height="15" rx="3.5"/><path class="mark" d="M4.6 9.3l2.9 2.9 5.9-6.1"/></svg>';

function dueChips(root, doc) {
  const walker = doc.createTreeWalker(root, NodeFilter.SHOW_TEXT, {
    acceptNode: (n) => (n.parentElement?.closest('code, pre, a') ? NodeFilter.FILTER_REJECT : NodeFilter.FILTER_ACCEPT),
  });
  const nodes = [];
  while (walker.nextNode()) if (/📅|due:/.test(walker.currentNode.nodeValue)) nodes.push(walker.currentNode);
  for (const node of nodes) {
    const text = node.nodeValue;
    const frag = doc.createDocumentFragment();
    let last = 0;
    for (const m of text.matchAll(DUE)) {
      const chip = doc.createElement('span');
      // On a finished item the date is no longer late (app.css).
      chip.className = `due${m[1] < today() ? ' late' : m[1] === today() ? ' today' : ''}`;
      chip.textContent = ` ${dueLabel(m[1])}`; // the space is not seen, but read out and copied
      chip.title = m[1];
      frag.append(text.slice(last, m.index), chip);
      last = m.index + m[0].length;
    }
    frag.append(text.slice(last));
    node.replaceWith(frag);
  }
}

/**
 * { html, ticks } for a note. ticks: line numbers of the rendered checklist items in order, or null when the
 * rendered items can't be matched to note lines (then they stay read-only). With ticks the html doesn't say which
 * items are ticked: the card sets that on the page (NoteBody), so a tick never draws the note again.
 * links: the ids of linked notes by what stands in the [[link]]; link(id): the address of a note in Notes.
 */
export function renderNote(content, { imageOrigin = '', links = {}, link = () => '' } = {}) {
  ctx = { links, link, footnotes: new Map() };
  content = (content || '').replace(SETTINGS, (s) => s.replace(/[^\n]/g, '')); // (empty lines: the numbers stay right)
  const text = content.split('\n');
  eachLine(content, (raw, i) => {
    const footnote = /^ {0,3}\[\^([^\]\s]{1,100})\]:/.exec(raw);
    if (footnote) ctx.footnotes.set(footnote[1], 0);
    // The bar inside [[Title|shown text]] is not the end of a table cell.
    if (/^\s*\|/.test(raw)) text[i] = raw.replace(/(\[\[[^\]\n|\\]{1,300})\|([^\]\n]{1,300}\]\])/g, '$1\\|$2');
  });
  const tokens = md.lexer(text.join('\n'));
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
  const lines = taskLines(content);
  const boxes = [...frag.querySelectorAll('input[type="checkbox"]')];
  const ticks = boxes.length === lines.length ? lines : null;
  boxes.forEach((box, i) => {
    const done = !ticks && box.hasAttribute('checked');
    const b = doc.createElement('span');
    b.className = 'tick';
    b.setAttribute('role', 'checkbox');
    b.setAttribute('aria-checked', String(done));
    b.setAttribute('data-i', String(i));
    b.innerHTML = TICK_SVG;
    const li = box.closest('li');
    li?.classList.add('task');
    if (done) li?.classList.add('done');
    // The item's own words, apart from the items and blocks under it: only they are struck through.
    const words = doc.createElement('span');
    words.className = 'words';
    while (box.nextSibling && !/^(UL|OL|P|PRE|BLOCKQUOTE|TABLE|H\d)$/.test(box.nextSibling.nodeName)) words.append(box.nextSibling);
    b.setAttribute('aria-label', words.textContent.trim());
    box.replaceWith(b, words);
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

  dueChips(frag, doc);
  const box = doc.createElement('div');
  box.append(frag);
  return { html: box.innerHTML, ticks };
}
