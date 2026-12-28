// Uses the cards the way a person does, in dev/host.html with a made-up Notes server, and checks what they show.
//   npm run build && npm run check                 all three engines (needs Playwright, like preview.mjs)
//   BROWSER=webkit npm run check -- ticks          one engine, only the checks with "ticks" in their name
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { createRequire } from 'node:module';

const engines = createRequire(import.meta.url)('playwright');
const html = readFileSync(process.env.CARDS || new URL('../dist/app.html', import.meta.url), 'utf8');
const only = process.argv[2] || '';
const wait = (ms) => new Promise((r) => setTimeout(r, ms));

// ---- what the server would answer ------------------------------------------------------------------
const answer = (card, data) => ({ content: [{ type: 'text', text: 'ok' }], structuredContent: { v: 1, card, label_colors: {}, ...data } });
const refuse = (text) => ({ isError: true, content: [{ type: 'text', text }] });
const link = (id) => `https://notes.test/note/${id}?from=ai`;
const ref = (title, more) => ({ title, link: link('n1'), color: null, labels: [], shared: null, can_edit: true, ...more });

let version = 0;
const noteCard = (id, title, content, links = {}) => answer('note', {
  note: { id, title, content, links, link: link(id), labels: [], offset: 0, length: content.length, truncated: false,
    updated_at: new Date(Date.UTC(2026, 11, 26) + (version += 1000)).toISOString(), edited_at: '2026-01-02T03:04:05Z' },
  can_edit: true, change: null, image_origin: 'https://notes.test' });

const task = (i, more) => ({ note_id: 'n1', line: i, raw: `- [ ] item ${i}`, text: `item ${i}`, due: null, done: false, parent: null, ...more });
const tasksCard = (items, more) => answer('tasks', { heading: 'Tasks', items, notes: { n1: ref('Trip') }, total: items.length,
  filters: { status: 'open' }, can_write: true, tasks_link: 'https://notes.test/tasks', ...more });
const added = (text, due) => tasksCard([task(7, { note_id: 'tasks', text, raw: `- [ ] ${text}`, due })], { notes: { tasks: ref('Tasks', { link: link('tasks') }) } });

const agendaCard = (start, end, reminders, more) => answer('agenda', { start, end, reminders, edits: [], tasks: [],
  notes: { n1: ref('Dentist'), n2: ref('Taxes') }, focus: null, can_write: true, calendar_link: 'https://notes.test/calendar', ...more });

// ---- the checks ------------------------------------------------------------------------------------
// Each gets show(tool, server, options): opens the card that server(tool, args) answers, and returns the frame.

const labels = (f) => f.locator('.task-text').allTextContents();
const ticks = (f) => f.locator('.tick').evaluateAll((all) => all.map((t) => (t.getAttribute('aria-checked') === 'true' ? 'x' : '_')).join(''));
// (WebKit writes "Mon, 28 Dec".)
const heading = async (f) => (await f.locator('.group-head').first().textContent()).replace(',', '');
const message = (f) => f.locator('.snackbar.show').textContent({ timeout: 3000 });

