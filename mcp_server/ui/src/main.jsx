// Boots the card: handshake with the host, then waits for the tool's arguments (placeholder) and result (card).
import { render } from 'preact';
import { useEffect, useState } from 'preact/hooks';
import './tokens.css';
import './app.css';
import { connect, on, watchSize } from './bridge';
import { CARDS, PLACEHOLDER_FOR } from './cards';
import { applyHostContext, hostContext } from './host';
import { Icon, Lines } from './kit';

function Placeholder({ kind }) {
  if (kind === 'agenda') {
    return (
      <section class="card agenda-card sk-card" aria-busy="true" aria-label="Loading agenda">
        <header class="list-head"><span class="sk sk-title" /></header>
        <div class="week">{[0, 1, 2, 3, 4, 5, 6].map((i) => <span key={i} class="wd sk-wd"><span class="sk" /></span>)}</div>
        <Lines widths={['40%', '82%', '64%']} />
      </section>
    );
  }
  if (kind === 'list') {
    return (
      <section class="card list-card sk-card" aria-busy="true" aria-label="Loading notes">
        <header class="list-head"><span class="sk sk-title" /></header>
        {[0, 1, 2].map((i) => <div key={i} class="sk-row"><Lines widths={['46%', '88%']} /></div>)}
      </section>
    );
  }
  return (
    <article class="card note-card sk-card" aria-busy="true" aria-label="Loading note">
      <header class="note-head"><span class="sk sk-title" /></header>
      <Lines widths={['94%', '86%', '91%', '58%']} />
    </article>
  );
}

function ErrorCard({ text }) {
  const first = (text || 'Something went wrong.').split('\n')[0];
  return (
    <div class="card error-card" role="alert">
      <Icon name="error" />
      <span>{first.length > 240 ? `${first.slice(0, 240)}…` : first}</span>
    </div>
  );
}

function App() {
  const [state, setState] = useState({ phase: 'connecting' });

  useEffect(() => {
    const offs = [
      on('ui/notifications/tool-input', () => setState((s) => (s.phase === 'ready' ? s : { ...s, phase: 'waiting' }))),
      on('ui/notifications/tool-result', (r) => {
        const data = r.structuredContent;
        if (data && CARDS[data.card]) setState({ phase: 'ready', data });
        else if (r.isError) setState({ phase: 'error', text: r.content?.find((c) => c.type === 'text')?.text });
        else setState({ phase: 'none' }); // text-only result: the chat already shows it
      }),
      on('ui/notifications/tool-cancelled', () => setState({ phase: 'none' })),
      on('ui/notifications/host-context-changed', (c) => applyHostContext(c)),
    ];
    connect()
      .then((init) => {
        applyHostContext(init.hostContext || {});
        setState((s) => (s.phase === 'connecting' ? { phase: 'waiting' } : s));
      })
      .catch(() => setState({ phase: 'none' }));
    return () => offs.forEach((off) => off());
  }, []);

  if (state.phase === 'ready') {
    const Card = CARDS[state.data.card];
    return <div class="enter"><Card data={state.data} /></div>;
  }
  if (state.phase === 'error') return <div class="enter"><ErrorCard text={state.text} /></div>;
  if (state.phase === 'waiting' || state.phase === 'connecting') {
    const tool = hostContext().toolInfo?.tool?.name;
    return <Placeholder kind={PLACEHOLDER_FOR[tool] || 'note'} />;
  }
  return null;
}

const root = document.getElementById('root');
render(<App />, root);
watchSize(root);