const checks = {
  async 'adding a task: button, Enter, and Enter that belongs to an input method'({ show }) {
    const calls = [];
    const f = await show('list_tasks', (name, a) => {
      if (name !== 'ui_add_task') return tasksCard([task(0)]);
      calls.push(a.text);
      return added(a.text, a.due);
    });
    await f.getByText('Add a task').click();
    const input = f.locator('.add-input');
    await input.fill('milk');
    await f.locator('.add-form .btn-filled').click();
    await f.getByText('milk', { exact: true }).waitFor();
    assert.equal(await input.inputValue(), '');
    await input.fill('eggs');
    await input.press('Enter');
    await f.getByText('eggs', { exact: true }).waitFor();
    // Choosing にほん -> 日本 with Enter: browsers say isComposing, Safari only the key code 229.
    await input.fill('日本');
    for (const init of [{ isComposing: true }, { keyCode: 229 }]) await input.dispatchEvent('keydown', { key: 'Enter', bubbles: true, ...init });
    await wait(200);
    assert.deepEqual(calls, ['milk', 'eggs']);
    assert.equal(await input.inputValue(), '日本');
  },

  async 'a new task shows at once, also in a long list'({ show }) {
    const f = await show('list_tasks', (name, a) => (name === 'ui_add_task' ? added(a.text, a.due) : tasksCard([...Array(30).keys()].map((i) => task(i)))));
    assert.equal((await labels(f)).length, 8);
    await f.getByText('Add a task').click();
    await f.locator('.add-input').fill('NEW');
    await f.locator('.add-input').press('Enter');
    await f.getByText('NEW', { exact: true }).waitFor();
    assert.deepEqual((await labels(f)).slice(7), ['item 7', 'NEW']);
    assert.match(await message(f), /Added to “Tasks”/);
    assert.equal(await f.locator('.count').textContent(), '31 open tasks');
    await f.locator('.list-foot button').click();
    await f.locator('.list-foot button', { hasText: 'Show 2 more' }).click();
    assert.equal((await labels(f)).length, 31);
  },

  async 'a due date typed with the keyboard is saved once the year is complete'({ show }) {
    const got = [];
    const f = await show('list_tasks', (name, a) => {
      if (name === 'ui_set_task_due') got.push(a.due);
      return tasksCard([task(0, a.due ? { due: a.due } : {})]);
    });
    await f.locator('.due-btn').click();
    // What Chromium reports while 2027 is typed.
    const field = f.locator('input[type=date]');
    for (const value of ['0002-02-10', '0020-02-10', '0202-02-10', '2027-02-10']) {
      await field.evaluate((e, v) => { e.value = v; e.dispatchEvent(new Event('change', { bubbles: true })); }, value);
    }
    await wait(200);
    assert.deepEqual(got, ['2027-02-10']);
  },

  async 'a new task the filter hides: a line says where it went'({ show, log }) {
    for (const [filters, text, shown] of [
      [{ status: 'open', label: 'trip' }, 'milk', false], [{ status: 'done' }, 'milk', false], [{ status: 'open', due_before: '2026-12-31' }, 'milk', false],
      [{ status: 'open', query: 'Pack  bags' }, 'milk', false], [{ status: 'all', query: 'MILK two' }, 'two litres of milk', true],
    ]) {
      const f = await show('list_tasks', (name, a) => (name === 'ui_add_task' ? added(a.text, a.due) : tasksCard([task(0)], { filters })));
      await f.getByText('Add a task').click();
      await f.locator('.add-input').fill(text);
      await f.locator('.add-input').press('Enter');
      const said = await message(f);
      assert.equal(await f.getByText(text, { exact: true }).count(), shown ? 1 : 0, JSON.stringify(filters));
      assert.equal(await f.locator('.count').textContent(), shown ? '2 open tasks' : '1 open task');
      assert.equal(/filtered/.test(said), !shown, said);
      if (shown) continue;
      await f.locator('.snack-act').click();
      await wait(100);
      assert.ok((await log()).some((l) => l.open === `${link('tasks')}&line=7`));
    }
  },

  async 'quick ticks stay put, whatever order the answers come in'({ show }) {
    for (const delays of [[700, 700, 700], [1500, 1000, 600]]) {
      let content = '- [ ] a\n- [ ] b\n- [ ] c';
      let n = 0;
      const f = await show('get_note', async (name, a) => {
        if (name !== 'ui_toggle_task') return noteCard('n1', 'Trip', content);
        content = content.split('\n').map((l, i) => (i === a.line && l === a.text ? l.replace(/\[.\]/, a.checked ? '[x]' : '[ ]') : l)).join('\n');
        const res = noteCard('n1', 'Trip', content);
        await wait(delays[n++]);
        return res;
      });
      await f.locator('.tick').first().evaluate((t) => { window.first = t; });
      const seen = [];
      for (const i of [0, 1, 2]) { await f.locator('.tick').nth(i).click(); seen.push(await ticks(f)); }
      for (let i = 0; i < 40; i++) { seen.push(await ticks(f)); await wait(50); }
      assert.deepEqual(seen.filter((t, i) => t !== seen[i - 1]), ['x__', 'xx_', 'xxx']);
      assert.equal(await f.locator('.tick.pending').count(), 0);
      // The page wasn't drawn again: the animation isn't cut off and the keyboard focus stays.
      assert.ok(await f.locator('.tick').first().evaluate((t) => t === window.first));
    }
  },

  async 'a refused tick goes back with a message, the others stay'({ show }) {
    let content = '- [ ] a\n- [ ] b';
    const f = await show('get_note', async (name, a) => {
      if (name !== 'ui_toggle_task') return noteCard('n1', 'Trip', content);
      await wait(a.line ? 700 : 1100);
      if (a.line) { content = content.replace('- [ ] b', '- [ ] b, changed on the phone'); return refuse('That item was changed'); }
      content = content.replace('- [ ] a', '- [x] a');
      return noteCard('n1', 'Trip', content);
    });
    await f.locator('.tick').nth(0).click();
    await f.locator('.tick').nth(1).click();
    assert.equal(await ticks(f), 'xx');
    assert.match(await message(f), /That item was changed/);
    assert.equal(await ticks(f), 'x_');
    await f.getByText('b, changed on the phone').waitFor(); // the card shows the note as it is now
    await wait(600);
    assert.equal(await ticks(f), 'x_');
  },

  async 'ticked by mistake: a second tap before the answer counts'({ show }) {
    const sent = [];
    let content = '- [ ] a';
    const f = await show('get_note', async (name, a) => {
      if (name !== 'ui_toggle_task') return noteCard('n1', 'Trip', content);
      sent.push([a.text, a.checked]);
      await wait(600);
      content = a.checked ? '- [x] a' : '- [ ] a';
      return noteCard('n1', 'Trip', content);
    });
    await f.locator('.tick').click();
    await f.locator('.tick').click();
    assert.equal(await ticks(f), '_');
    await wait(1500);
    assert.deepEqual(sent, [['- [ ] a', true], ['- [x] a', false]]);
    assert.equal(await ticks(f), '_');
  },

  async 'links between notes open in the card, with a way back'({ show, log }) {
    const trip = '- [ ] See [[Hotel|our hotel]]\n- [ ] [[Nowhere]] [[constructor]]\n\n| a | b |\n| - | - |\n| [[Hotel|the hotel]] | `[[Hotel]]` |';
    const f = await show('get_note', (name, a) => {
      if (name === 'ui_open_note' && a.note_id === 'n2') return noteCard('n2', 'Hotel', 'Room 12, see [[Gone]]', { Gone: 'n3' });
      if (name === 'ui_open_note') return refuse('Note not found');
      if (name === 'ui_toggle_task') return noteCard('n1', 'Trip', trip.replace('[ ]', '[x]'), { Hotel: 'n2' });
      return noteCard('n1', 'Trip', trip, { Hotel: 'n2' });
    });
    assert.deepEqual(await f.locator('.md a').allTextContents(), ['our hotel', 'the hotel']);
    assert.equal(await f.locator('.words').nth(1).textContent(), 'Nowhere constructor');
    assert.equal(await f.locator('td').nth(1).textContent(), '[[Hotel]]');
    await f.locator('.tick').first().click();
    await f.getByText('our hotel').click();
    await f.getByText('Room 12').waitFor();
    assert.equal(await f.locator('h1.title').textContent(), 'Hotel');
    await f.getByText('Gone').click();
    assert.match(await message(f), /Note not found/);
    await f.locator('.snack-act').click();
    await wait(100);
    assert.equal((await log()).find((l) => l.open)?.open, link('n3'));
    await f.getByRole('button', { name: 'Trip' }).click();
    await f.getByText('our hotel').waitFor();
    assert.equal(await ticks(f), 'x_');
    assert.equal(await f.locator('.back').count(), 0);
    assert.equal(await f.locator('a:focus').textContent(), 'our hotel'); // the keyboard goes on from the link
  },

  async 'footnotes, maths and finished items'({ show }) {
    const text = 'A *fact*[^src] at $5 and $10 with $a_1*b_1$[^2] and [^none].\n[^2]: second\n[^src]: the **source**\n\n'
      + '$$\nE = mc^2\n$$\n\n- [x] done 📅 2026-01-05\n  - [ ] open';
    const f = await show('get_note', () => noteCard('n1', 'Trip', text));
    assert.equal(await f.locator('.md p').first().textContent(), 'A fact1 at $5 and $10 with $a_1*b_1$2 and [^none].');
    assert.deepEqual(await f.locator('.md small').allTextContents(), ['2 second', '1 the source']);
    assert.deepEqual(await f.locator('.md code').allTextContents(), ['$a_1*b_1$', '$$\nE = mc^2\n$$']);
    const struck = (sel) => f.locator(sel).first().evaluate((e) => { let on = false; for (; e.closest('.md') !== e; e = e.parentElement) on ||= getComputedStyle(e).textDecorationLine === 'line-through'; return on; });
    assert.equal(await struck('li.done > .words'), true);
    assert.equal(await struck('li:not(.done) > .words'), false);
    assert.equal(await f.locator('li.done > .words').evaluate((e) => e.firstChild.nodeValue), 'done'); // no space to strike
    assert.deepEqual(await f.locator('section').evaluateAll((all) => all.map((s) => `${s.dataset.from}-${s.dataset.to}`)), ['0-0', '1-1', '2-2', '4-6', '8-9']);
  },

  async 'bold next to Japanese and Chinese punctuation'({ show }) {
    // What the web app writes since December 2026.
    const text = '**重要：**必ず読む、彼は**「明日」**と言った。~~（草稿）~~です *注：*中文\n\n2 ** 3 and 4**\n\n- [ ] **予約：**ホテル\n\n| **一、**二 |\n| - |\n| **（三）**四 |';
    const f = await show('get_note', () => noteCard('n1', 'Trip', text));
    const marked = (sel) => f.locator(`.md ${sel}`).allTextContents();
    assert.deepEqual([await marked('strong'), await marked('del'), await marked('em')], [['重要：', '「明日」', '予約：', '一、', '（三）'], ['（草稿）'], ['注：']]);
    assert.equal(await f.locator('.md p').nth(1).textContent(), '2 ** 3 and 4**');
  },

  async 'settings at the top of a note are not shown'({ show }) {
    const f = await show('get_note', () => noteCard('n1', 'Trip', '---\ntitle: Trip\ntags:\n  - travel\n---\n\nPack\n\n- [x] tent\n\n---\nNote: later\n\n---'));
    assert.deepEqual((await f.locator('.md section').allTextContents()).map((s) => s.trim()), ['Pack', 'tent', '', 'Note: later', '']);
    assert.deepEqual(await f.locator('section').evaluateAll((all) => all.map((s) => s.dataset.from)), ['6', '8', '10', '11', '13']);
    assert.equal(await ticks(f), 'x');
  },

  async 'a moved reminder takes the card to its week'({ show, log }) {
    let at = '2026-12-28T02:00:00Z'; // 10:00 in Singapore
    const f = await show('agenda', async (name, a) => {
      if (name === 'ui_set_reminder') { at = a.reminder_at; return answer('reminder', { note_id: 'n1', at }); }
      if (name === 'agenda') return agendaCard('2026-12-25T16:00:00Z', '2027-01-01T16:00:00Z', [{ note_id: 'n1', at }]);
      await wait(200);
      const inside = [{ note_id: 'n1', at }, { note_id: 'n2', at: '2027-02-11T01:00:00Z' }].filter((r) => r.at >= a.start && r.at < a.end);
      return agendaCard(a.start, a.end, inside);
    }, { timezoneId: 'Asia/Singapore', now: '2026-12-26T02:00:00Z' });
    const state = async () => [await f.locator('.count').textContent(), await heading(f), await f.locator('.wd.on').count(), await f.locator('.dot-r').count()];
    await f.locator('.wd').nth(2).click();
    assert.deepEqual(await state(), ['26 Dec – 1 Jan', 'Mon 28 Dec', 1, 1]);
    const field = f.locator('input[type=datetime-local]');
    const move = async (to) => { await f.getByRole('button', { name: 'Change reminder' }).click(); await field.fill(to); };
    await move('');
    assert.ok(await f.getByRole('button', { name: 'Save' }).isDisabled());
    await field.fill('2027-02-10T09:30');
    await f.getByRole('button', { name: 'Save' }).click();
    assert.match(await message(f), /Reminder moved to Wed,? 10 Feb, 0?9:30/);
    await wait(500);
    assert.deepEqual(await state(), ['6 – 12 Feb', 'Wed 10 Feb', 1, 2]); // the rest of that week too
    await f.locator('.snack-act').click();
    await wait(600);
    assert.deepEqual(await state(), ['26 Dec – 1 Jan', 'Mon 28 Dec', 1, 1]);
    await move('2026-12-29T08:00'); // the same week, with Enter
    await field.press('Enter');
    await wait(200);
    assert.equal((await state())[1], 'Tue 29 Dec');
    const calls = (await log()).filter((l) => l.call === 'ui_set_reminder').map((l) => l.args.reminder_at);
    assert.deepEqual(calls, ['2027-02-10T01:30:00.000Z', '2026-12-28T02:00:00Z', '2026-12-29T00:00:00.000Z']);
  },

  async 'a reminder that repeats: a row a day, and only the next one moves'({ show, log }) {
    const at = (day, hour = 1) => `2026-12-${day}T0${hour}:00:00Z`; // 9:00 in Singapore
    const later = [27, 28, 29].map((d) => at(d));
    const notes = { n1: ref('Pill', { repeats: 'every day', rule: 'FREQ=DAILY;…' }) };
    const rows = [{ note_id: 'n1', at: at(26) }, ...later.map((x) => ({ note_id: 'n1', at: x, later: true }))];
    const f = await show('agenda', (name, a) => (name === 'ui_set_reminder'
      ? answer('reminder', { note_id: 'n1', at: a.reminder_at, ...(a.reminder_at && { later }) })
      : agendaCard('2026-12-25T16:00:00Z', '2027-01-01T16:00:00Z', rows, { notes, focus: 'n1' })), { timezoneId: 'Asia/Singapore', now: '2026-12-26T00:00:00Z' });
    const edit = f.getByRole('button', { name: 'Change reminder' });
    const state = async () => [await heading(f), await f.locator('.dot-r').count(), await edit.count(), await f.locator('.ag-title small').allTextContents()];
    const said = ['Repeats every day'];
    assert.deepEqual(await state(), ['Today', 4, 1, said]);
    await f.locator('.wd').nth(2).click();
    assert.deepEqual(await state(), ['Mon 28 Dec', 4, 0, said]);
    assert.equal(await f.locator('.flash').count(), 0);
    await f.locator('.wd').first().click();
    await edit.click(); // later today, the other days stay
    await f.locator('input[type=datetime-local]').fill('2026-12-26T10:00');
    await f.getByRole('button', { name: 'Save' }).click();
    assert.match(await message(f), /Reminder moved to Today, 10:00/);
    assert.deepEqual(await state(), ['Today', 4, 1, said]);
    await edit.click(); // over and out
    await f.getByRole('button', { name: 'Clear' }).click();
    await f.getByText('Repeating reminder cleared').waitFor();
    assert.deepEqual(await state(), ['Today', 0, 0, []]);
    await f.locator('.snack-act').click();
    await edit.waitFor();
    assert.deepEqual(await state(), ['Today', 4, 1, said]);
    const calls = (await log()).filter((l) => l.call === 'ui_set_reminder').map((l) => l.args);
    assert.deepEqual(calls, [{ note_id: 'n1', reminder_at: '2026-12-26T02:00:00.000Z' }, { note_id: 'n1', reminder_at: null },
      { note_id: 'n1', reminder_at: '2026-12-26T02:00:00.000Z', reminder_repeat: 'FREQ=DAILY;…' }]);
    // On the note itself it is a word.
    const card = noteCard('n1', 'Pill', 'x');
    Object.assign(card.structuredContent.note, { reminder_at: at(26), repeats: 'every day' });
    const note = await show('get_note', () => card, { timezoneId: 'Asia/Singapore', now: '2026-12-26T00:00:00Z' });
    assert.match(await note.locator('.chip').first().textContent(), /^Today 0?9:00 · repeats$/);
  },

  async 'a day that was not asked for is loaded when it is chosen'({ show, log }) {
    // One day, with the tasks of a day more on either side, as the server answers "what's on today?".
    const pack = { tasks: [task(1, { text: 'pack', due: '2026-12-27' })] };
    let broken = true;
    const f = await show('agenda', async (name, a) => {
      if (name === 'agenda') return agendaCard('2026-12-25T16:00:00Z', '2026-12-26T16:00:00Z', [], pack);
      await wait(200);
      return broken ? refuse('No connection') : agendaCard(a.start, a.end, [{ note_id: 'n1', at: '2026-12-27T02:00:00Z' }], pack);
    }, { timezoneId: 'Asia/Singapore', now: '2026-12-26T02:00:00Z' });
    const day = f.locator('.ag-day');
    const rows = () => day.locator('.ag-title, .task-text').allTextContents();
    await day.getByText('Nothing on this day.').waitFor(); // today
    await f.locator('.wd').nth(3).click();
    await day.getByText('Loading…').waitFor();
    assert.match(await message(f), /No connection/);
    assert.equal(await day.getByText('Nothing on this day.').count(), 0);
    await f.locator('.wd').nth(1).click(); // half of it is here
    await wait(300);
    assert.deepEqual(await rows(), ['pack']);
    broken = false;
    await day.getByText('Load this day').click();
    await day.locator('.ag-title').waitFor();
    assert.deepEqual([await heading(f), await rows(), await day.getByText('Load this day').count()], ['Tomorrow', ['Dentist', 'pack'], 0]);
    await f.locator('.wd').nth(3).click(); // the whole week is here now
    await day.getByText('Nothing on this day.').waitFor();
    const calls = (await log()).filter((l) => l.call === 'ui_agenda').map((l) => l.args);
    assert.deepEqual(calls, Array(3).fill({ start: '2026-12-25T16:00:00.000Z', end: '2027-01-01T16:00:00.000Z' }));
  },

  async 'a reminder moves on a note they can only view, unless the app may not change anything'({ show }) {
    for (const can_write of [true, false]) {
      const notes = { n1: ref('Trip', { shared: { by: 'Ana', can_edit: false }, can_edit: false }) };
      const f = await show('agenda', () => agendaCard('2026-12-25T16:00:00Z', '2027-01-01T16:00:00Z',
        [{ note_id: 'n1', at: '2026-12-26T09:00:00Z' }], { notes, can_write }), { now: '2026-12-26T02:00:00Z' });
      await f.getByRole('button', { name: 'Trip' }).waitFor();
      assert.equal(await f.getByRole('button', { name: 'Change reminder' }).count(), can_write ? 1 : 0);
    }
  },

  async 'what is overdue stands above today'({ show, log }) {
    const at = (day, hour) => `2026-12-${day}T0${hour}:00:00Z`;
    const late = [...Array(7).keys()].map((i) => task(i, { text: `late ${i}`, due: `2026-12-1${i}` }));
    let reminders = [{ note_id: 'n1', at: at(24, 1) }, { note_id: 'n2', at: at(26, 1) }]; // two days ago, and 9:00 today
    const f = await show('agenda', async (name, a) => {
      if (name === 'ui_toggle_task') return tasksCard([]);
      if (name === 'ui_set_reminder') { reminders = [{ note_id: 'n1', at: a.reminder_at }, reminders[1]]; return answer('reminder', { note_id: 'n1', at: a.reminder_at }); }
      const today = name === 'agenda' || (a.start <= at(26, 2) && a.end > at(26, 2));
      return agendaCard(a.start || '2026-12-25T16:00:00Z', a.end || '2027-01-01T16:00:00Z', today ? reminders : [],
        today ? { tasks: [...late, task(9, { text: 'now', due: '2026-12-26' })], more_late: 12 } : {});
    }, { timezoneId: 'Asia/Singapore', now: at(26, 2) });
    const over = f.locator('.g-overdue');
    const rows = () => over.locator('.ag-title, .task-text').allTextContents();
    assert.deepEqual(await f.locator('.group-head').allTextContents(), ['Overdue20', 'Today']);
    assert.deepEqual(await rows(), ['Dentist', 'late 0', 'late 1', 'late 2', 'late 3']);
    assert.deepEqual([await over.locator('.ag-time').textContent(), await over.locator('.late').nth(1).textContent()], ['24 Dec', '10 Dec']);
    assert.deepEqual(await f.locator('.ag-day > ul').locator('.ag-title, .task-text').allTextContents(), ['Taxes', 'now']);
    await over.getByText('Show 3 more').click();
    assert.equal((await rows()).length, 8);
    await over.getByText('12 more in Notes.').waitFor();
    await over.locator('.tick').first().click(); // stays where it is, for the Undo
    assert.match(await message(f), /Done/);
    assert.deepEqual([(await rows()).length, await ticks(f)], [8, 'x_______']);
    // Another day of the week doesn't have it, nor does another week. Today has it again.
    await f.locator('.wd').nth(1).click();
    assert.equal(await over.count(), 0);
    await f.getByRole('button', { name: 'Next week' }).click();
    await wait(200);
    assert.equal(await over.count(), 0);
    await f.getByRole('button', { name: 'Today', exact: true }).click();
    await over.waitFor();
    // Moved to tomorrow, and back to where it was with Undo.
    await over.getByRole('button', { name: 'Change reminder' }).click();
    await f.locator('input[type=datetime-local]').fill('2026-12-27T09:30');
    await f.getByRole('button', { name: 'Save' }).click();
    await wait(300);
    assert.deepEqual([await heading(f), await f.locator('.ag-title').allTextContents()], ['Tomorrow', ['Dentist']]);
    await f.locator('.snack-act').click();
    await wait(300);
    assert.equal((await rows())[0], 'Dentist');
    assert.deepEqual((await log()).filter((l) => l.call === 'ui_set_reminder').map((l) => l.args.reminder_at), ['2026-12-27T01:30:00.000Z', at(24, 1)]);
  },

  async 'the colours are those of the chat app, whatever the device is set to'({ show }) {
    const cards = {
      get_note: () => { const c = noteCard('n1', 'Trip', '- [ ] Pack 📅 2026-01-05\n\n`code`'); c.structuredContent.note.color = 'amber'; return c; },
      agenda: () => agendaCard('2026-12-25T16:00:00Z', '2027-01-01T16:00:00Z', [{ note_id: 'n1', at: '2026-12-26T03:00:00Z' }]),
    };
    for (const [tool, card] of Object.entries(cards)) {
      const seen = {};
      for (const theme of ['light', 'dark']) {
        for (const device of ['light', 'dark']) {
          const f = await show(tool, card, { theme, device, now: '2026-12-26T02:00:00Z' });
          await wait(500); // (colours fade in)
          const all = await f.locator('.card, .card *').evaluateAll((list) => list.map((e) => {
            const s = getComputedStyle(e);
            return [e.className?.baseVal ?? e.className, s.color, s.backgroundColor, s.borderColor].join(' ');
          }));
          assert.deepEqual(all, seen[theme] ??= all, `${tool}: app ${theme}, device ${device}`);
        }
      }
      assert.notDeepEqual(seen.light, seen.dark);
    }
  },

  async 'days keep their names, whatever time zone the app reports'({ show }) {
    for (const [timezoneId, timeZone] of [['Asia/Singapore', 'UTC'], ['America/Los_Angeles', 'Asia/Tokyo'], ['Pacific/Kiritimati', 'Pacific/Niue'], ['UTC', 'America/New_York']]) {
      // A week that starts at the person's own midnight.
      const offset = { 'Asia/Singapore': 8, 'America/Los_Angeles': -8, 'Pacific/Kiritimati': 14, UTC: 0 }[timezoneId];
      const local = (day, hour) => new Date(Date.UTC(2027, 1, day, hour - offset)).toISOString();
      const f = await show('agenda', () => agendaCard(local(8, 0), local(15, 0), [{ note_id: 'n1', at: local(10, 9) }], { focus: 'n1' }),
        { timezoneId, timeZone, now: local(20, 12) });
      assert.deepEqual([await f.locator('.count').textContent(), await heading(f), (await f.locator('.ag-time').first().textContent()).replace(/^0/, '')],
        ['8 – 14 Feb', 'Wed 10 Feb', '9:00'], `${timezoneId}, app says ${timeZone}`);
      assert.deepEqual(await f.locator('.wd-name').allTextContents(), ['M', 'T', 'W', 'T', 'F', 'S', 'S']);
    }
  },
};

// ---- running them ----------------------------------------------------------------------------------
let failed = 0;
for (const name of (process.env.BROWSER || 'chromium,firefox,webkit').split(',')) {
  const browser = await engines[name].launch();
  for (const [title, check] of Object.entries(checks)) {
    if (!title.includes(only)) continue;
    const pages = [];
    const show = async (tool, server, { now, timeZone, timezoneId = 'Asia/Singapore', width = 420, theme, device } = {}) => {
      const page = await browser.newPage({ viewport: { width, height: 900 }, timezoneId, locale: 'en-GB', colorScheme: device });
      page.setDefaultTimeout(5000);
      pages.push(page);
      page.errors = [];
      page.on('pageerror', (e) => page.errors.push(e.message));
      page.on('console', (m) => m.type() === 'error' && page.errors.push(m.text()));
      if (now) await page.clock.setFixedTime(new Date(now));
      await page.exposeFunction('hostCallTool', server);
      await page.goto(new URL('./host.html', import.meta.url).href);
      await page.evaluate((a) => window.runCard(a), { html, tool, args: {}, timeZone, theme });
      const card = page.frameLocator('#card');
      await card.locator('.enter').waitFor();
      return card;
    };
    try {
      await check({ show, log: () => pages.at(-1).evaluate(() => window.hostLog) });
      assert.deepEqual(pages.flatMap((p) => p.errors), []);
      console.log(`ok    ${name}: ${title}`);
    } catch (e) {
      failed += 1;
      console.log(`FAIL  ${name}: ${title}\n      ${e.message.split('\n').slice(0, 12).join('\n      ')}`);
    }
    for (const p of pages) await p.close();
  }
  await browser.close();
}
process.exit(failed ? 1 : 0);
